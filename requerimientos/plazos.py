"""Plazos de atención de los requerimientos en DÍAS HÁBILES.

TiempoDias (mm_SubCategoria / mm_Categoria) se cuenta en días hábiles: no
cuentan sábados, domingos ni festivos de Colombia. Antes se sumaba con
timedelta(days=...), es decir en días calendario, y un requerimiento de 5
días radicado un martes vencía el domingo con solo 3 días hábiles reales,
lo que marcaba vencidos que no lo estaban y bajaba el % de cumplimiento.

Es la única fuente de esta regla: la usan crear_requerimiento,
api_corregir_requerimiento y _recalcular_fecha_estimada (views.py).

Los festivos salen de la librería `holidays` (Colombia, con los traslados
de la Ley Emiliani). Si la librería no está instalada, el cálculo sigue
funcionando sin festivos (solo salta fines de semana) y lo avisa en el log:
un requerimiento no debe dejar de crearse por esto.
"""
import datetime
import logging

logger = logging.getLogger('requerimientos')

try:
    import holidays as _holidays
except ImportError:  # pragma: no cover - depende del entorno
    _holidays = None

_festivos_por_anio = {}
_aviso_sin_libreria = False


def _festivos(anio):
    """Festivos de Colombia de ese año (en caché por proceso)."""
    global _aviso_sin_libreria
    if _holidays is None:
        if not _aviso_sin_libreria:
            logger.error(
                "La librería 'holidays' no está instalada: los plazos se calculan "
                "sin festivos (solo se saltan sábados y domingos)."
            )
            _aviso_sin_libreria = True
        return frozenset()
    if anio not in _festivos_por_anio:
        _festivos_por_anio[anio] = frozenset(_holidays.Colombia(years=anio).keys())
    return _festivos_por_anio[anio]


def es_dia_habil(fecha):
    """True si la fecha es de lunes a viernes y no es festivo en Colombia."""
    return fecha.weekday() < 5 and fecha not in _festivos(fecha.year)


def sumar_dias_habiles(fecha, dias):
    """Fecha que resulta de sumar `dias` días hábiles a `fecha`.

    El conteo empieza el día hábil SIGUIENTE a `fecha`, igual que antes
    empezaba el día calendario siguiente. Si `fecha` cae en fin de semana o
    festivo, el primer día que cuenta es el siguiente hábil: un requerimiento
    de 5 días radicado el sábado vence el viernes siguiente.

    Acepta date o datetime y devuelve date.
    """
    if isinstance(fecha, datetime.datetime):
        fecha = fecha.date()
    dias = int(dias)
    actual = fecha
    contados = 0
    while contados < dias:
        actual += datetime.timedelta(days=1)
        if es_dia_habil(actual):
            contados += 1
    return actual
