"""Conexión con Swile (tickets de comida), solo lectura. NO es una conexión oficial.

Rutas (todas detrás de la contraseña de Hucha, como el resto):
  GET  /swile               estado, avisos honestos, las dos formas de conectar y las acciones
  POST /swile/token         forma 1: el dueño pega el token de renovación de su sesión en la web de Swile
  POST /swile/entrar        forma 2 (sin confirmar): correo y contraseña de Swile
  POST /swile/codigo        segundo paso de la forma 2: el código de un solo uso (o pedirlo por otro canal)
  POST /swile/sincronizar   «Sincronizar ahora»
  GET  /swile/informe       resultado de la última sincronización
  POST /swile/desconectar   borra el fichero de la sesión; los movimientos se quedan

Secretos: el token pegado, la contraseña y el código llegan SIEMPRE en el cuerpo de un POST
(nunca en la dirección, así que no salen en el registro de accesos), no se escriben en ningún
registro, no se devuelven en ninguna página (los campos vuelven vacíos tras un error) y no
viajan en ninguna redirección. La contraseña no se guarda: entre el primer paso y el del código
vive SOLO en la memoria de este proceso, como mucho 10 minutos, y se borra al usarse.
"""
import secrets
import threading
import time

from fastapi import APIRouter, Form, Request

from .. import bank_sync, repo, swile, swile_sync
from ..swile import NeedCode, SwileError
from ..web import redirect_ok, render

router = APIRouter()

TICKET_SECONDS = 600
MAX_TICKETS = 4
MAX_CODE_TRIES = 5
CHANNEL_LABELS = {"email": "correo", "sms": "SMS", "whatsapp": "WhatsApp", "rcs": "mensaje RCS"}

# Inicios de sesión a medias (a la espera del código). Solo en memoria; nunca en disco.
_tickets: dict[str, dict] = {}
_tickets_lock = threading.Lock()


def _forget(key: str) -> None:
    """Quita un inicio a medias y suelta su contraseña y su temporizador. Con el candado cogido."""
    data = _tickets.pop(key, None)
    if data:
        data["password"] = ""
        timer = data.pop("timer", None)
        if timer is not None:
            timer.cancel()


def _purge() -> None:
    now = time.monotonic()
    for key in [k for k, t in _tickets.items() if t["until"] < now]:
        _forget(key)


def _expire(key: str) -> None:
    """Lo llama el temporizador de cada inicio a medias: la contraseña se olvida a los diez
    minutos aunque nadie vuelva a abrir la página (antes solo se limpiaba con otra petición)."""
    with _tickets_lock:
        data = _tickets.get(key)
        if data and data["until"] <= time.monotonic():
            _forget(key)


def _new_ticket(email: str, password: str, attempt_id: str, channels: list[str]) -> str:
    with _tickets_lock:
        _purge()
        while len(_tickets) >= MAX_TICKETS:
            _forget(next(iter(_tickets)))
        ticket = secrets.token_urlsafe(24)
        timer = threading.Timer(TICKET_SECONDS + 0.5, _expire, args=(ticket,))
        timer.daemon = True
        _tickets[ticket] = {"email": email, "password": password, "attempt": attempt_id, "channels": channels,
                            "channel": "", "tries": 0, "until": time.monotonic() + TICKET_SECONDS, "timer": timer}
        timer.start()
        return ticket


def _get_ticket(ticket: str) -> dict | None:
    with _tickets_lock:
        _purge()
        return _tickets.get(str(ticket or "")[:80])


def _drop_ticket(ticket: str) -> None:
    with _tickets_lock:
        _forget(str(ticket or "")[:80])


def clear_tickets() -> None:
    """Olvida los inicios de sesión a medias (lo usan los tests y la desconexión)."""
    with _tickets_lock:
        for key in list(_tickets):
            _forget(key)


# ───────────────────────── páginas ─────────────────────────

def _page(request: Request, error: str = "", error_ref: str = "", email: str = "", focus: str = "",
          status_code: int = 200):
    return render(request, "swile.html", {
        "sw": swile_sync.status_view(), "demo": repo.has_demo(), "offline": swile.offline(),
        "error": error, "error_ref": error_ref, "email": email[:200], "focus": focus,
        "has_report": swile_sync.last_report() is not None,
        "account": repo.account("swile") or {},
    }, status_code=status_code)


