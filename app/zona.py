"""Zona horaria del servidor.

Hucha decide «hoy», el mes en curso, el nombre de la copia diaria y el día de un movimiento
del banco con la hora LOCAL del proceso (`date.today()`, `datetime.now()`, `.astimezone()`).
En el ordenador del dueño esa hora es la suya. Dentro de un contenedor, si nadie dice otra
cosa, es UTC: entre medianoche y la una o las dos de la madrugada «hoy» sería todavía ayer.

    HUCHA_TZ=Europe/Paris    (o la variable estándar TZ)

`apply()` (lo llama app/main.py al arrancar) pone esa zona al proceso. Hace falta que el
sistema tenga los datos de zonas (paquete `tzdata` en Debian/Alpine): sin ellos el sistema
se queda en UTC sin avisar, y por eso `problem()` lo comprueba y Ajustes lo enseña.

    zona.apply()       pone la zona de HUCHA_TZ (no hace nada en Windows ni sin la variable)
    zona.name()        la zona pedida ('' si ninguna)
    zona.problem()     texto del problema para el dueño, o '' si todo cuadra
    zona.announce()    una línea en la consola del servidor al arrancar
"""
from __future__ import annotations

import os
import time
from datetime import datetime

ENV = "HUCHA_TZ"


def name() -> str:
    """La zona que se ha pedido: HUCHA_TZ y, si no, TZ ('' si ninguna)."""
    return (os.environ.get(ENV) or os.environ.get("TZ") or "").strip()


def apply() -> None:
    """Pone al proceso la zona de HUCHA_TZ. En Windows no existe `time.tzset`: manda la del sistema."""
    wanted = (os.environ.get(ENV) or "").strip()
    if wanted and hasattr(time, "tzset"):
        os.environ["TZ"] = wanted
        time.tzset()


def _offset_local(moment: datetime):
    return moment.astimezone().utcoffset()


def problem(now: datetime | None = None) -> str:
    """'' si la hora local del proceso es la de la zona pedida. Si no, qué pasa y cómo arreglarlo."""
    now = (now or datetime.now()).replace(microsecond=0)
    wanted = name()
    local = _offset_local(now)
    if not wanted:
        if not _windows() and local is not None and not local and time.tzname[0] in ("UTC", "GMT", "Etc/UTC"):
            return ("El servidor de Hucha está en hora UTC porque no se le ha dicho la zona horaria: "
                    "«hoy» y los meses cambian a medianoche UTC, no a la tuya. Pon la variable "
                    "HUCHA_TZ (por ejemplo Europe/Paris) en el contenedor.")
        return ""
    try:
        from zoneinfo import ZoneInfo
        expected = now.replace(tzinfo=ZoneInfo(wanted)).utcoffset()
    except Exception:           # zona mal escrita, o el sistema no tiene los datos de zonas
        return (f"El servidor no encuentra la zona horaria «{wanted[:60]}»: falta el paquete tzdata en el "
                "sistema o el nombre está mal escrito. Hucha está usando otra hora (seguramente UTC).")
    if expected != local:
        return (f"Se ha pedido la zona horaria «{wanted[:60]}», pero el servidor está usando otra hora. "
                "Revisa las variables HUCHA_TZ / TZ y que el sistema tenga el paquete tzdata.")
    return ""


def announce() -> None:
    """Deja dicho en la consola con qué hora trabaja Hucha (y el problema, si lo hay)."""
    try:
        text = problem()
        print(f"Hucha: zona horaria {name() or 'la del sistema'} ({'/'.join(time.tzname)}); "
              f"ahora son las {datetime.now().strftime('%H:%M')}." + (f" AVISO: {text}" if text else ""), flush=True)
    except (UnicodeError, OSError):
        pass


def _windows() -> bool:
    return os.name == "nt"
