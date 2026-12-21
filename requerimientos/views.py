import json, uuid, unicodedata, datetime, logging, hashlib, os, time
import requests
from django.shortcuts import render
from django.http import JsonResponse, HttpResponse
from django.views.decorators.http import require_POST, require_GET, require_http_methods
from django.views.decorators.csrf import csrf_exempt
from django.core.mail import send_mail
from django.template.loader import render_to_string
from django.conf import settings
from django.db import transaction
from django.utils import timezone
from django.core.mail import EmailMultiAlternatives
from django.contrib.auth.decorators import login_required
from django.contrib.auth.hashers import make_password
from dashboard.permisos import requiere_pantalla
from .models import (
    Usuario, Requerimiento, Categoria, SubCategoria, CentroOperacion,
    Cargo, TipoUsuario, Area, Prioridad, Clasificacion, EvaluacionReq, TipoRequerimiento,
    AdjuntoSolucion,
    Notificacion, ImagenAdjunta,
    COLOMBIA_TZ,
)
from .plazos import sumar_dias_habiles

DB = 'requerimientos'

logger = logging.getLogger('requerimientos')


def _ahora_colombia():
    """Fecha y hora actuales de Colombia, sin zona horaria.

    Es el valor que se guarda en Fecha y FechaRealSolucion: hora local, igual
    que las guardaba el sistema anterior (ver FechaConHoraField en models.py).
    Se calcula en el servidor y no con datetime.date.today() ni con la fecha
    del navegador: date.today() depende de la zona del sistema operativo del
    servidor, y el navegador mandaba la fecha en UTC (toISOString), así que
    lo solucionado después de las 7:00 p. m. quedaba con fecha del día
    siguiente.
    """
    return timezone.localtime(timezone.now(), COLOMBIA_TZ).replace(tzinfo=None, microsecond=0)


PREFIJO_APP = '/SYSTRACK'

ID_TIPO_REQ_SISTEMAS = 4  # Requerimiento Sistemas — único tipo que usa este formulario

# Los requerimientos "Cerrados sin calificar" (IdEstado=4) solo cuentan para
# el bloqueo de creación y la campanita de notificaciones si se solucionaron
# desde esta fecha en adelante — evita arrastrar backlog histórico (hay
# casos desde 2023 que ya no tiene sentido seguir bloqueando).
FECHA_INICIO_PENDIENTES_CALIFICAR = datetime.date(2026, 7, 1)

# Categoría bajo la cual viven las subcategorías que exigen aprobación.
CATEGORIA_SOPORTE_EXTERNO = 'soporte tecnico externo'

# Subcategorías (dentro de esa categoría) que exigen aprobación del jefe de área.
SUBCATEGORIAS_REQUIEREN_APROBACION = ['compras', 'solicitud de equipo']

# Técnico asignado por defecto según la categoría del requerimiento.
# Se indexa por IdCategoria (no por la descripción) porque los nombres se
# editan en el admin y un cambio de texto rompería la asignación en silencio.
# Las subcategorías heredan automáticamente: solo se mira la categoría.
#
# ACTIVA. Cada requerimiento de estas categorías nace ya asignado y su
# técnico recibe el correo de asignación. Las compras siguen pasando
# primero por el jefe de área: se asignan solo cuando él aprueba (ver
# aprobar_requerimiento), nunca antes.
#
# Para desactivarla, comentar las tres líneas: con el diccionario vacío
# _asignar_tecnico_por_defecto sale por su `if not id_tecnico: return` y
# los requerimientos vuelven a caer en la bandeja "por asignar".
#
# Al cambiar un técnico aquí, avisarle: desde ese momento empieza a
# recibir un correo por cada requerimiento de su categoría.
TECNICO_POR_DEFECTO_POR_CATEGORIA = {
    #  IdCategoria: IdUsuario (mv_Usuarios)
    36: 185,   # Soporte tecnico Interno                     -> ARBOLEDA GODOY BRAYAN DAVID
    37: 185,   # Soporte tecnico Externo                     -> ARBOLEDA GODOY BRAYAN DAVID
    38:  246,   # Desarrollo y Soporte aplicaciones internas  -> GALEANO DUQUE DUVER ANDRES //JESUS ALBERTO GONZALEZ
}

# TipoUsuario que el sistema considera técnico — mismo criterio que usa el
# selector manual de asignación (ver dashboard.api_colaboradores_ti).
TIPOS_USUARIO_TECNICO = [7, 8]

# Categorías de Tecnología: las únicas que se administran desde Systraker.
# mm_Categoria es una tabla compartida con otras áreas (Jurídica, SST,
# Contratos, Temas societarios…), así que los selectores del dashboard se
# limitan a estas tres para que no se pueda reclasificar un requerimiento de
# TIC a una categoría que no le corresponde.
CATEGORIAS_TIC = [36, 37, 38]

# Adjuntos de requerimientos (un solo archivo, cualquier tipo, máx 5 MB)
ADJUNTO_CARPETA    = 'requerimientos_adjuntos'
ADJUNTO_MAX_BYTES  = 5 * 1024 * 1024
# Carpeta de las evidencias que sube el TECNICO al solucionar. Debe coincidir
# con SOLUCION_CARPETA en dashboard/views.py, que es quien escribe los archivos.
SOLUCION_CARPETA   = 'soluciones_adjuntos'
# Tope de evidencias que viajan ADJUNTAS en el correo de solución, sumando
# todos los archivos. Al codificarse para el correo (base64) crecen ~33 %, así
# que 15 MB quedan en ~20 MB, por debajo del límite habitual de los servidores
# de correo (20–25 MB). Las que no caben se nombran en el correo y se
# descargan desde el portal.
CORREO_SOLUCION_MAX_ADJUNTOS = 15 * 1024 * 1024

# Calificación del solicitante: si la solución o la calidad de respuesta quedan
# en CALIFICACION_UMBRAL_BAJA estrellas o menos, el comentario es obligatorio y
# debe tener MÁS de COMENTARIO_CALIF_MIN caracteres. requerimientos.js aplica
# la misma regla (CALIF_UMBRAL_BAJA / COMENTARIO_CALIF_MIN): si cambia aquí,
# cambiarla allá también.
CALIFICACION_UMBRAL_BAJA = 3
COMENTARIO_CALIF_MIN     = 20


def _token_seguimiento(req):
    """
    Token público de solo-lectura para el link de seguimiento del correo.
    No se guarda en BD: se calcula con el código + email + SECRET_KEY,
    así que solo es válido para ESE requerimiento y no se puede adivinar
    ni reutilizar en otro código.
    """
    base = f"{req.codigo()}-{req.Email or ''}-{settings.SECRET_KEY}"
    return hashlib.sha256(base.encode()).hexdigest()[:24]


def _normaliza(txt):
    """minúsculas + sin tildes, para comparar sin fallos por formato."""
    txt = (txt or '').strip().lower()
    return ''.join(c for c in unicodedata.normalize('NFD', txt) if unicodedata.category(c) != 'Mn')


def _asignar_tecnico_por_defecto(req):
    """Asigna el técnico configurado para la categoría del requerimiento.

    Se llama SOLO cuando el requerimiento queda habilitado para gestión
    (IdEstado=1): al crearlo, o cuando el jefe de área lo aprueba. Nunca
    sobre un requerimiento en estado 7 (Pendiente Aprobación) ni 8
    (Rechazado por el jefe) — mientras no esté aprobado no debe tener
    técnico, igual que ya lo exige la bandeja de asignación del dashboard.

    Va en un save() aparte del INSERT a propósito: el signal
    _notificar_asignacion (ver Signals.py) ignora created=True, así que
    asignar dentro de la creación dejaría al técnico sin correo.

    Si el técnico configurado no existe, está inactivo o no es de un
    TipoUsuario técnico, NO falla: deja el requerimiento sin asignar (cae
    en la bandeja "por asignar", como antes) y avisa al log. Un problema de
    configuración no debe impedirle a nadie crear un requerimiento.
    """
    if req.IdUsuarioAsig:
        return  # ya tiene técnico: no pisar una asignación previa

    # req.IdCategoria puede venir como TEXTO: el portal envía el value del
    # <select> ("36", con comillas) y Django no convierte el atributo del
    # objeto al guardar — solo el valor que le manda a la base. Las llaves de
    # este diccionario son int, así que sin la conversión el .get() devuelve
    # None y la asignación se saltaba EN SILENCIO: sin excepción, sin warning
    # y con HTTP 200, porque salía por el `return` de "categoría sin técnico".
    # La conversión va aquí, en el consumidor, para que quede cubierto sin
    # importar desde dónde se llame (creación, aprobación del jefe, etc.).
    try:
        id_categoria = int(req.IdCategoria)
    except (TypeError, ValueError):
        return  # sin categoría, o con una que no es numérica

    id_tecnico = TECNICO_POR_DEFECTO_POR_CATEGORIA.get(id_categoria)
    if not id_tecnico:
        return  # categoría sin técnico por defecto configurado

    tecnico = (
        Usuario.objects
        .using(DB)
        .filter(IdUsuario=id_tecnico, Estado=1, TipoUsuario__in=TIPOS_USUARIO_TECNICO)
        .first()
    )
    if not tecnico:
        logger.warning(
            'Técnico por defecto IdUsuario=%s (categoría %s) no existe, está '
            'inactivo o no es TipoUsuario técnico — %s queda sin asignar.',
            id_tecnico, req.IdCategoria, req.codigo()
        )
        return

    req.IdUsuarioAsig    = tecnico.IdUsuario
    req.NombreUsuariAsig = tecnico.NombreCompleto
    req.IdEstado         = 2  # Asignado
    req.save(using=DB)
    logger.info(
        'Requerimiento %s asignado automáticamente a %s (IdUsuario=%s) '
        'por la categoría %s.',
        req.codigo(), tecnico.NombreCompleto, tecnico.IdUsuario, req.IdCategoria
    )


def Requerimientos(request):
    return render(request, "requerimientos/requerimientos.html")


@require_GET
def catalogos(request):
    cats = list(
        Categoria.objects
        .using(DB)
        .filter(Estado=1)
        .values('IdCategoria', 'Descripcion', 'TiempoDias')
        .order_by('Descripcion')
    )
    cos = list(
        CentroOperacion.objects
        .using(DB)
        .filter(Estado=1)
        .values('IdCo', 'Descripcion', 'Ciudad')
        .order_by('Descripcion')
    )

    tipos_req = list(
        TipoRequerimiento.objects
        .using(DB)
        .values('IdTipoReque', 'Descripcion')
        .order_by('Descripcion')
    )
    return JsonResponse({'ok': True, 'categorias': cats, 'centros': cos, 'tipos_req': tipos_req})


@require_GET
def subcategorias(request):
    id_cat = request.GET.get('categoria', '').strip()
    if not id_cat:
        return JsonResponse({'ok': False, 'error': 'Falta categoria.'}, status=400)

    subs = list(
        SubCategoria.objects
        .using(DB)
        .filter(IdCategoria=id_cat)
        .values('IdSubCategoria', 'Descripcion', 'Prioridad', 'TiempoDias')
        .order_by('Descripcion')
    )
    return JsonResponse({'ok': True, 'subcategorias': subs})


