from django.shortcuts import render, redirect
from django.contrib import messages
from django.contrib.auth import authenticate, login, logout
from requerimientos.models import Usuario as UsuarioReq

DB_REQ = 'requerimientos'

def Login(request):
    if request.method == "POST":
        documento  = request.POST.get('documento')
        contrasena = request.POST.get('contrasena')

        user = authenticate(request, username=documento, password=contrasena)
        if user is not None:
            login(request, user)
            request.session['usuario'] = user.username

            try:
                usr_req = UsuarioReq.objects.using(DB_REQ).get(
                    Cedula=user.username, Estado=1
                )
                request.session['req_user_id']      = usr_req.IdUsuario
                request.session['req_user_nombre']  = usr_req.NombreCompleto
                request.session['req_tipo_usuario'] = usr_req.TipoUsuario or 0
                # ← AQUÍ EN ESTA LÍNEA AGREGAS:
                partes = usr_req.NombreCompleto.split()
                request.session['req_user_primer_nombre'] = partes[2] if len(partes) >= 3 else partes[0]

            except UsuarioReq.DoesNotExist:
                request.session['req_user_id']            = None
                request.session['req_user_nombre']        = user.get_full_name() or user.username
                request.session['req_tipo_usuario']       = 0
                request.session['req_user_primer_nombre'] = user.username

            return redirect('dashboard')
        else:
            messages.error(request, "Documento o contraseña incorrecta")

    return render(request, "index/login.html")


def Logout(request):
    logout(request)
    return redirect('login')


# ═══════════════════════════════════════════════════════════════════════
# RECUPERAR CONTRASEÑA (solo usuarios que entran al login de Systraker)
# ═══════════════════════════════════════════════════════════════════════
#
# Flujo: el usuario escribe su documento → si es un usuario ACTIVO de
# Systraker con correo, se le envía un enlace firmado → en ese enlace crea
# su nueva contraseña → vuelve al login.
#
# Usa el generador de enlaces de Django (PasswordResetTokenGenerator): el
# enlace va firmado con la SECRET_KEY y con el hash de la contraseña y el
# último login del usuario, así que no se guarda nada en la base y deja de
# servir solo en cuanto se usa (cambia la contraseña) o el usuario inicia
# sesión. Además vence a los RECUPERAR_VIGENCIA_MIN minutos.
#
# Nunca se registran en el log contraseñas, enlaces ni documentos.

import logging
import threading

from django.conf import settings
from django.contrib.auth import get_user_model
from django.contrib.auth.password_validation import validate_password
from django.contrib.auth.tokens import PasswordResetTokenGenerator
from django.core.cache import cache
from django.core.exceptions import ValidationError
from django.core.mail import EmailMultiAlternatives
from django.template.loader import render_to_string
from django.urls import reverse
from django.utils import translation
from django.utils.encoding import force_bytes, force_str
from django.utils.http import base36_to_int, urlsafe_base64_decode, urlsafe_base64_encode
from django.views.decorators.cache import never_cache
from django.views.decorators.debug import sensitive_post_parameters
from django.views.decorators.http import require_http_methods

logger = logging.getLogger(__name__)

RECUPERAR_VIGENCIA_MIN    = 30        # minutos que sirve el enlace
RECUPERAR_MAX_SOLICITUDES = 3         # solicitudes permitidas por documento...
RECUPERAR_VENTANA_SEG     = 15 * 60   # ...cada 15 minutos


class _TokenRecuperacion(PasswordResetTokenGenerator):
    """
    Enlaces de recuperación de Systraker. Igual al de Django, pero con
    vigencia propia de RECUPERAR_VIGENCIA_MIN: la de Django sale de
    settings.PASSWORD_RESET_TIMEOUT (3 días por defecto) y settings.py no va
    en git, así que no se puede asegurar el mismo valor en cada servidor.
    """
    key_salt = 'systraker.index.recuperar_password'

    def check_token(self, user, token):
        if not super().check_token(user, token):
            return False
        try:
            emitido = base36_to_int(token.split('-')[0])
        except (ValueError, AttributeError, IndexError):
            return False
        return (self._num_seconds(self._now()) - emitido) <= RECUPERAR_VIGENCIA_MIN * 60


