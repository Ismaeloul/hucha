"""Capa web compartida: plantillas, filtros, lectura de importes y respuestas.

Todas las rutas usan lo que hay aquí:

    from ..web import render, redirect_ok, parse_cents

    @router.get("/ahorro")
    def ahorro(request: Request):
        return render(request, "ahorro.html", {"total": repo.savings_total()})

    @router.post("/ahorro/retirada")
    def crear(...):
        ...
        return redirect_ok("/ahorro", "Retirada guardada")
"""
from __future__ import annotations

import hashlib
import hmac
import itertools
import re
from datetime import date, datetime
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from pathlib import Path
from typing import Any
from urllib.parse import parse_qsl, urlencode, urlsplit, urlunsplit

from fastapi import Request
from fastapi.responses import RedirectResponse
from fastapi.templating import Jinja2Templates

from . import auth, repo, theme

BASE = Path(__file__).resolve().parent
STATIC_DIR = BASE / "static"

MESES = repo.MESES
MESES_LARGOS = repo.MESES_LARGOS
DIAS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]
DIAS_CORTOS = ["lun", "mar", "mié", "jue", "vie", "sáb", "dom"]

# Pestañas de la barra inferior: (id, href, icono, etiqueta). Movimientos no es una pestaña:
# se abre desde Inicio (cada cuenta, o «Ver todos») y vuelve a Inicio con su flecha.
NAV_TABS = [
    ("inicio", "/", "home", "Inicio"),
    ("ahorro", "/ahorro", "savings", "Ahorro"),
    ("asistente", "/asistente", "chat", "Chat"),                     # la del centro: la principal (app.css)
    ("suscripciones", "/suscripciones", "autorenew", "Mensuales"),   # pantalla «Pagos mensuales»
    ("resumen", "/resumen", "auto_awesome", "Resumen"),
]


# ───────────────────────── formato ─────────────────────────

def _to_date(value: Any) -> date | None:
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    try:
        return date.fromisoformat(str(value)[:10])
    except ValueError:
        return None


def fmt(cents: int | None) -> str:
    """123456 -> '1.234,56'"""
    cents = int(cents or 0)
    sign = "-" if cents < 0 else ""
    whole, dec = divmod(abs(cents), 100)
    return f"{sign}{whole:,}".replace(",", ".") + f",{dec:02d}"


def eur(cents: int | None) -> str:
    """123456 -> '1.234,56 €'"""
    return fmt(cents) + " €"


def eur_signed(cents: int | None) -> str:
    """Con signo siempre: 1200 -> '+12,00 €', -1850 -> '-18,50 €', 0 -> '0,00 €'."""
    cents = int(cents or 0)
    return ("+" if cents > 0 else "") + eur(cents)


def eur_short(cents: int | None) -> str:
    """Sin decimales cuando el importe es redondo: 180000 -> '1.800 €', 1399 -> '13,99 €'."""
    cents = int(cents or 0)
    if cents % 100 == 0:
        return f"{cents // 100:,}".replace(",", ".") + " €"
    return eur(cents)


def fecha_corta(value: Any) -> str:
    """date o 'AAAA-MM-DD' -> '20 dic'"""
    d = _to_date(value)
    return f"{d.day} {MESES[d.month - 1]}" if d else ""


def fecha_larga(value: Any) -> str:
    """-> 'domingo, 20 de diciembre'"""
    d = _to_date(value)
    return f"{DIAS[d.weekday()]}, {d.day} de {MESES_LARGOS[d.month - 1]}" if d else ""


def dia_relativo(value: Any, today: date | None = None) -> str:
    """-> 'Hoy', 'Ayer', 'Mañana' o 'lun 14 dic' (con el año si no es el actual)."""
    d = _to_date(value)
    if not d:
        return ""
    today = today or date.today()
    delta = (d - today).days
    if delta == 0:
        return "Hoy"
    if delta == -1:
        return "Ayer"
    if delta == 1:
        return "Mañana"
    text = f"{DIAS_CORTOS[d.weekday()]} {d.day} {MESES[d.month - 1]}"
    return text if d.year == today.year else f"{text} {d.year}"