def _code_page(request: Request, ticket: str, data: dict, error: str = "", error_ref: str = "",
               notice: str = "", status_code: int = 200):
    return render(request, "swile_codigo.html", {
        "ticket": ticket, "error": error, "error_ref": error_ref, "notice": notice,
        "channels": [(c, CHANNEL_LABELS[c]) for c in data["channels"] if c in CHANNEL_LABELS],
        "channel": data.get("channel") or "", "channel_label": CHANNEL_LABELS.get(data.get("channel") or "", ""),
    }, status_code=status_code)


def _informe_redirect(report: dict):
    if report["ok"]:
        nuevos = report["new"]
        text = "Swile sincronizado: sin movimientos nuevos" if not nuevos else (
            "Swile sincronizado: 1 movimiento nuevo" if nuevos == 1 else f"Swile sincronizado: {nuevos} movimientos nuevos")
        return redirect_ok("/swile/informe", text)
    return redirect_ok("/swile/informe", "No se ha podido sincronizar Swile", "error")


def _finish(request: Request, connect, email: str = "", focus: str = ""):
    """Guarda la sesión recién obtenida (`connect()` lo hace) y lanza la primera importación."""
    try:
        connect()
    except ValueError as exc:
        return _page(request, str(exc), email=email, focus=focus, status_code=422)
    except SwileError as exc:
        return _page(request, exc.message, exc.ref, email=email, focus=focus, status_code=422)
    except OSError:
        return _page(request, "No se ha podido guardar la sesión de Swile en este ordenador.", "SW-DISCO-0",
                     email=email, focus=focus, status_code=422)
    return _informe_redirect(swile_sync.sync(first=True))


@router.get("/swile")
def swile_inicio(request: Request):
    return _page(request)


# ───────────────────────── forma 1: pegar el token de la sesión ─────────────────────────

def _clean_token(text: str) -> str:
    value = (text or "").strip().strip('"').strip("'").strip()
    for prefix in ("lunchr:rt=", "lunchr%3Art="):
        if value.lower().startswith(prefix):
            value = value[len(prefix):]
    return value.split(";", 1)[0].strip().strip('"')


@router.post("/swile/token")
def swile_token(request: Request, token: str = Form("")):
    if repo.has_demo():
        return _page(request, swile_sync.DEMO_TEXT, focus="token", status_code=422)
    value = _clean_token(token)
    if not value:
        return _page(request, "Pega el valor de la cookie lunchr:rt.", focus="token", status_code=422)
    if value.count(".") == 2 and len(value) > 200:
        return _page(request, "Eso parece la otra cookie (lunchr:jwt), que caduca a la media hora. "
                     "La que hace falta es lunchr:rt, mucho más corta.", focus="token", status_code=422)
    if len(value) > 400 or not swile.REFRESH_RE.match(value):
        return _page(request, "Eso no parece el valor de lunchr:rt: son unas 43 letras y cifras seguidas, sin espacios.",
                     focus="token", status_code=422)
    return _finish(request, lambda: swile_sync.connect_with_refresh_token(value), focus="token")


# ───────────────────────── forma 2: correo y contraseña (sin confirmar) ─────────────────────────

@router.post("/swile/entrar")
def swile_entrar(request: Request, email: str = Form(""), password: str = Form("")):
    email = email.strip()[:200]
    if repo.has_demo():
        return _page(request, swile_sync.DEMO_TEXT, email=email, focus="clave", status_code=422)
    if not swile.EMAIL_RE.match(email) or not password or len(password) > 500:
        return _page(request, "Escribe tu correo de Swile y tu contraseña.", email=email, focus="clave",
                     status_code=422)
    attempt = swile.new_attempt_id()
    try:
        tokens = swile.password_grant(email, password, attempt)
    except NeedCode as need:
        ticket = _new_ticket(email, password, attempt, need.channels)
        return _code_page(request, ticket, _get_ticket(ticket) or {"channels": need.channels})
    except SwileError as exc:
        return _page(request, exc.message, exc.ref, email=email, focus="clave", status_code=422)
    return _finish(request, lambda: swile_sync.connect(tokens, "clave"), email=email, focus="clave")