def _perfil_usuario(usuario):
    """Arma el perfil que el portal guarda en sessionStorage y muestra en el
    modal del avatar.

    Vive en una función aparte porque lo consumen DOS endpoints: validar_cedula
    (al entrar) y api_actualizar_datos_usuario (después de que el usuario
    corrige sus datos). Si solo lo armara el primero, el perfil de la sesión
    se quedaría con el área, el cargo y el correo viejos.
    """
    co_texto = ''
    id_co_limpio = (usuario.IdCO or '').strip()
    if id_co_limpio:
        co = CentroOperacion.objects.using(DB).filter(IdCo=id_co_limpio).first()
        if co:
            co_texto = co.Descripcion

    cargo_txt = ''
    if usuario.IdCargo:
        cargo = Cargo.objects.using(DB).filter(IdCargo=usuario.IdCargo).first()
        if cargo:
            cargo_txt = cargo.Descripcion

    area_txt = ''
    if usuario.IdArea:
        area = Area.objects.using(DB).filter(IdArea=usuario.IdArea).first()
        if area:
            area_txt = area.NombreArea

    return {
        'nombre':    usuario.NombreCompleto,
        'email':     usuario.Email or '',
        'id_cargo':  usuario.IdCargo or '',
        'cargo_txt': cargo_txt,
        'id_co':     id_co_limpio,
        'co_texto':  co_texto,
        'id_area':   usuario.IdArea or '',
        'area_txt':  area_txt,
        # mv_Usuarios.Estado no tiene tabla de catálogo: Estado=1 es el único
        # valor que deja entrar (ambos endpoints filtran así). Se resuelve a
        # texto aquí para no mandarle el número crudo al frontend.
        'estado':        'Activo' if usuario.Estado == 1 else 'Inactivo',
        'estado_activo': usuario.Estado == 1,
    }


@csrf_exempt
@require_POST
def validar_cedula(request):
    try:
        data   = json.loads(request.body)
        cedula = str(data.get('cedula', '')).strip()
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Solicitud inválida.'}, status=400)

    if not cedula:
        return JsonResponse({'ok': False, 'error': 'Debes ingresar tu cédula.'})

    try:
        usuario = Usuario.objects.using(DB).get(Cedula=cedula, Estado=1)
    except Usuario.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Cédula no encontrada o usuario inhabilitado.'})

    return JsonResponse({
        'ok': True,
        'datos_actualizados': bool(usuario.DatosActualizados),
        **_perfil_usuario(usuario),
    })


@csrf_exempt
@require_POST
def api_actualizar_datos_usuario(request):
    """
    Actualización obligatoria de datos (una sola vez) para usuarios ya
    existentes cuyo perfil está incompleto. A diferencia del auto-registro
    (api_registrar_usuario_req), esto actualiza un usuario que YA existe,
    no crea uno nuevo, y marca DatosActualizados=True para que no se le
    vuelva a pedir.
    """
    try:
        data = json.loads(request.body)
    except Exception:
        return JsonResponse({'ok': False, 'error': 'Solicitud inválida.'}, status=400)

    cedula   = str(data.get('cedula', '')).strip()
    id_cargo = data.get('id_cargo') or None
    id_co    = str(data.get('id_co', '')).strip()
    correo   = str(data.get('correo', '')).strip()
    id_area  = data.get('id_area') or None

    faltantes = []
    if not cedula:
        faltantes.append('Número de documento')
    if not id_cargo:
        faltantes.append('Cargo')
    if not id_co:
        faltantes.append('Centro de operación')
    if not id_area:
        faltantes.append('Área')
    if not correo:
        faltantes.append('Correo corporativo')

    if faltantes:
        return JsonResponse({
            'ok': False,
            'error': 'Faltan campos obligatorios: ' + ', '.join(faltantes)
        }, status=400)

    try:
        usuario = Usuario.objects.using(DB).get(Cedula=cedula, Estado=1)
    except Usuario.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Cédula no encontrada o usuario inhabilitado.'}, status=404)

    if not Cargo.objects.using(DB).filter(IdCargo=id_cargo).exists():
        return JsonResponse({'ok': False, 'error': 'El cargo seleccionado no es válido.'}, status=400)
    if not CentroOperacion.objects.using(DB).filter(IdCo=id_co).exists():
        return JsonResponse({'ok': False, 'error': 'El centro de operación seleccionado no es válido.'}, status=400)
    if not Area.objects.using(DB).filter(IdArea=id_area).exists():
        return JsonResponse({'ok': False, 'error': 'El área seleccionada no es válida.'}, status=400)

    usuario.IdCargo           = id_cargo
    usuario.IdCO              = id_co
    usuario.IdArea            = id_area
    usuario.Email             = correo
    usuario.DatosActualizados = True
    usuario.save(using=DB, update_fields=['IdCargo', 'IdCO', 'IdArea', 'Email', 'DatosActualizados'])

    # Se devuelve el perfil ya resuelto para que el portal refresque el que
    # tiene en sessionStorage: lo guardó ANTES de este modal, con los datos
    # incompletos que el usuario acaba de corregir.
    return JsonResponse({'ok': True, 'perfil': _perfil_usuario(usuario)})


@require_GET
def mis_requerimientos(request):
    cedula = request.GET.get('cedula', '').strip()
    if not cedula:
        return JsonResponse({'ok': False, 'error': 'Cedula requerida.'}, status=400)

    ESTADOS = {1: 'Abierto', 2: 'Asignado', 3: 'En Proceso', 4: 'Cerrado', 5: 'Eliminado', 6: 'Calificado',
           7: 'Pendiente Aprobación', 8: 'Rechazado', 9: 'Requiere corrección'}

    qs = (Requerimiento.objects
          .using(DB)
          .filter(CedulaUsuario=cedula)
          .exclude(IdEstado=5)
          .order_by('-Fecha'))

    reqs = list(qs)

    # --- resolver textos de catálogos ---
    prioridad_ids = [r.IdPrioridad for r in reqs if r.IdPrioridad]
    prioridad_map = {
        p.IdPrioridad: p.Descripcion
        for p in Prioridad.objects.using(DB).filter(IdPrioridad__in=prioridad_ids)
    }

    clasif_ids = [r.Clasificacion for r in reqs if r.Clasificacion]
    clasif_map = {
        c.IdClasificacion: c.Clasificacion
        for c in Clasificacion.objects.using(DB).filter(IdClasificacion__in=clasif_ids)
    }

    # --- mapa de categorías y subcategorías (resuelve el nombre en vez del ID crudo) ---
    cat_ids = [r.IdCategoria for r in reqs if r.IdCategoria]
    categoria_map = {
        c.IdCategoria: c.Descripcion
        for c in Categoria.objects.using(DB).filter(IdCategoria__in=cat_ids)
    }

    sub_ids = [r.IdSubCategoria for r in reqs if r.IdSubCategoria]
    subcategoria_map = {
        s.IdSubCategoria: s.Descripcion
        for s in SubCategoria.objects.using(DB).filter(IdSubCategoria__in=sub_ids)
    }

    codigos = [r.Codigo for r in reqs]
    # Evaluación completa de cada requerimiento (las dos calificaciones y el
    # comentario). Ordenada para que, si hubiera más de una, gane la última.
    evaluacion_map = {
        e.IdReq: e
        for e in EvaluacionReq.objects.using(DB).filter(IdReq__in=codigos).order_by('IdEvaluacion')
    }

    # Evidencias que dejó el técnico al solucionar (mm_AdjuntosSolucion). Van
    # todas, no solo la última: cada una es parte de la prueba de lo que se
    # hizo. El portal las muestra en la etapa "Cerrado" del seguimiento.
    evidencias_map = {}
    for a in (AdjuntoSolucion.objects.using(DB)
              .filter(CodReq__in=codigos).order_by('IdAdjunto')):
        evidencias_map.setdefault(a.CodReq, []).append({
            'nombre': a.NombreArchivo,
            'url':    f'{settings.MEDIA_URL}{SOLUCION_CARPETA}/{a.IdAdjunto}_{a.NombreArchivo}',
        })

    data = []
    for r in reqs:
        # Recalculado a partir de categoría + subcategoría (mismo criterio que
        # crear_requerimiento), no de IdJefeArea: ese campo queda poblado en
        # CUALQUIER requerimiento del área (para saber quién es el jefe),
        # no solo en los que de verdad pasaron por aprobación.
        requiere_aprobacion_r = (
            _normaliza(categoria_map.get(r.IdCategoria, '')) == CATEGORIA_SOPORTE_EXTERNO
            and any(_normaliza(subcategoria_map.get(r.IdSubCategoria, '')).startswith(s)
                    for s in SUBCATEGORIAS_REQUIEREN_APROBACION)
        )
        ev = evaluacion_map.get(r.Codigo)
        data.append({
            'id':              r.Codigo,
            'codigo':          r.codigo(),
            'documento':       r.CedulaUsuario,
            'fecha_creacion':  r.Fecha.strftime('%d/%m/%Y') if r.Fecha else '',
            'requerimiento':   r.Requerimiento or '',
            'area':            categoria_map.get(r.IdCategoria, ''),
            'subcategoria':    subcategoria_map.get(r.IdSubCategoria, ''),
            'prioridad':       prioridad_map.get(r.IdPrioridad, ''),
            'vencimiento':     r.FechaEstiSoluci.strftime('%d/%m/%Y') if r.FechaEstiSoluci else '',
            'responsable':     r.NombreUsuariAsig or '',
            'plan_accion':     r.PlanAccion or '',
            'solucion':        r.Solucion or '',
            'fecha_solucion':  r.FechaRealSoluci.strftime('%d/%m/%Y') if r.FechaRealSoluci else '',
            'clasificacion':   clasif_map.get(r.Clasificacion, ''),
            'calificacion':    ev.Evaluacion if ev else None,
            'calidad':         ev.CalidadRequerimiento if ev else None,
            'comentario_evaluacion': _comentario_evaluacion(ev),
            'estado':          ESTADOS.get(r.IdEstado, str(r.IdEstado or '')),
            'requiere_aprobacion': requiere_aprobacion_r,
            'fecha_aprobacion':    r.FechaAprobacion.strftime('%d/%m/%Y') if r.FechaAprobacion else '',
            'motivo_rechazo':      r.MotivoRechazo or '',
            'adjuntos_solucion':   evidencias_map.get(r.Codigo, []),
        })

    return JsonResponse({'ok': True, 'data': data})