def mes_nombre(value: Any) -> str:
    """date, 'AAAA-MM-DD' o número de mes -> 'diciembre'"""
    if isinstance(value, int):
        return MESES_LARGOS[(value - 1) % 12]
    d = _to_date(value)
    return MESES_LARGOS[d.month - 1] if d else ""


MAX_CENTS = 10 ** 11        # 1.000 millones de euros: por encima no es un importe creíble


def parse_cents(text: str | None) -> int:
    """Acepta '449,90', '449.90', '12.900,00', '1.500' (miles) y devuelve céntimos.
    También el formato inglés cuando no hay duda ('1,234.56', '1,234,567').

    Lanza ValueError (y nada más) si está vacío, no es un número o es
    disparatado (más de 1.000 millones de euros).
    """
    t = re.sub(r"[^\d.,-]", "", str(text or ""))
    if not t:
        raise ValueError("importe vacío")
    if len(t) > 24:
        raise ValueError("importe demasiado largo")
    comma, dot = t.rfind(","), t.rfind(".")
    if comma != -1 and dot != -1:
        # Con los dos signos, el último es el decimal: '12.900,00' o '1,234.56'
        t = t.replace(".", "").replace(",", ".") if comma > dot else t.replace(",", "")
    elif comma != -1:
        t = t.replace(",", "") if t.count(",") > 1 else t.replace(",", ".")
    elif re.fullmatch(r"-?\d{1,3}(\.\d{3})+", t):
        t = t.replace(".", "")
    try:
        value = Decimal(t)
    except InvalidOperation:
        raise ValueError("importe no válido") from None
    if not value.is_finite() or abs(value) * 100 > MAX_CENTS:
        raise ValueError("importe fuera de rango")
    return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def parse_cents_or(text: str | None, default: int | None = 0) -> int | None:
    """Como parse_cents, pero devuelve `default` si el texto está vacío o no es válido."""
    try:
        return parse_cents(text)
    except (TypeError, ValueError, ArithmeticError):
        return default


def parse_int(text: Any, default: int = 0) -> int:
    """Entero de un campo de formulario; `default` si está vacío o no es un número."""
    try:
        value = int(str(text).strip())
    except (TypeError, ValueError):
        return default
    return value if abs(value) < 2 ** 63 else default      # lo que no cabe en SQLite no es válido


# ───────────────────────── plantillas ─────────────────────────

def static_version() -> int:
    """Marca de versión para /static (cambia al editar un fichero): evita cachés viejas."""
    try:
        return int(max(p.stat().st_mtime for p in STATIC_DIR.iterdir() if p.is_file()))
    except (OSError, ValueError):
        return 0


# ── Tema (claro / oscuro / el del dispositivo) ──
# Los colores están en app/static/theme.css; app/theme.py los lee. Estilos y fuentes son
# siempre locales (app/static/tailwind.css y app/static/fonts/): no hay nada que elegir.

def theme_context() -> dict[str, str]:
    """Lo que base.html necesita para pintar el tema sin parpadeo: el ajuste (`pref`),
    el tema con el que sale la página (`tema`: 'auto' sale en claro y el script de
    _head.html lo corrige antes del primer pintado) y el color de la barra del
    navegador en cada tema."""
    pref = theme.current()
    return {
        "pref": pref,
        "tema": theme.resolved(pref),
        "color_claro": theme.meta_color("claro"),
        "color_oscuro": theme.meta_color("oscuro"),
    }


_uid_counter = itertools.count(1)


def uid(prefix: str = "u") -> str:
    """Id único para el HTML (label/for, aria-describedby). No se repite entre
    peticiones, así una hoja y la página de debajo nunca comparten ids."""
    return f"{prefix}{next(_uid_counter)}"