@router.post("/swile/codigo")
def swile_codigo(request: Request, ticket: str = Form(""), code: str = Form(""), channel: str = Form("")):
    data = _get_ticket(ticket)
    if data is None:
        return _page(request, "Ha pasado demasiado tiempo desde que escribiste la contraseña (o Hucha se ha "
                     "reiniciado). Empieza otra vez.", focus="clave", status_code=422)
    if repo.has_demo():
        _drop_ticket(ticket)
        return _page(request, swile_sync.DEMO_TEXT, focus="clave", status_code=422)
    code = "".join(ch for ch in code if not ch.isspace())
    channel = channel.strip().lower()
    if channel and not code:
        # Pedir el código por otro canal. Lo normal es que Swile conteste otra vez «falta el código».
        if channel not in data["channels"]:
            return _code_page(request, ticket, data, "Swile no ofrece ese canal.", status_code=422)
        try:
            tokens = swile.password_grant(data["email"], data["password"], data["attempt"], channel=channel)
        except NeedCode:
            data["channel"] = channel
            return _code_page(request, ticket, data, notice=f"Código pedido por {CHANNEL_LABELS[channel]}. "
                              "Puede tardar un minuto.")
        except SwileError as exc:
            _drop_ticket(ticket)
            return _page(request, exc.message, exc.ref, email=data["email"], focus="clave", status_code=422)
        _drop_ticket(ticket)
        return _finish(request, lambda: swile_sync.connect(tokens, "clave"), email=data["email"], focus="clave")
    if not swile.CODE_RE.match(code):
        return _code_page(request, ticket, data, "Escribe el código que te ha mandado Swile (solo cifras).",
                          status_code=422)
    data["tries"] += 1
    try:
        tokens = swile.password_grant(data["email"], data["password"], data["attempt"], code=code,
                                      channel=data.get("channel") or "")
    except NeedCode:
        return _code_page(request, ticket, data, "Swile sigue pidiendo el código. Comprueba que es el último que "
                          "te ha llegado.", "SW-NEED_CODE-400", status_code=422)
    except SwileError as exc:
        if exc.code == "BAD_CODE" and data["tries"] < MAX_CODE_TRIES:
            return _code_page(request, ticket, data, exc.message, exc.ref, status_code=422)
        _drop_ticket(ticket)
        return _page(request, exc.message, exc.ref, email=data["email"], focus="clave", status_code=422)
    _drop_ticket(ticket)            # aquí se olvida la contraseña
    return _finish(request, lambda: swile_sync.connect(tokens, "clave"), email=data["email"], focus="clave")


# ───────────────────────── sincronizar, informe, desconectar ─────────────────────────

@router.post("/swile/sincronizar")
def swile_sincronizar():
    if not swile_sync.connected():
        return redirect_ok("/swile", "Swile no está conectado", "aviso")
    return _informe_redirect(swile_sync.sync())


@router.get("/swile/informe")
def swile_informe(request: Request):
    report = swile_sync.last_report()
    if report is None:
        return redirect_ok("/swile", "Todavía no hay ninguna sincronización de Swile", "aviso")
    skipped = report.get("skipped") if isinstance(report.get("skipped"), dict) else {}
    return render(request, "swile_informe.html", {
        "report": report, "when": bank_sync.parse_dt(report.get("when")), "sw": swile_sync.status_view(),
        "skipped": {k: int(skipped.get(k) or 0) for k in swile_sync.SKIP_REASONS},
        "skipped_total": sum(int(skipped.get(k) or 0) for k in swile_sync.SKIP_REASONS),
    })


@router.post("/swile/desconectar")
def swile_desconectar():
    clear_tickets()
    if not swile_sync.disconnect():
        return redirect_ok("/swile", "Swile no estaba conectado", "aviso")
    return redirect_ok("/swile", "Swile desconectado: la sesión guardada se ha borrado de este ordenador. "
                       "Sus movimientos se quedan y vuelve a llevarse a mano.")