@csrf_exempt
@require_POST
def crear_requerimiento(request):
    try:
        data   = json.loads(request.body)
        cedula = str(data.get('cedula', '')).strip()
        if not cedula:
                    return JsonResponse({'ok': False, 'error': 'Cédula requerida.'}, status=400)

        # ── Validación de campos obligatorios del formulario ──────────────
        nombre_completo     = str(data.get('nombre_completo', '')).strip()
        correo_electronico  = str(data.get('correo_electronico', '')).strip()
        descripcion         = str(data.get('descripcion', '')).strip()
        id_categoria_check  = data.get('id_categoria')
        id_subcategoria_ck  = data.get('id_subcategoria')
        # CO en mv_Requerimientos es varchar(5): guarda el CÓDIGO del centro
        # (ej. "AM1"), no el nombre descriptivo — por eso se usa id_co, no
        # co_texto (que sí sigue viajando en el body, solo para mostrarlo).
        id_co_dato          = str(data.get('id_co', '')).strip()

        faltantes = []
        if not nombre_completo:
            faltantes.append('Nombre completo')
        if not id_co_dato:
            faltantes.append('Centro de operación')
        if not id_categoria_check:
            faltantes.append('Categoría')
        if not id_subcategoria_ck:
            faltantes.append('Subcategoría')
        if not correo_electronico:
            faltantes.append('Correo electrónico')
        if not descripcion:
            faltantes.append('Descripción')

        if faltantes:
            return JsonResponse({
                'ok': False,
                'error': 'Faltan campos obligatorios: ' + ', '.join(faltantes) + '.'
            }, status=400)

        try:
            usuario = Usuario.objects.using(DB).get(Cedula=cedula, Estado=1)
        except Usuario.DoesNotExist:
            return JsonResponse({'ok': False, 'error': 'Cédula no registrada.'}, status=403)

        # ── Bloqueo: no permitir crear si tiene requerimientos ya
        # solucionados (Cerrado, IdEstado=4) pendientes de calificar ──────
        pendientes_calificar = list(
            Requerimiento.objects
            .using(DB)
            .filter(CedulaUsuario=cedula, IdEstado=4,
                    FechaRealSoluci__gte=FECHA_INICIO_PENDIENTES_CALIFICAR)
            .order_by('-FechaRealSoluci')
        )
        if pendientes_calificar:
            codigos = [r.codigo() for r in pendientes_calificar]
            if len(codigos) == 1:
                detalle = f'tienes el requerimiento {codigos[0]} pendiente por calificar'
            else:
                detalle = f'tienes {len(codigos)} requerimientos pendientes por calificar ({", ".join(codigos)})'
            return JsonResponse({
                'ok': False,
                'codigo_error': 'PENDIENTE_CALIFICACION',
                'pendientes': codigos,
                'error': f'Antes de crear un nuevo requerimiento, por favor califica el servicio recibido: {detalle}.'
            }, status=409)

        id_cat  = data.get('id_categoria')

        id_sub  = data.get('id_subcategoria')
        cat_txt = sub_txt = prioridad = ''
        tiempo_dias_cat = tiempo_dias_sub = None

        if id_cat:
            try:
                cat = Categoria.objects.using(DB).get(IdCategoria=id_cat)
                cat_txt = cat.Descripcion
                tiempo_dias_cat = cat.TiempoDias
            except Categoria.DoesNotExist:
                pass

        if id_sub:
            try:
                sub = SubCategoria.objects.using(DB).get(IdSubCategoria=id_sub)
                sub_txt   = sub.Descripcion
                prioridad = sub.Prioridad
                tiempo_dias_sub = sub.TiempoDias
            except SubCategoria.DoesNotExist:
                pass

        #  Resolver IdPrioridad (la columna no admite NULL)
        id_prioridad = _resolver_id_prioridad(prioridad)

        if not id_prioridad:
            # Fallback: prioridad "Media" (o la primera disponible si no existe "Media")
            prio_obj = (Prioridad.objects.using(DB).filter(Descripcion__iexact='Media').first()
                        or Prioridad.objects.using(DB).order_by('IdPrioridad').first())
            id_prioridad = prio_obj.IdPrioridad if prio_obj else None

        if not id_prioridad:
            return JsonResponse({
                'ok': False,
                'error': 'No hay prioridades configuradas en el sistema. Contacta al administrador.'
            }, status=500)

        #  Validación de aprobación por jefe de área 
        es_categoria_correcta = _normaliza(cat_txt) == CATEGORIA_SOPORTE_EXTERNO
        sub_normalizada = _normaliza(sub_txt)
        es_subcategoria_sensible = any(
            sub_normalizada.startswith(s) for s in SUBCATEGORIAS_REQUIEREN_APROBACION
        )
        requiere_aprobacion = es_categoria_correcta and es_subcategoria_sensible
        es_jefe    = True
        area       = None
        token      = None
        id_jefe_us = 0
        jefe_usr   = None

        if requiere_aprobacion:
            if not usuario.IdArea:
                return JsonResponse({
                    'ok': False,
                    'error': 'Tu usuario no está vinculado a un área. Contacta al administrador para asignarte un área antes de crear este tipo de requerimiento.'
                }, status=400)

            try:
                area = Area.objects.using(DB).get(IdArea=usuario.IdArea)
            except Area.DoesNotExist:
                return JsonResponse({
                    'ok': False,
                    'error': 'El área asignada a tu usuario no existe. Contacta al administrador.'
                }, status=400)

            correo_usuario = _normaliza(usuario.Email)
            correo_jefe    = _normaliza(area.CorreoJefe)
            es_jefe = bool(correo_jefe) and correo_usuario == correo_jefe

            if not es_jefe:
                token = uuid.uuid4().hex
                jefe_usr = Usuario.objects.using(DB).filter(Email__iexact=area.CorreoJefe, Estado=1).first()
                if not jefe_usr:
                    return JsonResponse({
                        'ok': False,
                        'error': 'No se encontró un usuario activo para el jefe de área configurado. Contacta al administrador.'
                    }, status=400)
                id_jefe_us = jefe_usr.IdUsuario

        if not usuario.IdCargo:
            return JsonResponse({
                'ok': False,
                'error': 'Tu usuario no tiene un cargo asignado. Contacta al administrador para configurarlo antes de crear un requerimiento.'
            }, status=400)

        estado_inicial = 1 if (not requiere_aprobacion or es_jefe) else 7  # 7 = Pendiente Aprobación

        # ── Calcular FechaEstiSoluci: Fecha + TiempoDias HÁBILES (subcategoría, o categoría si no hay) ──
        tiempo_dias = tiempo_dias_sub if tiempo_dias_sub else tiempo_dias_cat
        # Fecha y hora reales de creación (hora de Colombia). La fecha estimada
        # se sigue calculando sobre el día, igual que antes.
        ahora_creacion = _ahora_colombia()
        fecha_hoy = ahora_creacion.date()
        fecha_esti_solucion = (
            sumar_dias_habiles(fecha_hoy, tiempo_dias) if tiempo_dias else None
        )

        req = Requerimiento(
            IdUsuario        = usuario.IdUsuario,
            CedulaUsuario    = cedula,
            NombreUsuario    = data.get('nombre_completo', ''),
            Cargo            = usuario.IdCargo,
            IdTipoReq        = ID_TIPO_REQ_SISTEMAS,
            IdCategoria      = id_cat or None,
            IdSubCategoria   = id_sub or None,
            IdPrioridad      = id_prioridad,
            Requerimiento    = data.get('descripcion', ''),
            Email            = data.get('correo_electronico', ''),
            CO               = id_co_dato,
            Fecha            = ahora_creacion,
            FechaEstiSoluci  = fecha_esti_solucion,
            IdEstado         = estado_inicial,
            IdJefeArea       = id_jefe_us,
            TokenAprobacion  = token,
        )
        req.save(using=DB)

        if requiere_aprobacion and not es_jefe:
            _enviar_correo_aprobacion(request, req, area)
            _enviar_correo_confirmacion(request, req, pendiente=True)
            return JsonResponse({
                'ok': True,
                'codigo': req.codigo(),
                'estado': 'pendiente_aprobacion',
                'mensaje': f'Tu requerimiento quedó pendiente de aprobación por el jefe de área "{area.NombreArea}". Te notificaremos cuando sea revisado.'
            })

        _enviar_correo_confirmacion(request, req, pendiente=False)
        # Nace en estado 1 (Abierto) — ya es gestionable, así que se asigna al
        # técnico de la categoría. Va DESPUÉS del correo de confirmación para
        # que el solicitante reciba primero "recibimos tu requerimiento" y
        # luego "ya tiene técnico asignado". Los que requieren aprobación
        # salieron por el return de arriba y aquí no llegan nunca.
        _asignar_tecnico_por_defecto(req)
        return JsonResponse({'ok': True, 'codigo': req.codigo(), 'estado': 'creado'})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@csrf_exempt
@require_http_methods(['GET', 'POST'])
def api_corregir_requerimiento(request, codigo):
    """
    Editar un requerimiento que un técnico rechazó (IdEstado=9, ver
    dashboard.api_req_tic_accion accion='rechazar').

    GET  ?cedula=X  -> datos actuales, para precargar el modal de edición.
    POST {cedula, id_co, co_texto, id_categoria, id_subcategoria,
          correo_electronico, descripcion} -> guarda la corrección.

    En ambos casos se exige que el requerimiento sea de esa cédula Y que
    siga en estado 9 — así nadie puede ver/editar un requerimiento ajeno,
    ni reeditar uno que ya fue corregido (evita reenvíos duplicados del
    correo al técnico si alguien reabre el link del correo más tarde).
    """
    cedula = str(request.GET.get('cedula') or json.loads(request.body or '{}').get('cedula') or '').strip()
    if not cedula:
        return JsonResponse({'ok': False, 'error': 'Cédula requerida.'}, status=400)

    try:
        req = Requerimiento.objects.using(DB).get(Codigo=codigo, CedulaUsuario=cedula, IdEstado=9)
    except Requerimiento.DoesNotExist:
        return JsonResponse({
            'ok': False,
            'error': 'Este requerimiento no existe, no te pertenece, o ya no requiere corrección.'
        }, status=404)

    if request.method == 'GET':
        # Categoría/Subcategoría se muestran de solo lectura en el modal
        # (no se pueden cambiar al corregir) — se resuelve el texto acá
        # para que el frontend no tenga que cargar catálogos.
        categoria_texto = ''
        if req.IdCategoria:
            cat = Categoria.objects.using(DB).filter(IdCategoria=req.IdCategoria).first()
            categoria_texto = cat.Descripcion if cat else ''
        subcategoria_texto = ''
        if req.IdSubCategoria:
            sub = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
            subcategoria_texto = sub.Descripcion if sub else ''

        # El último adjunto, para que el modal muestre qué archivo tiene hoy.
        # Es el mismo criterio del dashboard (ver api_mis_req_tic): de varios
        # adjuntos se ve el más reciente, así que ese es el que el usuario
        # necesita saber que va a reemplazar si sube uno nuevo.
        img = (ImagenAdjunta.objects.using(DB)
               .filter(CodReq=req.Codigo).order_by('-IdImagen').first())
        adjunto_actual = None
        if img:
            adjunto_actual = {
                'nombre': img.NombreImagen,
                'url':    f'{settings.MEDIA_URL}{ADJUNTO_CARPETA}/{img.IdImagen}_{img.NombreImagen}',
            }

        return JsonResponse({
            'ok': True,
            'codigo':              req.codigo(),
            'id_co':               req.CO or '',
            'id_categoria':        req.IdCategoria,
            'categoria_texto':     categoria_texto,
            'id_subcategoria':     req.IdSubCategoria,
            'subcategoria_texto':  subcategoria_texto,
            'correo_electronico':  req.Email or '',
            'descripcion':         req.Requerimiento or '',
            'motivo_rechazo':      req.MotivoRechazo or '',
            'rechazado_por':       req.NombreUsuariAsig or '',
            'adjunto_actual':      adjunto_actual,
        })

    # POST — guardar la corrección
    try:
        data = json.loads(request.body)
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'JSON inválido.'}, status=400)

    descripcion = str(data.get('descripcion', '')).strip()
    correo      = str(data.get('correo_electronico', '')).strip()
    id_co       = str(data.get('id_co', '')).strip()
    id_cat      = data.get('id_categoria')
    id_sub      = data.get('id_subcategoria')

    faltantes = []
    if not id_co: faltantes.append('Centro de operación')
    if not id_cat: faltantes.append('Categoría')
    if not id_sub: faltantes.append('Subcategoría')
    if not correo: faltantes.append('Correo electrónico')
    if not descripcion: faltantes.append('Descripción')
    if faltantes:
        return JsonResponse({
            'ok': False, 'error': 'Faltan campos obligatorios: ' + ', '.join(faltantes) + '.'
        }, status=400)

    # Fecha estimada de solución fresca — el técnico recupera el tiempo
    # completo de atención de la subcategoría, en vez de heredar una fecha
    # que ya estaba vencida cuando rechazó (lo penalizaría injustamente).
    tiempo_dias = None
    try:
        sub = SubCategoria.objects.using(DB).get(IdSubCategoria=id_sub)
        tiempo_dias = sub.TiempoDias
    except SubCategoria.DoesNotExist:
        pass

    req.CO              = id_co
    req.IdCategoria     = id_cat
    req.IdSubCategoria  = id_sub
    req.Email           = correo
    req.Requerimiento   = descripcion
    req.FechaEstiSoluci = (
        sumar_dias_habiles(datetime.date.today(), tiempo_dias) if tiempo_dias else req.FechaEstiSoluci
    )
    req.IdEstado        = 2  # Asignado — vuelve directo al mismo técnico (IdUsuarioAsig no se toca)
    req.save(using=DB)

    _enviar_correo_correccion_tecnico(req)

    return JsonResponse({'ok': True, 'codigo': req.codigo()})