TOAST_KINDS = ("ok", "aviso", "error")


def toast_signature(text: str, kind: str = "ok") -> str:
    """Firma de un aviso: solo Hucha puede fabricarla (clave propia de esta instalación)."""
    key = hashlib.sha256(b"hucha-toast:" + auth._device_secret()).digest()
    return hmac.new(key, f"{kind}\n{text}".encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:32]


def toast_from(request: Request) -> tuple[str, str]:
    """(aviso, tipo) que trae la URL, SOLO si lo firmó Hucha (`with_toast`). Un enlace hecho
    por otro con `?toast=lo que sea` no enseña nada: ('', 'ok')."""
    text = request.query_params.get("toast", "")
    kind = request.query_params.get("toast_kind", "ok")
    signature = request.query_params.get("toast_sig", "")
    if not text or len(text) > 600 or kind not in TOAST_KINDS or not signature:
        return "", "ok"
    if not hmac.compare_digest(signature, toast_signature(text, kind)):
        return "", "ok"
    return text, kind


def _context(request: Request) -> dict[str, Any]:
    """Variables disponibles en todas las plantillas (lo que pase la ruta tiene prioridad)."""
    toast, toast_kind = toast_from(request)
    return {
        "toast": toast,
        "toast_kind": toast_kind,
        "path": request.url.path,
        "today": date.today(),
        "sin_cifrar": auth.plain_http(request),     # http por una red (no este ordenador): se avisa donde se escriben claves
    }


templates = Jinja2Templates(directory=BASE / "templates")
templates.env.filters.update(
    fmt=fmt, eur=eur, eur_signed=eur_signed, eur_short=eur_short, fecha_corta=fecha_corta,
    fecha_larga=fecha_larga, dia_relativo=dia_relativo, mes_nombre=mes_nombre,
    cat_color=theme.category_color,     # clave de categoría -> color CSS (vale en los dos temas)
)
# Los «globals» también se ven dentro de las macros importadas con {% from ... import ... %}.
templates.env.globals.update(
    hucha_demo=repo.has_demo,       # ¿quedan datos de ejemplo?
    static_v=static_version,
    nav_tabs=NAV_TABS,
    uid=uid,
    hucha_theme=theme_context,      # tema elegido (también en /entrar: no es un secreto)
)


def render(request: Request, template: str, context: dict[str, Any] | None = None,
           status_code: int = 200):
    """Devuelve la página completa. Para un formulario con errores, vuelve a
    pintarlo con `status_code=422`: app.js lo recoloca dentro de la hoja."""
    return templates.TemplateResponse(
        request, template, {**_context(request), **(context or {})}, status_code=status_code)


def with_toast(url: str, toast: str | None, kind: str = "ok") -> str:
    """Añade ?toast=... a una URL respetando lo que ya lleve, con su firma (`toast_sig`):
    la página solo enseña los avisos firmados por esta Hucha (ver `toast_from`)."""
    if not toast:
        return url
    kind = kind if kind in TOAST_KINDS else "ok"
    parts = urlsplit(url)
    query = [(k, v) for k, v in parse_qsl(parts.query, keep_blank_values=True)
             if k not in ("toast", "toast_kind", "toast_sig")]
    query.append(("toast", toast))
    if kind != "ok":
        query.append(("toast_kind", kind))
    query.append(("toast_sig", toast_signature(toast, kind)))
    return urlunsplit(parts._replace(query=urlencode(query)))


def redirect_ok(url: str, toast: str | None = None, kind: str = "ok") -> RedirectResponse:
    """Respuesta de un POST que ha ido bien: 303 a `url` con un aviso opcional.

    `kind`: 'ok' (por defecto), 'aviso' o 'error' cambia el color del aviso.
    app.js lo enseña como toast y quita el parámetro de la URL; sin JavaScript
    lo pinta base.html.
    """
    return RedirectResponse(with_toast(url, toast, kind), status_code=303)