token_recuperacion = _TokenRecuperacion()


def _limite_superado(documento):
    """
    Máximo RECUPERAR_MAX_SOLICITUDES por documento cada RECUPERAR_VENTANA_SEG,
    para que nadie pueda llenarle el correo a otra persona. Va por documento y
    no por IP porque detrás de Cloudflare todas las peticiones llegan con la
    misma IP y se bloquearía a todos a la vez.
    """
    clave = f'recuperar_pwd:{documento}'
    usadas = cache.get(clave, 0)
    if usadas >= RECUPERAR_MAX_SOLICITUDES:
        return True
    if usadas == 0:
        cache.set(clave, 1, RECUPERAR_VENTANA_SEG)
    else:
        try:
            cache.incr(clave)
        except ValueError:          # venció entre el get y el incr
            cache.set(clave, 1, RECUPERAR_VENTANA_SEG)
    return False


def _correo_recuperacion(user):
    """
    Correo al que llega el enlace: primero el de mv_Usuarios (el que mantiene
    el área y el que muestra el perfil del dashboard) y, si no tiene, el del
    usuario de Systraker. Vacío si no hay ninguno válido.
    """
    candidatos = []
    try:
        usr = (UsuarioReq.objects.using(DB_REQ)
               .filter(Cedula=user.username, Estado=1).only('Email').first())
        if usr:
            candidatos.append(usr.Email)
    except Exception:
        logger.exception('Recuperar contraseña: no se pudo consultar mv_Usuarios (usuario id=%s).', user.pk)
    candidatos.append(user.email)
    for correo in candidatos:
        correo = (correo or '').strip()
        if correo and '@' in correo:
            return correo
    return ''


def _base_url(request):
    """
    Base de los enlaces del correo. Se toma de SITE_URL (igual que los demás
    correos del sistema) y no del encabezado Host de la petición: si no, quien
    pide el enlace podría falsear el Host y hacer que el correo de otra persona
    apunte a un sitio suyo.
    """
    base = (getattr(settings, 'SITE_URL', '') or '').strip().rstrip('/')
    return base or request.build_absolute_uri('/').rstrip('/')


def _enviar_en_segundo_plano(mensaje, user_id):
    """El envío no bloquea la respuesta: así tarda lo mismo exista o no el usuario."""
    def _enviar():
        try:
            mensaje.send()
            logger.info('Recuperar contraseña: enlace enviado al usuario id=%s.', user_id)
        except Exception:
            logger.exception('Recuperar contraseña: no se pudo enviar el correo al usuario id=%s.', user_id)
    threading.Thread(target=_enviar, daemon=True).start()


def _procesar_solicitud(request, documento):
    """Envía el enlace solo si el documento es de un usuario activo de Systraker con correo."""
    user = get_user_model().objects.filter(username=documento, is_active=True).first()
    if not user or not user.has_usable_password():
        logger.info('Recuperar contraseña: solicitud para un documento sin cuenta activa en Systraker.')
        return
    correo = _correo_recuperacion(user)
    if not correo:
        logger.warning('Recuperar contraseña: el usuario id=%s no tiene correo registrado.', user.pk)
        return

    uid    = urlsafe_base64_encode(force_bytes(user.pk))
    token  = token_recuperacion.make_token(user)
    enlace = _base_url(request) + reverse('restablecer_password', args=[uid, token])

    nombre = request.session.get('req_user_nombre') or ''
    try:
        usr = UsuarioReq.objects.using(DB_REQ).filter(Cedula=user.username).only('NombreCompleto').first()
        if usr and usr.NombreCompleto:
            nombre = usr.NombreCompleto.strip()
    except Exception:
        pass
    ctx = {
        'nombre':   nombre or user.get_full_name() or 'usuario',
        'enlace':   enlace,
        'vigencia': RECUPERAR_VIGENCIA_MIN,
    }
    mensaje = EmailMultiAlternatives(
        subject='Restablece tu contraseña de SYSTRAKER',
        body=render_to_string('index/correo_recuperar.txt', ctx),
        from_email=settings.DEFAULT_FROM_EMAIL,
        to=[correo],
    )
    mensaje.attach_alternative(render_to_string('index/correo_recuperar.html', ctx), 'text/html')
    _enviar_en_segundo_plano(mensaje, user.pk)