def _enviar_correo_aprobacion(request, req, area):
    if not area.CorreoJefe:
        logger.error(
            "No se envió correo de aprobación: Area IdArea=%s (%s) no tiene CorreoJefe configurado.",
            area.IdArea, area.NombreArea
        )
        return

    # request es opcional: cuando se llama fuera del ciclo request/response
    # (p. ej. desde _enviar_a_aprobacion_jefe) se cae a SITE_URL, igual que
    # ya hacen _enviar_correo_solucion y _enviar_correo_asignacion.
    base_url = request.build_absolute_uri('/').rstrip('/') if request else _obtener_link_base()
    link_aprobar  = f"{base_url}{PREFIJO_APP}/requerimiento/api/aprobar/{req.TokenAprobacion}/"
    link_rechazar = f"{base_url}{PREFIJO_APP}/requerimiento/api/rechazar/{req.TokenAprobacion}/"

    asunto = f"Aprobación requerida — Requerimiento {req.codigo()}"
    # Nombre real de la subcategoría (Compras / Solicitud de equipo) para el texto del correo.
    sub_correo = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
    subcategoria_correo = (sub_correo.Descripcion if sub_correo else '').strip().capitalize() or 'Soporte técnico externo'
    cuerpo_html = render_to_string('requerimientos/correo_aprobacion.html', {
        'req': req, 'area': area, 'link_aprobar': link_aprobar, 'link_rechazar': link_rechazar,
        'subcategoria': subcategoria_correo,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=f"Debes aprobar o rechazar el requerimiento {req.codigo()}. Aprobar: {link_aprobar}  Rechazar: {link_rechazar}",
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[area.CorreoJefe],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de aprobación -> %s (Requerimiento %s): send_mail devolvió %s",
            area.CorreoJefe, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de aprobación al jefe %s para el requerimiento %s",
            area.CorreoJefe, req.codigo()
        )


def _clasificacion_requiere_aprobacion(req):
    """True si la categoría/subcategoría ACTUAL del requerimiento exige
    aprobación del jefe de área.

    Única fuente de verdad de esa regla: la usan crear_requerimiento (vía
    las constantes), _enviar_a_aprobacion_jefe y la reclasificación del
    dashboard. Trabaja sobre lo que el objeto tenga en memoria, así se
    puede consultar ANTES de guardar un cambio de clasificación.
    """
    cat = Categoria.objects.using(DB).filter(IdCategoria=req.IdCategoria).first()
    sub = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
    sub_norm = _normaliza(sub.Descripcion if sub else '')
    return (
        _normaliza(cat.Descripcion if cat else '') == CATEGORIA_SOPORTE_EXTERNO
        and any(sub_norm.startswith(s) for s in SUBCATEGORIAS_REQUIEREN_APROBACION)
    )


def _resolver_id_prioridad(valor):
    """Traduce el campo Prioridad de una subcategoría a un IdPrioridad válido.

    mm_SubCategoria.Prioridad guarda el ID de la prioridad (1 Alta, 2 Media,
    3 Baja), NO su descripción. El campo está declarado CharField en el modelo
    pero la columna es numérica, así que Django lo entrega como int.

    La versión anterior lo buscaba con `Descripcion__iexact=valor`, o sea
    comparaba 'Baja' contra 3: nunca coincidía, y TODO requerimiento acababa
    en el fallback de Media, ignorando la configuración de su subcategoría.

    Se admiten las dos formas —id numérico y descripción en texto— para que la
    resolución no se vuelva a romper si algún día la columna cambia de tipo.
    Siempre se valida contra mm_Prioridad: nunca se guarda un id que no exista.

    Devuelve None si no se puede resolver; el llamador aplica su fallback.
    """
    if valor in (None, ''):
        return None
    txt = str(valor).strip()
    if not txt:
        return None
    filtro = {'IdPrioridad': int(txt)} if txt.isdigit() else {'Descripcion__iexact': txt}
    return (Prioridad.objects
            .using(DB)
            .filter(**filtro)
            .values_list('IdPrioridad', flat=True)
            .first())


def _recalcular_prioridad(req):
    """Pone en el requerimiento la prioridad de su subcategoría ACTUAL.

    Va de la mano de _recalcular_fecha_estimada: al reclasificar cambian el
    plazo Y la prioridad, y dejar la prioridad de la clasificación anterior
    desordenaría la bandeja del técnico y el indicador de prioridades.

    Solo escribe en memoria. Si la subcategoría no tiene prioridad
    configurada, o no resuelve a una fila de mm_Prioridad, deja la que el
    requerimiento ya tenía: la columna no admite NULL.
    """
    sub = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
    id_prioridad = _resolver_id_prioridad(sub.Prioridad if sub else None)
    if id_prioridad:
        req.IdPrioridad = id_prioridad


def _recalcular_fecha_estimada(req):
    """Recalcula FechaEstiSoluci con los días de plazo (hábiles, ver
    plazos.py) de la subcategoría ACTUAL del requerimiento, contando desde hoy.

    Cuenta desde hoy, no desde req.Fecha, por el mismo criterio que ya
    aplica api_corregir_requerimiento: al cambiar de clasificación no se
    debe heredar un plazo que era de otro tipo de trabajo (y que puede
    estar vencido), porque penalizaría al técnico y falsearía el indicador
    de cumplimiento.

    req.Fecha NO se toca: es el registro de cuándo lo pidió el usuario y
    es la fecha por la que agrupan los indicadores de tendencia.

    Solo escribe en memoria. Si la subcategoría no tiene TiempoDias, deja
    la fecha como estaba.
    """
    sub = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
    tiempo_dias = sub.TiempoDias if sub else None
    if not tiempo_dias:
        return
    req.FechaEstiSoluci = sumar_dias_habiles(datetime.date.today(), tiempo_dias)


def _enviar_a_aprobacion_jefe(req, request=None):
    """Devuelve un requerimiento YA CREADO al flujo de aprobación del jefe.

    Existe para el caso en que se corrige la categoría/subcategoría de un
    requerimiento y resulta que ahora sí exige aprobación: hoy nada cubre
    eso, porque `requiere_aprobacion` solo se evalúa al crear (ver
    crear_requerimiento). Ni la reasignación del dashboard ni el flujo de
    corrección lo re-evalúan, así que el requerimiento se queda con
    TokenAprobacion NULL y el jefe nunca se entera.

    Quita el técnico asignado a propósito: mientras el jefe no apruebe,
    nadie debe estar gestionándolo — mismo criterio que la bandeja de
    asignación del dashboard, que excluye los estados 7 y 8. Cuando el
    jefe apruebe, _asignar_tecnico_por_defecto lo reasigna solo.

    Devuelve (ok, detalle) para poder informar por qué no se hizo nada.
    No escribe si algo no cuadra: valida todo antes de tocar la fila.
    """
    if req.IdEstado in (4, 5, 6):
        return False, f'{req.codigo()} ya está cerrado/calificado/eliminado (estado {req.IdEstado}).'
    if req.IdEstado == 7:
        return False, f'{req.codigo()} ya está pendiente de aprobación.'

    if not _clasificacion_requiere_aprobacion(req):
        cat = Categoria.objects.using(DB).filter(IdCategoria=req.IdCategoria).first()
        sub = SubCategoria.objects.using(DB).filter(IdSubCategoria=req.IdSubCategoria).first()
        return False, (f'{req.codigo()} no exige aprobación con su categoría actual '
                       f'({(cat.Descripcion if cat else "")!r} / '
                       f'{(sub.Descripcion if sub else "")!r}).')

    solicitante = Usuario.objects.using(DB).filter(IdUsuario=req.IdUsuario).first()
    if not solicitante or not solicitante.IdArea:
        return False, f'El solicitante de {req.codigo()} no está vinculado a un área.'

    area = Area.objects.using(DB).filter(IdArea=solicitante.IdArea).first()
    if not area:
        return False, f'El área {solicitante.IdArea} del solicitante no existe.'
    if not area.CorreoJefe:
        return False, f'El área {area.NombreArea!r} no tiene CorreoJefe configurado.'

    # Si el propio solicitante es el jefe, no hay a quién pedirle aprobación
    # (mismo criterio que crear_requerimiento).
    if _normaliza(solicitante.Email) == _normaliza(area.CorreoJefe):
        return False, (f'El solicitante de {req.codigo()} ES el jefe del área '
                       f'{area.NombreArea!r}: no requiere aprobación de nadie.')

    jefe = Usuario.objects.using(DB).filter(Email__iexact=area.CorreoJefe, Estado=1).first()
    if not jefe:
        return False, (f'No hay usuario activo con el correo de jefe '
                       f'{area.CorreoJefe!r} del área {area.NombreArea!r}.')

    tecnico_anterior = req.NombreUsuariAsig
    req.TokenAprobacion  = uuid.uuid4().hex
    req.IdEstado         = 7      # Pendiente Aprobación
    req.IdJefeArea       = jefe.IdUsuario
    req.IdUsuarioAsig    = None   # nadie lo gestiona hasta que se apruebe
    req.NombreUsuariAsig = None
    req.FechaAprobacion  = None
    req.save(using=DB)

    _enviar_correo_aprobacion(request, req, area)
    # Avisarle al solicitante: su requerimiento retrocede de Asignado a
    # Pendiente Aprobación, y sin este aviso pensaría que se perdió.
    _crear_notificacion_portal(
        req, 'pendiente_aprobacion',
        f'{req.codigo()} quedó pendiente de aprobación',
        f'Se reclasificó y quedó a la espera de la autorización de tu jefe '
        f'del área {area.NombreArea}.'
    )
    logger.info(
        'Requerimiento %s devuelto a aprobación del jefe %s (IdUsuario=%s, área %s). '
        'Técnico anterior: %s.',
        req.codigo(), jefe.NombreCompleto, jefe.IdUsuario, area.NombreArea,
        tecnico_anterior or 'ninguno'
    )
    return True, (f'{req.codigo()} quedó pendiente de aprobación de '
                  f'{jefe.NombreCompleto} ({area.CorreoJefe}).')


def _enviar_correo_confirmacion(request, req, pendiente=False):
    if not req.Email:
        logger.warning(
            "No se envió correo de confirmación: Requerimiento %s no tiene Email.",
            req.codigo()
        )
        return
    base_url = request.build_absolute_uri('/').rstrip('/')
    link_seguimiento = (f"{base_url}{PREFIJO_APP}/requerimiento/seguimiento/"
                         f"?codigo={req.codigo()}&t={_token_seguimiento(req)}")

    asunto = f"Confirmación de tu requerimiento — {req.codigo()}"
    cuerpo_html = render_to_string('requerimientos/correo_confirmacion.html', {
        'req': req, 'link_seguimiento': link_seguimiento, 'pendiente': pendiente,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"Tu requerimiento {req.codigo()} fue registrado. "
                      f"Ingresa este código en la sección de Seguimiento para ver su estado: {req.codigo()}. "
                      f"Link: {link_seguimiento}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[req.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de confirmación -> %s (Requerimiento %s): send_mail devolvió %s",
            req.Email, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de confirmación a %s para el requerimiento %s",
            req.Email, req.codigo()
        )


def _enviar_correo_aprobado(request, req):
    """Avisa al solicitante que su jefe de área APROBÓ el requerimiento."""
    if not req.Email:
        logger.warning(
            "No se envió correo de aprobado: Requerimiento %s no tiene Email.",
            req.codigo()
        )
        return
    base_url = request.build_absolute_uri('/').rstrip('/')
    link_seguimiento = (f"{base_url}{PREFIJO_APP}/requerimiento/seguimiento/"
                         f"?codigo={req.codigo()}&t={_token_seguimiento(req)}")

    asunto = f"Tu requerimiento fue aprobado — {req.codigo()}"
    cuerpo_html = render_to_string('requerimientos/correo_aprobado.html', {
        'req': req, 'link_seguimiento': link_seguimiento,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"Tu jefe de área aprobó el requerimiento {req.codigo()}. "
                      f"Ya quedó habilitado para que el área de Tecnología lo gestione. "
                      f"Seguimiento: {link_seguimiento}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[req.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de aprobado -> %s (Requerimiento %s): send_mail devolvió %s",
            req.Email, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de aprobado a %s para el requerimiento %s",
            req.Email, req.codigo()
        )


def _enviar_correo_rechazo(request, req):
    """Avisa al solicitante que su jefe de área RECHAZÓ el requerimiento."""
    if not req.Email:
        logger.warning(
            "No se envió correo de rechazo: Requerimiento %s no tiene Email.",
            req.codigo()
        )
        return
    base_url = request.build_absolute_uri('/').rstrip('/')
    link_seguimiento = (f"{base_url}{PREFIJO_APP}/requerimiento/seguimiento/"
                         f"?codigo={req.codigo()}&t={_token_seguimiento(req)}")

    asunto = f"Tu requerimiento fue rechazado — {req.codigo()}"
    cuerpo_html = render_to_string('requerimientos/correo_rechazo.html', {
        'req': req, 'link_seguimiento': link_seguimiento,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"Tu jefe de área rechazó el requerimiento {req.codigo()}. "
                      f"Comunícate con tu jefe de área para más información. "
                      f"Seguimiento: {link_seguimiento}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[req.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de rechazo -> %s (Requerimiento %s): send_mail devolvió %s",
            req.Email, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de rechazo a %s para el requerimiento %s",
            req.Email, req.codigo()
        )


def _obtener_link_base():
    """Dominio base para construir links en correos enviados desde Signals.py,
    donde NO hay objeto request disponible (post_save se dispara fuera del ciclo
    request/response). Configura SITE_URL en settings.py para producción."""
    return getattr(settings, 'SITE_URL', 'https://app.montacargasamym.com:3878').rstrip('/')


def _enviar_correo_solucion(req):
    """Avisa al solicitante que su requerimiento fue solucionado (estado -> Cerrado).
    Se dispara desde Signals.py (post_save), por eso NO recibe request."""
    if not req.Email:
        logger.warning(
            "No se envió correo de solución: Requerimiento %s no tiene Email.",
            req.codigo()
        )
        return

    base_url = _obtener_link_base()
    link_seguimiento = f"{base_url}{PREFIJO_APP}/requerimiento/?seg={req.codigo()}"
    link_calificar   = f"{base_url}/CalificacionRequerimiento/calificar/{req.Codigo}/"

    asunto = f"Requerimiento solucionado — {req.codigo()}"

    # Evidencias que adjunto el tecnico al solucionar. Se manda
    # EmailMultiAlternatives en vez de send_mail porque send_mail no permite
    # adjuntar archivos.
    adjuntos = list(
        AdjuntoSolucion.objects.using(DB).filter(CodReq=req.Codigo).order_by('IdAdjunto')
    )

    # Los archivos se leen ANTES de armar el HTML: la plantilla necesita saber
    # cuáles alcanzaron a ir adjuntos y cuáles no cupieron.
    #
    # Cada archivo se lee con su propio try: si uno se borro del disco o no se
    # puede leer, el correo TIENE que salir igual. Avisar que el requerimiento
    # fue solucionado es mas importante que la evidencia, y perder el correo
    # por un archivo dejaria al solicitante sin enterarse de nada.
    archivos      = []   # (nombre original, contenido) que van adjuntos
    sin_adjuntar  = []   # nombres que no caben en el tope del correo
    total_bytes   = 0
    for a in adjuntos:
        ruta = os.path.join(
            settings.MEDIA_ROOT, SOLUCION_CARPETA, f'{a.IdAdjunto}_{a.NombreArchivo}'
        )
        try:
            with open(ruta, 'rb') as f:
                contenido = f.read()
        except Exception:
            logger.exception(
                "No se pudo adjuntar %s al correo de solución del requerimiento %s",
                ruta, req.codigo()
            )
            continue
        if total_bytes + len(contenido) > CORREO_SOLUCION_MAX_ADJUNTOS:
            sin_adjuntar.append(a.NombreArchivo)
            continue
        total_bytes += len(contenido)
        archivos.append((a.NombreArchivo, contenido))

    cuerpo_html = render_to_string('requerimientos/correo_solucion.html', {
        'req': req, 'link_seguimiento': link_seguimiento, 'link_calificar': link_calificar,
        'evidencias_adjuntas':    [nombre for nombre, _ in archivos],
        'evidencias_sin_adjuntar': sin_adjuntar,
    })

    texto_evidencias = ''
    if archivos:
        texto_evidencias = f"Evidencias adjuntas: {', '.join(n for n, _ in archivos)}. "

    mensaje = EmailMultiAlternatives(
        subject=asunto,
        body=(f"Tu requerimiento {req.codigo()} fue solucionado. "
              f"Solución: {req.Solucion or '(sin detalle)'}. "
              f"{texto_evidencias}"
              f"Califica la atención aquí: {link_calificar}"),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[req.Email],
    )
    mensaje.attach_alternative(cuerpo_html, 'text/html')

    # attach_file() usaria el nombre del disco, que lleva el IdAdjunto por
    # delante ("12_acta.pdf"). Al solicitante hay que mandarle el nombre
    # original, no el numero interno de la tabla.
    for nombre, contenido in archivos:
        mensaje.attach(nombre, contenido)

    try:
        enviados = mensaje.send(fail_silently=False)
        logger.info(
            "Correo de solución -> %s (Requerimiento %s): send devolvió %s, "
            "%s adjunto(s), %s sin adjuntar por tamaño",
            req.Email, req.codigo(), enviados, len(archivos), len(sin_adjuntar)
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de solución a %s para el requerimiento %s",
            req.Email, req.codigo()
        )


def _enviar_correo_rechazo_tecnico(req, motivo):
    """Avisa al solicitante que el técnico asignado rechazó su requerimiento
    por necesitar corrección (estado -> 9, Requiere corrección).

    A diferencia de _enviar_correo_solucion/_enviar_correo_asignacion, este
    NO se dispara desde una señal (Signals.py solo reacciona a IdEstado=4 o
    a cambios de IdUsuarioAsig) — se llama explícitamente desde
    dashboard.views.api_req_tic_accion al procesar la acción 'rechazar'."""
    if not req.Email:
        logger.warning(
            "No se envió correo de rechazo: Requerimiento %s no tiene Email.",
            req.codigo()
        )
        return

    base_url = _obtener_link_base()
    # ?corregir= (no ?seg=) — este link debe abrir directo el modal de
    # edición, no la vista de seguimiento (ver manejarLinkCorregir en
    # requerimientos.js). Usa el Codigo numérico, no el "REQ-0001" formateado.
    link_corregir = f"{base_url}{PREFIJO_APP}/requerimiento/?corregir={req.Codigo}"

    asunto = f"Requerimiento rechazado — {req.codigo()}"
    cuerpo_html = render_to_string('requerimientos/correo_rechazo_tecnico.html', {
        'req': req, 'motivo': motivo, 'link_corregir': link_corregir,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"Tu requerimiento {req.codigo()} fue rechazado por "
                      f"{req.NombreUsuariAsig or 'el técnico asignado'}. Motivo: {motivo}. "
                      f"Corrígelo aquí: {link_corregir}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[req.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de rechazo -> %s (Requerimiento %s): send_mail devolvió %s",
            req.Email, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de rechazo a %s para el requerimiento %s",
            req.Email, req.codigo()
        )


def _enviar_correo_asignacion(req, es_reasignacion=False):
    """Notifica al técnico que se le asignó (o reasignó) un requerimiento.
    Se dispara desde Signals.py (post_save), por eso NO recibe request."""
    if not req.IdUsuarioAsig:
        return

    try:
        tecnico = Usuario.objects.using(DB).get(IdUsuario=req.IdUsuarioAsig)
    except Usuario.DoesNotExist:
        logger.warning(
            "No se envió correo de asignación: Usuario IdUsuario=%s no existe (Requerimiento %s).",
            req.IdUsuarioAsig, req.codigo()
        )
        return

    if not tecnico.Email:
        logger.warning(
            "No se envió correo de asignación: técnico %s (IdUsuario=%s) no tiene Email (Requerimiento %s).",
            tecnico.NombreCompleto, tecnico.IdUsuario, req.codigo()
        )
        return

    base_url = _obtener_link_base()
    # ?ir=mis-requerimientos abre el Dashboard directo en "Mis Requerimientos"
    # (ver dashboard.html) en vez de dejarlo en la pantalla de inicio.
    link_ver = f"{base_url}{PREFIJO_APP}/inventario/?ir=mis-requerimientos"

    asunto = (f"Requerimiento reasignado — {req.codigo()}" if es_reasignacion
              else f"Nuevo requerimiento asignado — {req.codigo()}")
    cuerpo_html = render_to_string('requerimientos/correo_asignacion.html', {
        'req': req, 'tecnico': tecnico, 'link_ver': link_ver, 'es_reasignacion': es_reasignacion,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"Se te {'reasignó' if es_reasignacion else 'asignó'} el requerimiento {req.codigo()}. "
                      f"Ver: {link_ver}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[tecnico.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de asignación -> %s (Requerimiento %s, reasignación=%s): send_mail devolvió %s",
            tecnico.Email, req.codigo(), es_reasignacion, enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de asignación a %s para el requerimiento %s",
            tecnico.Email, req.codigo()
        )


def _enviar_correo_correccion_tecnico(req):
    """Avisa al técnico (IdUsuarioAsig) que el solicitante ya corrigió el
    requerimiento que él había rechazado (estado -> 2, Asignado de nuevo).
    Se dispara explícitamente desde api_corregir_requerimiento, no desde
    una señal — igual que _enviar_correo_rechazo_tecnico."""
    if not req.IdUsuarioAsig:
        return

    try:
        tecnico = Usuario.objects.using(DB).get(IdUsuario=req.IdUsuarioAsig)
    except Usuario.DoesNotExist:
        logger.warning(
            "No se envió correo de corrección: Usuario IdUsuario=%s no existe (Requerimiento %s).",
            req.IdUsuarioAsig, req.codigo()
        )
        return

    if not tecnico.Email:
        logger.warning(
            "No se envió correo de corrección: técnico %s (IdUsuario=%s) no tiene Email (Requerimiento %s).",
            tecnico.NombreCompleto, tecnico.IdUsuario, req.codigo()
        )
        return

    base_url = _obtener_link_base()
    # ?ir=mis-requerimientos abre el Dashboard directo en "Mis Requerimientos"
    # (ver dashboard.html) en vez de dejarlo en la pantalla de inicio.
    link_ver = f"{base_url}{PREFIJO_APP}/inventario/?ir=mis-requerimientos"

    asunto = f"Requerimiento corregido — {req.codigo()}"
    cuerpo_html = render_to_string('requerimientos/correo_correccion.html', {
        'req': req, 'tecnico': tecnico, 'link_ver': link_ver,
    })

    try:
        enviados = send_mail(
            subject=asunto,
            message=(f"El solicitante ya corrigió el requerimiento {req.codigo()} que habías rechazado. "
                      f"Ver: {link_ver}"),
            from_email=settings.DEFAULT_FROM_EMAIL,
            recipient_list=[tecnico.Email],
            html_message=cuerpo_html,
            fail_silently=False,
        )
        logger.info(
            "Correo de corrección -> %s (Requerimiento %s): send_mail devolvió %s",
            tecnico.Email, req.codigo(), enviados
        )
    except Exception:
        logger.exception(
            "FALLÓ el envío del correo de corrección a %s para el requerimiento %s",
            tecnico.Email, req.codigo()
        )


def _crear_notificacion_portal(req, tipo, titulo, mensaje):
    """Igual que Signals._crear_notificacion, pero para los eventos que se
    disparan desde una vista (aprobar/rechazar) en vez de un post_save.
    FechaCreacion no admite NULL en la BD — hay que fijarlo a mano."""
    try:
        Notificacion.objects.using(DB).create(
            CedulaUsuario=req.CedulaUsuario, Tipo=tipo, Codigo=req.Codigo,
            Titulo=titulo, Mensaje=mensaje, FechaCreacion=datetime.datetime.now(),
        )
    except Exception:
        logger.exception("No se pudo crear la notificación '%s' para %s", tipo, req.codigo())


@require_GET
def aprobar_requerimiento(request, token):
    try:
        req = Requerimiento.objects.using(DB).get(TokenAprobacion=token, IdEstado=7)
    except Requerimiento.DoesNotExist:
        return render(request, 'requerimientos/aprobacion_resultado.html', {'invalido': True})

    req.IdEstado        = 1  # Abierto
    req.FechaAprobacion = datetime.datetime.now()
    req.TokenAprobacion = None
    req.save(using=DB)
    _enviar_correo_aprobado(request, req)
    _crear_notificacion_portal(
        req, 'aprobado', f'{req.codigo()} fue aprobado',
        'Tu jefe de área lo aprobó. Ya quedó habilitado para que Tecnología lo gestione.'
    )
    # Recién ahora es gestionable (pasó de 7 a 1), así que este es el momento
    # de asignarle el técnico de su categoría. En el rechazo (estado 8) no se
    # hace nunca: no hay nada que gestionar.
    #
    # Va en try/except porque la aprobación YA se guardó: un fallo al asignar
    # no debe mostrarle al jefe una página de error haciéndole creer que no
    # aprobó (volvería a hacer clic y el link ya estaría invalidado).
    try:
        _asignar_tecnico_por_defecto(req)
    except Exception:
        logger.exception(
            'La aprobación de %s se guardó correctamente, pero falló la '
            'asignación automática del técnico.', req.codigo()
        )
    return render(request, 'requerimientos/aprobacion_resultado.html', {'accion': 'aprobado', 'req': req})


@require_GET
def rechazar_requerimiento(request, token):
    try:
        req = Requerimiento.objects.using(DB).get(TokenAprobacion=token, IdEstado=7)
    except Requerimiento.DoesNotExist:
        return render(request, 'requerimientos/aprobacion_resultado.html', {'invalido': True})

    req.IdEstado        = 8  # Rechazado
    req.FechaAprobacion = datetime.datetime.now()
    req.TokenAprobacion = None
    req.save(using=DB)
    _enviar_correo_rechazo(request, req)
    _crear_notificacion_portal(
        req, 'rechazado', f'{req.codigo()} fue rechazado',
        'Tu jefe de área lo rechazó. Comunícate con él para más información.'
    )
    return render(request, 'requerimientos/aprobacion_resultado.html', {'accion': 'rechazado', 'req': req})


def _comentario_evaluacion(ev):
    """Comentario de una evaluación listo para mostrar ('' si no hay).

    57 evaluaciones guardaron el TEXTO "None" (ver calificar_requerimiento);
    no se muestran como si el usuario hubiera escrito eso.
    """
    texto = ((ev.Comentario if ev else '') or '').strip()
    return '' if texto.lower() == 'none' else texto


@csrf_exempt
@require_POST
def calificar_requerimiento(request):
    """Guarda la calificación del solicitante.

    Son dos calificaciones de 1 a 5:
      - la solución del requerimiento -> columna Evaluacion (como siempre);
      - la calidad de la respuesta    -> columna CalidadRequerimiento.
    Si alguna es CALIFICACION_UMBRAL_BAJA o menos, el comentario es
    obligatorio y debe tener más de COMENTARIO_CALIF_MIN caracteres. El
    portal valida lo mismo, pero aquí se repite porque la petición puede
    llegar sin pasar por la página.

    Solo se califica un requerimiento en estado 4 (Solucionado): al guardar
    pasa a 6 (Calificado), así que no se puede calificar dos veces.
    """
    try:
        data    = json.loads(request.body)
        cal     = int(data.get('calificacion') or 0)
        calidad = int(data.get('calidad') or 0)
        pk      = int(str(data.get('codigo') or '').strip().upper().replace('REQ-', ''))
    except (ValueError, TypeError, AttributeError):
        return JsonResponse({'ok': False, 'error': 'Solicitud inválida.'}, status=400)

    if not (1 <= cal <= 5):
        return JsonResponse({'ok': False, 'error': 'Califica la solución del requerimiento (de 1 a 5 estrellas).'})
    if not (1 <= calidad <= 5):
        # Una versión vieja del portal guardada en el navegador no envía esta
        # calificación: el mensaje le dice al usuario cómo salir de ahí.
        return JsonResponse({'ok': False, 'error': (
            'Califica la calidad de respuesta (de 1 a 5 estrellas). '
            'Si no ves esa pregunta, recarga la página con Ctrl+F5.')})

    # `or ''`: el portal mandaba null cuando no había comentario y str(None)
    # guardaba el TEXTO "None" en la base (así quedaron 57 evaluaciones).
    comentario = str(data.get('comentario') or '').strip()

    try:
        req = Requerimiento.objects.using(DB).get(pk=pk)
    except Requerimiento.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Requerimiento no encontrado.'}, status=404)

    # Solo uno solucionado y sin calificar. Al guardar pasa a 6, así que este
    # mismo control impide calificarlo dos veces.
    if req.IdEstado != 4:
        return JsonResponse({'ok': False, 'error': 'Solo puedes calificar requerimientos cerrados.'})

    # len() cuenta caracteres reales; la página cuenta igual ([...texto].length)
    # para que las dos validaciones no discrepen con tildes o emojis.
    if min(cal, calidad) <= CALIFICACION_UMBRAL_BAJA and len(comentario) <= COMENTARIO_CALIF_MIN:
        return JsonResponse({'ok': False, 'error': (
            f'Como calificaste con {CALIFICACION_UMBRAL_BAJA} estrellas o menos, el comentario es '
            f'obligatorio y debe tener más de {COMENTARIO_CALIF_MIN} caracteres.')})

    try:
        # Evaluación y cambio de estado juntos: o quedan los dos o ninguno.
        with transaction.atomic(using=DB):
            ev = (EvaluacionReq.objects.using(DB)
                  .filter(IdReq=pk).order_by('-IdEvaluacion').first()) or EvaluacionReq(IdReq=pk)
            ev.Evaluacion           = cal
            ev.CalidadRequerimiento = calidad
            ev.Comentario           = comentario or None
            ev.save(using=DB)

            req.IdEstado = 6  # Calificado
            req.save(using=DB)
    except Exception:
        logger.exception('No se pudo guardar la calificación de %s', req.codigo())
        return JsonResponse({'ok': False, 'error': 'No se pudo guardar la calificación. Intenta de nuevo.'},
                            status=500)

    return JsonResponse({'ok': True})


# ────────────────────────── ADJUNTOS ──────────────────────────

@csrf_exempt
@require_POST
def api_adjuntar_archivo(request, codigo):
    """
    Sube UN archivo (cualquier tipo, máx 5 MB) y lo asocia al requerimiento
    `codigo`. Se llama justo después de crear_requerimiento, en un segundo
    paso, porque crear_requerimiento recibe JSON puro (no puede llevar
    binarios). Guarda la fila en la tabla ya existente mm_ImagenesAdjuntos
    (IdImagen, CodReq, NombreImagen) y el archivo físico en
    MEDIA_ROOT/requerimientos_adjuntos/{IdImagen}_{nombre_original}.
    """
    try:
        req = Requerimiento.objects.using(DB).get(pk=codigo)
    except Requerimiento.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Requerimiento no encontrado.'}, status=404)

    archivo = request.FILES.get('archivo')
    if not archivo:
        return JsonResponse({'ok': False, 'error': 'No se recibió ningún archivo.'}, status=400)

    if archivo.size > ADJUNTO_MAX_BYTES:
        return JsonResponse({
            'ok': False,
            'error': f'El archivo supera el máximo permitido de {ADJUNTO_MAX_BYTES // (1024*1024)} MB.'
        }, status=400)

    try:
        imagen = ImagenAdjunta.objects.using(DB).create(
            CodReq=req.Codigo, NombreImagen=archivo.name
        )

        carpeta = os.path.join(settings.MEDIA_ROOT, ADJUNTO_CARPETA)
        os.makedirs(carpeta, exist_ok=True)
        nombre_disco = f'{imagen.IdImagen}_{archivo.name}'
        ruta_disco   = os.path.join(carpeta, nombre_disco)
        with open(ruta_disco, 'wb+') as destino:
            for chunk in archivo.chunks():
                destino.write(chunk)

        url = f'{settings.MEDIA_URL}{ADJUNTO_CARPETA}/{nombre_disco}'
        logger.info(
            "Adjunto guardado para Requerimiento %s: %s (IdImagen=%s)",
            req.codigo(), archivo.name, imagen.IdImagen
        )
        return JsonResponse({'ok': True, 'id_imagen': imagen.IdImagen, 'nombre': archivo.name, 'url': url})
    except Exception as e:
        logger.exception("Falló la subida del adjunto para el requerimiento %s", codigo)
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


# ────────────────────────── GESTIÓN DE USUARIOS ──────────────────────────

@login_required
@require_GET
def api_usuarios_req(request):
    search = request.GET.get('q', '').strip()
    page   = int(request.GET.get('page', 1))
    size   = int(request.GET.get('size', 10))

    qs = Usuario.objects.using(DB).filter(Estado=1).order_by('NombreCompleto')
    if search:
        qs = qs.filter(NombreCompleto__icontains=search) | \
             Usuario.objects.using(DB).filter(Estado=1, Cedula__icontains=search)

    total    = qs.count()
    usuarios = list(qs[(page-1)*size : page*size])

    cargo_ids  = [u.IdCargo     for u in usuarios if u.IdCargo]
    co_ids     = [u.IdCO        for u in usuarios if u.IdCO]
    tipo_ids   = [u.TipoUsuario for u in usuarios if u.TipoUsuario]
    cargos_map = {c.IdCargo: c.Descripcion       for c in Cargo.objects.using(DB).filter(IdCargo__in=cargo_ids)}
    cos_map    = {c.IdCo: c.Descripcion          for c in CentroOperacion.objects.using(DB).filter(IdCo__in=co_ids)}
    tipos_map  = {t.idTipoUsuario: t.Descripcion for t in TipoUsuario.objects.using(DB).filter(idTipoUsuario__in=tipo_ids)}

    data = [{
        'id':              u.IdUsuario,
        'cedula': str(u.Cedula),
        'nombre':          u.NombreCompleto,
        'cargo':           cargos_map.get(u.IdCargo, ''),
        'co':              cos_map.get(u.IdCO, ''),
        'correo':          u.Email or '',
        'fecha':           u.FechaCreacion.strftime('%Y-%m-%d') if u.FechaCreacion else '',
        'tipo_usuario':    tipos_map.get(u.TipoUsuario, '') if u.TipoUsuario else '',
        'tipo_usuario_id': u.TipoUsuario or '',
    } for u in usuarios]

    return JsonResponse({'ok': True, 'total': total, 'page': page, 'size': size, 'results': data})


@login_required
@csrf_exempt
@require_POST
@requiere_pantalla('gestion-usuarios', bloquear_solo_lectura=True)
def api_usuario_req_crear(request):
    try:
        body     = json.loads(request.body)
        cedula   = body.get('cedula', '').strip()
        nombre   = body.get('nombre', '').strip()
        correo   = body.get('correo', '').strip()
        password = body.get('password', '').strip()
        tipo     = body.get('tipo_usuario') or None
        co_id    = body.get('co_id') or None
        cargo_id = body.get('cargo_id') or None

        if not cedula or not nombre or not password:
            return JsonResponse({'ok': False, 'error': 'Cédula, nombre y contraseña son requeridos'}, status=400)
        if not tipo:
            return JsonResponse({'ok': False, 'error': 'El tipo de usuario es requerido'}, status=400)
        if Usuario.objects.using(DB).filter(Cedula=cedula).exists():
            return JsonResponse({'ok': False, 'error': 'Ya existe un usuario con esa cédula'}, status=400)

        co_id    = body.get('co_id') or None
        cargo_id = body.get('cargo_id') or None
        u = Usuario(
                Cedula         = cedula,
                NombreCompleto = nombre,
                Email          = correo,
                Contrasena     = make_password(password),
                TipoUsuario    = tipo,
                IdCO           = co_id,
                IdCargo        = cargo_id,
                FechaCreacion  = datetime.datetime.now(),
                Estado         = 1,
            )
        u.save(using=DB)
        return JsonResponse({'ok': True, 'id': u.IdUsuario})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@login_required
@csrf_exempt
@require_POST
@requiere_pantalla('gestion-usuarios', bloquear_solo_lectura=True)
def api_usuario_req_editar(request, pk):
    try:
        u    = Usuario.objects.using(DB).get(IdUsuario=pk)
        body = json.loads(request.body)
        if body.get('nombre'):       u.NombreCompleto = body['nombre']
        if body.get('correo'):       u.Email          = body['correo']
        if body.get('tipo_usuario'): u.TipoUsuario    = body['tipo_usuario']
        if body.get('password'):     u.Contrasena     = make_password(body['password'])
        if body.get('co_id'):        u.IdCO           = body['co_id']
        if body.get('cargo_id'):     u.IdCargo        = body['cargo_id']
        u.save(using=DB)
        return JsonResponse({'ok': True})
    except Usuario.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Usuario no encontrado'}, status=404)
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@login_required
@csrf_exempt
@require_POST
@requiere_pantalla('gestion-usuarios', bloquear_solo_lectura=True)
def api_usuario_req_eliminar(request, pk):
    try:
        u        = Usuario.objects.using(DB).get(IdUsuario=pk)
        u.Estado = 0   # baja lógica
        u.save(using=DB)
        return JsonResponse({'ok': True})
    except Usuario.DoesNotExist:
        return JsonResponse({'ok': False, 'error': 'Usuario no encontrado'}, status=404)
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@login_required
@require_GET
def api_req_tipos_usuario(request):
    tipos = TipoUsuario.objects.using(DB).order_by('Descripcion')
    data = [{'id': t.idTipoUsuario, 'nombre': t.Descripcion} for t in tipos]
    return JsonResponse({'ok': True, 'results': data})

# ────────────────────────── SEGUIMIENTO PÚBLICO (link del correo) ──────────────────────────

ESTADOS_PUBLICO = {
    1: 'Abierto', 2: 'Asignado', 3: 'En Proceso', 4: 'Cerrado',
    5: 'Eliminado', 6: 'Calificado', 7: 'Pendiente Aprobación', 8: 'Rechazado',
    9: 'Requiere corrección',
}


def seguimiento_publico(request):
    """
    Página pública (sin login, sin cédula) que abre desde el link de los
    correos de confirmación / aprobado / rechazado.
    Solo renderiza el cascarón; el contenido lo carga el JS con la API de abajo.
    """
    codigo = request.GET.get('codigo', '').strip()
    token  = request.GET.get('t', '').strip()
    return render(request, 'requerimientos/seguimiento_publico.html', {
        'codigo': codigo,
        'token': token,
    })


@require_GET
def api_seguimiento_publico(request):
    """
    Devuelve el detalle de UN requerimiento, sin cédula, validando el token
    calculado en _token_seguimiento. Mismo shape de datos que usa el modal
    en requerimientos.html (para reusar buildTripSteps/estBadge tal cual).
    """
    codigo = request.GET.get('codigo', '').strip()
    token  = request.GET.get('t', '').strip()

    if not codigo or not token:
        return JsonResponse({'ok': False, 'error': 'Link inválido.'}, status=400)

    try:
        pk = int(codigo.replace('REQ-', '').lstrip('0') or '0')
        req = Requerimiento.objects.using(DB).get(pk=pk)
    except (Requerimiento.DoesNotExist, ValueError):
        return JsonResponse({'ok': False, 'error': 'Requerimiento no encontrado.'}, status=404)

    if token != _token_seguimiento(req):
        return JsonResponse({'ok': False, 'error': 'Link inválido o vencido.'}, status=403)

    categoria_txt = ''
    if req.IdCategoria:
        try:
            categoria_txt = Categoria.objects.using(DB).get(IdCategoria=req.IdCategoria).Descripcion
        except Categoria.DoesNotExist:
            pass

    subcategoria_txt = ''
    if req.IdSubCategoria:
        try:
            subcategoria_txt = SubCategoria.objects.using(DB).get(IdSubCategoria=req.IdSubCategoria).Descripcion
        except SubCategoria.DoesNotExist:
            pass

    # Recalculado a partir de categoría + subcategoría (mismo criterio que
    # crear_requerimiento), no de IdJefeArea: ese campo queda poblado en
    # CUALQUIER requerimiento del área, no solo en los que de verdad pasaron
    # por aprobación.
    requiere_aprobacion = (
        _normaliza(categoria_txt) == CATEGORIA_SOPORTE_EXTERNO
        and any(_normaliza(subcategoria_txt).startswith(s) for s in SUBCATEGORIAS_REQUIEREN_APROBACION)
    )

    evaluacion = EvaluacionReq.objects.using(DB).filter(IdReq=req.Codigo).first()

    data = {
        'codigo':              req.codigo(),
        # Como texto legible: str() de estas columnas daba "2026-10-22 00:00:00".
        'fecha_creacion':      req.Fecha.strftime('%d/%m/%Y') if req.Fecha else '',
        'requerimiento':       req.Requerimiento or '',
        'area':                categoria_txt,
        'responsable':         req.NombreUsuariAsig or '',
        'plan_accion':         req.PlanAccion or '',
        'solucion':            req.Solucion or '',
        'fecha_solucion':      req.FechaRealSoluci.strftime('%d/%m/%Y') if req.FechaRealSoluci else '',
        'estado':              ESTADOS_PUBLICO.get(req.IdEstado, str(req.IdEstado or '')),
        'requiere_aprobacion': requiere_aprobacion,
        'fecha_aprobacion':    str(req.FechaAprobacion) if req.FechaAprobacion else '',
        'calificacion':        evaluacion.Evaluacion if evaluacion else None,
        'comentario_evaluacion': evaluacion.Comentario if evaluacion else '',
        'motivo_rechazo':      req.MotivoRechazo or '',
    }
    return JsonResponse({'ok': True, 'data': data})


# ────────────────────────── NOTIFICACIONES (campanita) ──────────────────────────

# Estados en los que un requerimiento sigue "vivo" y por lo tanto puede
# considerarse vencido si ya pasó su FechaEstiSoluci.
ESTADOS_VENCIMIENTO_ACTIVO = [1, 2, 3, 7]  # Abierto, Asignado, En Proceso, Pendiente Aprobación


@require_GET
def mis_notificaciones(request):
    """
    Todo lo que debe verse en la campanita para un usuario, en un solo viaje:
      - notificaciones reales guardadas en BD (asignado/aprobado/rechazado/solucionado)
      - requerimientos solucionados sin calificar (estos además bloquean crear uno nuevo)
      - requerimientos vencidos por SLA (ya pasó FechaEstiSoluci y sigue abierto)
    """
    cedula = request.GET.get('cedula', '').strip()
    if not cedula:
        return JsonResponse({'ok': False, 'error': 'Cédula requerida.'}, status=400)

    # Solo las NO leídas: la campanita es una bandeja de pendientes, igual
    # que la del dashboard. Al marcar una como leída desaparece del panel;
    # el histórico completo del requerimiento se ve en "Mis Requerimientos",
    # no aquí.
    notifs = list(
        Notificacion.objects
        .using(DB)
        .filter(CedulaUsuario=cedula, Leida=False)
        .order_by('-FechaCreacion')[:30]
    )
    data_notifs = [{
        'id':     n.IdNotificacion,
        'tipo':   n.Tipo,
        'codigo': f'REQ-{n.Codigo:04d}' if n.Codigo else None,
        'titulo': n.Titulo,
        'mensaje': n.Mensaje,
        'leida':  n.Leida,
        'fecha':  n.FechaCreacion.strftime('%d/%m/%Y %H:%M') if n.FechaCreacion else '',
    } for n in notifs]

    hoy = datetime.date.today()
    vencidos = list(
        Requerimiento.objects
        .using(DB)
        .filter(CedulaUsuario=cedula, IdEstado__in=ESTADOS_VENCIMIENTO_ACTIVO, FechaEstiSoluci__lt=hoy)
    )
    data_vencidos = [{'codigo': r.codigo(), 'fecha_estimada': r.FechaEstiSoluci.strftime('%d/%m/%Y') if r.FechaEstiSoluci else ''} for r in vencidos]

    pendientes_calificar = list(
        Requerimiento.objects.using(DB).filter(
            CedulaUsuario=cedula, IdEstado=4,
            FechaRealSoluci__gte=FECHA_INICIO_PENDIENTES_CALIFICAR)
    )
    data_pendientes = [r.codigo() for r in pendientes_calificar]

    # notifs ya viene filtrado a Leida=False, así que todas cuentan.
    total_alertas = len(notifs) + len(data_vencidos) + len(data_pendientes)

    return JsonResponse({
        'ok': True,
        'notificaciones':       data_notifs,
        'vencidos':             data_vencidos,
        'pendientes_calificar': data_pendientes,
        'total_alertas':        total_alertas,
    })


@csrf_exempt
@require_POST
def marcar_notificacion_leida(request, pk):
    """Marca UNA notificación como leída.

    Exige la cédula del dueño en el body. El portal no tiene sesión
    iniciada —se identifica por documento—, así que sin ese filtro
    cualquiera podría marcar como leída la notificación de otra persona
    con solo conocer el IdNotificacion, que es un consecutivo y se adivina
    probando números.

    Se usa update() y no save(): es una sola sentencia atómica y evita
    reescribir el resto de las columnas de la fila.
    """
    try:
        data = json.loads(request.body or '{}')
    except json.JSONDecodeError:
        return JsonResponse({'ok': False, 'error': 'JSON inválido.'}, status=400)

    cedula = str(data.get('cedula', '')).strip()
    if not cedula:
        return JsonResponse({'ok': False, 'error': 'Cédula requerida.'}, status=400)

    try:
        mias = Notificacion.objects.using(DB).filter(
            IdNotificacion=pk, CedulaUsuario=cedula
        )
        if not mias.exists():
            # Mismo mensaje tanto si no existe como si es de otro usuario:
            # no hay que confirmarle a nadie que un IdNotificacion ajeno sí
            # existe.
            return JsonResponse({'ok': False, 'error': 'Notificación no encontrada.'}, status=404)
        mias.filter(Leida=False).update(Leida=True)
        return JsonResponse({'ok': True})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


@csrf_exempt
@require_POST
def marcar_notificaciones_leidas(request):
    """Marca como leídas TODAS las notificaciones de un usuario (se usa al
    abrir el panel de la campanita)."""
    try:
        data   = json.loads(request.body)
        cedula = str(data.get('cedula', '')).strip()
        if not cedula:
            return JsonResponse({'ok': False, 'error': 'Cédula requerida.'}, status=400)
        Notificacion.objects.using(DB).filter(CedulaUsuario=cedula, Leida=False).update(Leida=True)
        return JsonResponse({'ok': True})
    except Exception as e:
        return JsonResponse({'ok': False, 'error': str(e)}, status=500)


# ────────────────────────── MICROSOFT TEAMS — botón de ayuda ──────────────────────────
# Presencia en vivo (Disponible/Ocupado/Ausente/Desconectado) del contacto
# de soporte configurado en TEAMS_SUPPORT_EMAIL, para el botón "¿Necesitas
# ayuda?" del portal. Se autentica contra Microsoft Graph con un token de
# APLICACIÓN (client_credentials) — no depende de que el visitante inicie
# sesión con ninguna cuenta. Requiere permiso Presence.Read.All (aplicación,
# con consentimiento de administrador) en el registro de Azure AD.

_teams_token_cache = {'token': None, 'expira': 0}

# Traducción de los estados de presencia de Teams a español + color, con el
# mismo lenguaje visual (verde/rojo/amarillo/gris) que usa Teams.
TEAMS_ESTADOS = {
    'Available':       ('Disponible',            'green'),
    'AvailableIdle':    ('Disponible (inactivo)', 'green'),
    'Busy':             ('Ocupado',               'red'),
    'BusyIdle':         ('Ocupado (inactivo)',    'red'),
    'DoNotDisturb':     ('No molestar',           'red'),
    'BeRightBack':      ('Vuelvo enseguida',      'yellow'),
    'Away':             ('Ausente',               'yellow'),
    'Offline':          ('Desconectado',          'gray'),
    'PresenceUnknown':  ('Desconocido',           'gray'),
}


def _obtener_token_graph():
    """Token de aplicación para Microsoft Graph, cacheado en memoria del
    proceso hasta 5 minutos antes de vencer (normalmente dura 1 hora)."""
    ahora = time.time()
    if _teams_token_cache['token'] and ahora < _teams_token_cache['expira']:
        return _teams_token_cache['token']

    if not (settings.TEAMS_TENANT_ID and settings.TEAMS_CLIENT_ID and settings.TEAMS_CLIENT_SECRET):
        raise RuntimeError('Microsoft Teams no está configurado (faltan TEAMS_TENANT_ID/CLIENT_ID/CLIENT_SECRET).')

    resp = requests.post(
        f'https://login.microsoftonline.com/{settings.TEAMS_TENANT_ID}/oauth2/v2.0/token',
        data={
            'client_id':     settings.TEAMS_CLIENT_ID,
            'client_secret': settings.TEAMS_CLIENT_SECRET,
            'scope':         'https://graph.microsoft.com/.default',
            'grant_type':    'client_credentials',
        },
        timeout=10,
    )
    resp.raise_for_status()
    data  = resp.json()
    token = data['access_token']
    _teams_token_cache['token']  = token
    _teams_token_cache['expira'] = ahora + data.get('expires_in', 3600) - 300  # 5 min de margen
    return token


_agente_nombre_cache = {'nombre': None, 'expira': 0}


def _obtener_nombre_agente(correo, token):
    """Nombre para mostrar del agente de soporte, cacheado en memoria del
    proceso 1 hora (cambia muy rara vez, no vale la pena consultarlo en
    cada poll de presencia)."""
    ahora = time.time()
    if _agente_nombre_cache['nombre'] is not None and ahora < _agente_nombre_cache['expira']:
        return _agente_nombre_cache['nombre']

    nombre = ''
    try:
        resp = requests.get(
            f'https://graph.microsoft.com/v1.0/users/{correo}',
            headers={'Authorization': f'Bearer {token}'},
            params={'$select': 'displayName'},
            timeout=10,
        )
        resp.raise_for_status()
        nombre = resp.json().get('displayName', '') or ''
    except Exception:
        logger.exception('No se pudo consultar el nombre del agente de Teams para %s', correo)

    _agente_nombre_cache['nombre'] = nombre
    _agente_nombre_cache['expira'] = ahora + 3600
    return nombre


@require_GET
def api_teams_presence(request):
    """
    Presencia en tiempo real del contacto de soporte. Si Teams no está
    configurado todavía, o falla la consulta (token, permisos, red), NUNCA
    rompe la página — responde 'Desconocido' y el botón de abrir chat en
    Teams sigue funcionando igual, solo sin el indicador de estado.
    """
    correo = settings.TEAMS_SUPPORT_EMAIL
    if not correo:
        return JsonResponse({'ok': True, 'estado': 'Desconocido', 'color': 'gray', 'correo': '', 'nombre': ''})

    try:
        token = _obtener_token_graph()
        resp = requests.get(
            f'https://graph.microsoft.com/v1.0/users/{correo}/presence',
            headers={'Authorization': f'Bearer {token}'},
            timeout=10,
        )
        resp.raise_for_status()
        disponibilidad = resp.json().get('availability', 'PresenceUnknown')
        etiqueta, color = TEAMS_ESTADOS.get(disponibilidad, ('Desconocido', 'gray'))
        nombre = _obtener_nombre_agente(correo, token)
        return JsonResponse({'ok': True, 'estado': etiqueta, 'color': color, 'correo': correo, 'nombre': nombre})
    except Exception:
        logger.exception('No se pudo consultar la presencia de Teams para %s', correo)
        return JsonResponse({'ok': True, 'estado': 'Desconocido', 'color': 'gray', 'correo': correo, 'nombre': ''})


@require_GET
def api_teams_agente_foto(request):
    """
    Foto de perfil (Microsoft 365) del agente de soporte, servida como
    proxy — el navegador nunca ve el token de Graph. Si el agente no tiene
    foto configurada, o falla la consulta, responde 404 y el frontend
    simplemente no muestra imagen (queda el círculo vacío).
    """
    correo = settings.TEAMS_SUPPORT_EMAIL
    if not correo:
        return HttpResponse(status=404)
    try:
        token = _obtener_token_graph()
        resp = requests.get(
            f'https://graph.microsoft.com/v1.0/users/{correo}/photo/$value',
            headers={'Authorization': f'Bearer {token}'},
            timeout=10,
        )
        if resp.status_code != 200:
            logger.warning(
                'Graph rechazó la foto del agente de Teams (%s): status=%s body=%s',
                correo, resp.status_code, resp.text[:500],
            )
            return HttpResponse(status=404)
        return HttpResponse(resp.content, content_type=resp.headers.get('Content-Type', 'image/jpeg'))
    except Exception:
        logger.exception('No se pudo consultar la foto del agente de Teams para %s', correo)
        return HttpResponse(status=404)