@never_cache
@require_http_methods(['GET', 'POST'])
def RecuperarPassword(request):
    """
    Pide el documento. La respuesta es SIEMPRE la misma (exista o no el
    usuario, tenga o no correo, haya superado o no el límite) para que esta
    página no sirva para averiguar qué documentos tienen cuenta.
    """
    if request.user.is_authenticated:
        return redirect('dashboard')

    contexto = {'enviado': False, 'error': '', 'documento': '', 'vigencia': RECUPERAR_VIGENCIA_MIN}
    if request.method == 'POST':
        documento = (request.POST.get('documento') or '').strip()
        contexto['documento'] = documento
        if not documento.isdigit() or len(documento) > 20:
            contexto['error'] = 'Ingresa un número de documento válido (solo números).'
        else:
            if _limite_superado(documento):
                logger.warning('Recuperar contraseña: límite de solicitudes alcanzado para un documento.')
            else:
                _procesar_solicitud(request, documento)
            contexto['enviado'] = True
    return render(request, 'index/recuperar.html', contexto)


def _usuario_desde_uid(uidb64):
    try:
        pk = force_str(urlsafe_base64_decode(uidb64))
        return get_user_model().objects.filter(pk=pk, is_active=True).first()
    except (TypeError, ValueError, OverflowError):
        return None


@never_cache
@sensitive_post_parameters('nueva', 'confirmar')
@require_http_methods(['GET', 'POST'])
def RestablecerPassword(request, uidb64, token):
    """Página del enlace del correo: crea la nueva contraseña."""
    user = _usuario_desde_uid(uidb64)
    if not user or not token_recuperacion.check_token(user, token):
        return render(request, 'index/restablecer.html', {'valido': False})

    contexto = {'valido': True, 'error': ''}
    if request.method == 'POST':
        nueva     = request.POST.get('nueva') or ''
        confirmar = request.POST.get('confirmar') or ''
        if not nueva or not confirmar:
            contexto['error'] = 'Debes llenar los dos campos.'
        elif nueva != confirmar:
            contexto['error'] = 'La confirmación no coincide con la contraseña nueva.'
        else:
            # Mismas reglas que "Cambiar contraseña" del perfil
            # (dashboard.views.api_cambiar_password), con mensajes en español.
            try:
                with translation.override('es'):
                    validate_password(nueva, user=user)
            except ValidationError as e:
                contexto['error'] = ' '.join(e.messages)
            else:
                user.set_password(nueva)
                user.save(update_fields=['password'])
                # Si estaba bloqueado por intentos fallidos (django-axes), se
                # desbloquea para que pueda entrar ya con la clave nueva.
                try:
                    from axes.utils import reset as axes_reset
                    axes_reset(username=user.username)
                except Exception:
                    logger.exception('Recuperar contraseña: no se pudo limpiar el bloqueo de axes (usuario id=%s).', user.pk)
                logger.info('Recuperar contraseña: contraseña restablecida para el usuario id=%s.', user.pk)
                messages.success(request, 'Tu contraseña fue actualizada. Ya puedes iniciar sesión.')
                return redirect('login')
    return render(request, 'index/restablecer.html', contexto)