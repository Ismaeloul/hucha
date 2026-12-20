"""Cliente de Swile (tickets de comida). SOLO LECTURA: saldo y operaciones.

NO es una conexión oficial. Swile no publica ninguna API para particulares: esto
habla con la misma interfaz privada que usa la web de Swile (team.swile.co) y
puede dejar de funcionar el día que Swile la cambie. Por eso TODO lo que se
supone de Swile está en este fichero, en el bloque «LO QUE SE SABE DE SWILE» de
abajo, con la fuente y la fecha de cada dato. Si algo deja de coincidir, el
resultado es un `SwileError` con un código y un texto en español; nunca una
excepción suelta ni un importe inventado.

Aquí no hay ninguna llamada que mueva dinero ni que cambie nada en Swile: solo
`POST /oauth/token` (cambiar credenciales o un token de renovación por tokens)
y dos `GET` de lectura.

Secretos: este módulo no guarda nada (los tokens los guarda app/swile_sync.py
en un fichero junto a la base de datos) y no escribe en ningún registro ni la
contraseña, ni un código, ni un token, ni el texto que conteste Swile.

Red: solo se piden las tres direcciones de `HOSTS`; no se siguen redirecciones;
cada respuesta tiene un tope de tamaño; con HUCHA_OFFLINE=1 no se sale a la red
(`SwileError('OFFLINE')`). Los tests inyectan un transporte falso con
`set_transport(httpx.MockTransport(...))`.
"""
from __future__ import annotations

import json as _json
import os
import re
import uuid
from datetime import date, datetime, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any

import httpx

# ═════════════════════════ LO QUE SE SABE DE SWILE ═════════════════════════
# Dos fuentes. [N] = docs/swile-notas.md: lo OBSERVADO en la web real con el dueño
# conectado (21 dic 2026); manda. [I] = informe de proyectos públicos (20 dic 2026:
# ha-swile dic 2026, swile-android dic 2026, cantine ago 2026, for-sure abr 2026,
# swile-to-qif mar 2026, woob 2023); nadie lo ha probado desde Hucha.
# NADA de esto se ha ejecutado contra Swile desde este programa.

# [N][I] Renovación de tokens. Confirmado en el código de la web [N] y en cinco proyectos [I].
TOKEN_URL = "https://directory.swile.co/oauth/token"
# [N][I] Identificador público de la web de Swile (va en su JavaScript; no es un secreto).
CLIENT_ID = "533bf5c8dbd05ef18fd01e2bbbab3d7f69e3511dd08402862b5de63b9a238923"
# [N] Saldo. Respuesta {"wallets": [...]}; importes en CÉNTIMOS con currency.decimalPosition = 2.
#     OJO: [I] decía euros con decimales (94.13). `wallet_cents` acepta las dos formas solo
#     cuando son inequívocas y rechaza el resto (código UNITS).
WALLETS_URL = "https://employee-bff-api.swile.co/api/wallets/get-wallets"
# [N] Operaciones. ?per=<1..100>&before=<fecha ISO>; respuesta {"items", "hasMore", "nextCursor"}.
#     [I] describe otra ruta (neobank-api /api/v3/user/operations) con los mismos campos en
#     snake_case; aquí no se usa, pero el lector acepta los dos estilos de nombre.
OPERATIONS_URL = "https://employee-bff-api.swile.co/api/operations/list-user-operations"
OPERATIONS_PER_PAGE = 100          # [N] máximo observado
# Únicos servidores a los que este módulo puede hablar.
HOSTS = frozenset({"directory.swile.co", "employee-bff-api.swile.co"})
# [N] Cabeceras de las peticiones de datos. Sin X-API-Version la ruta contesta 404.
DATA_HEADERS = {"X-API-Version": "0", "x-lunchr-platform": "web", "Content-Type": "application/json",
                "Accept": "application/json"}
# [I, ha-swile dic 2026] Cabeceras del inicio de sesión con contraseña (más un id por intento).
SIGNIN_HEADERS = {"x-swile-platform": "web", "Content-Type": "application/json", "Accept": "application/json"}
# [I, ha-swile dic 2026] Inicio de sesión con contraseña (SIN CONFIRMAR por [N]):
#   1) {client_id, grant_type: "password", username, password} -> 400, error
#      "missing_authentication_code", channels ["sms","whatsapp","rcs","email"];
#   2) lo mismo + secondary_factor: "<canal>" -> 400 otra vez, y Swile manda el código;
#   3) lo mismo + authentication_code: "<6 cifras>" -> 200 con los tokens.
#   for-sure y swile-android se saltan el paso 2 (el código llega por correo).
#   woob (2023) trataba un 401 como «hace falta captcha»: si pasa, NO se intenta saltar.
NEED_CODE_ERROR = "missing_authentication_code"
CHANNELS = ("email", "sms", "whatsapp", "rcs")
# [N][I] Respuesta de tokens: access_token (JWT, ~30 min), refresh_token (43 caracteres, se
#   renueva en CADA llamada: hay que guardar siempre el último), expires_in (1800).
DEFAULT_EXPIRES = 1800
# [I] Un token de renovación rechazado contesta invalid_grant: hay que volver a entrar.
# [N] Cartera que interesa: type == "meal_voucher", no archivada. Hay otras (gift, currency).
MEAL_TYPE = "meal_voucher"
# [N][I] Estados vistos en transactions[].status. PENDING_STATUSES no se ha visto nunca:
#   es una suposición razonable. Un estado que no esté en ninguna lista NO se importa.
BOOKED_STATUSES = frozenset({"CAPTURED", "VALIDATED", "REFUNDED"})
DECLINED_STATUSES = frozenset({"DECLINED", "CANCELLED", "CANCELED", "REJECTED", "REFUSED", "FAILED",
                               "EXPIRED", "REVERSED", "VOIDED"})
PENDING_STATUSES = frozenset({"AUTHORIZED", "AUTHORISED", "PENDING", "PROCESSING", "CREATED"})
# Topes de sentido común (céntimos). Una cartera de tickets no pasa de unos cientos de euros.
MAX_WALLET_CENTS = 500_000
MAX_PART_CENTS = 100_000
# ═══════════════════════════════════════════════════════════════════════════

TIMEOUT = httpx.Timeout(25.0, connect=8.0)
MAX_BODY = 4 * 1024 * 1024         # tope de una respuesta
MAX_NAME = 80
EMAIL_RE = re.compile(r"^[^@\s]{1,100}@[^@\s]{1,150}\.[^@\s]{2,30}$")
CODE_RE = re.compile(r"^[0-9]{4,10}$")
REFRESH_RE = re.compile(r"^[A-Za-z0-9_\-.~+/=]{20,400}$")
ACCESS_RE = re.compile(r"^[A-Za-z0-9_\-.~+/=]{20,8000}$")

MESSAGES = {
    "OFFLINE": "Hucha está en modo sin conexión y no puede hablar con Swile.",
    "TIMEOUT": "Swile ha tardado demasiado en contestar. Prueba más tarde.",
    "NETWORK": "No se ha podido conectar con Swile. Comprueba la conexión a internet.",
    "RATE_LIMIT": "Swile dice que son demasiadas consultas. Hucha no insistirá hasta dentro de unas horas.",
    "SERVER": "Swile tiene un problema en este momento. Prueba más tarde.",
    "REDIRECT": "Swile ha contestado mandando a otra dirección. Hucha no la sigue: puede que su web haya cambiado.",
    "TOO_BIG": "Swile ha contestado algo demasiado grande y Hucha no lo ha leído.",
    "NOT_JSON": "Swile ha contestado con una página en vez de con datos. Puede que su web haya cambiado.",
    "CHALLENGE": "Swile ha parado la consulta con una comprobación contra programas automáticos. "
                 "Hucha no intenta saltársela.",
    "SHAPE": "Swile ha contestado datos con una forma que Hucha no reconoce. Puede que su web haya cambiado.",
    "UNITS": "Los importes que ha dado Swile no tienen la forma esperada y Hucha no puede saber si son euros o "
             "céntimos. No se ha importado nada para no apuntar cantidades equivocadas.",
    "NOT_FOUND": "Swile ya no tiene esa dirección. Puede que su web haya cambiado.",
    "UNAUTHORIZED": "Swile no acepta la sesión guardada.",
    "FORBIDDEN": "Swile no deja hacer esa consulta con esta sesión.",
    "INVALID_GRANT": "La sesión de Swile ha caducado o ese token ya no vale. Hay que volver a conectar.",
    "BAD_CREDENTIALS": "Swile no ha aceptado ese correo y esa contraseña.",
    "BAD_CODE": "Swile no ha aceptado ese código. Puede estar mal escrito o caducado.",
    "CAPTCHA": "Swile ha rechazado el inicio de sesión con contraseña desde Hucha (puede pedir una comprobación "
               "contra programas automáticos, y Hucha no intenta saltársela). Usa la otra forma: pegar el token "
               "de tu sesión.",
    "TEMP_BLOCK": "Swile ha bloqueado los intentos durante un rato. Espera antes de volver a probar.",
    "NO_TOKENS": "Swile ha contestado sin los tokens de la sesión. Puede que su web haya cambiado.",
    "NO_WALLET": "En tu cuenta de Swile no aparece ninguna cartera de tickets de comida activa.",
    "BAD_INPUT": "Revisa lo que has escrito.",
}
# Fallos pasajeros: la conexión sigue «conectada» y se reintenta más tarde.
TRANSIENT = frozenset({"OFFLINE", "TIMEOUT", "NETWORK", "RATE_LIMIT", "SERVER"})


class SwileError(Exception):
    """Fallo al hablar con Swile. `code`: uno de MESSAGES (o HTTP_<estado>); `status`: estado
    HTTP (0 si no hubo respuesta); `message`: texto en español. Nunca lleva lo que contestó
    Swile ni ningún secreto. `ref`: lo que el dueño puede mandar al desarrollador."""

    def __init__(self, code: str, status: int = 0, message: str | None = None, detail: str = ""):
        self.code = re.sub(r"[^A-Z0-9_]", "", str(code or "").upper())[:40] or "DESCONOCIDO"
        self.status = int(status or 0)
        self.detail = re.sub(r"[^a-z0-9_]", "", str(detail or "").lower())[:40]
        self.message = message or spanish_message(self.code, self.status)
        super().__init__(self.ref)

    @property
    def ref(self) -> str:
        return error_ref(self.code, self.status, self.detail)

    @property
    def session_gone(self) -> bool:
        return self.code == "INVALID_GRANT"

    @property
    def rate_limited(self) -> bool:
        return self.code == "RATE_LIMIT" or self.status == 429

    @property
    def transient(self) -> bool:
        return self.code in TRANSIENT or self.status in (408, 429, 500, 502, 503, 504)


class NeedCode(Exception):
    """El inicio de sesión con contraseña pide un código de un solo uso. `channels`: por dónde
    puede mandarlo Swile (de CHANNELS; vacío si no lo dice)."""

    def __init__(self, channels: list[str]):
        self.channels = channels
        super().__init__("hace falta un código")


def error_ref(code: str, status: int = 0, detail: str = "") -> str:
    """Código que se enseña en pantalla para mandárselo al desarrollador: 'SW-SHAPE-200-wallets'.
    Solo letras, cifras y guiones; nunca datos del dueño."""
    ref = f"SW-{code}-{int(status or 0)}"
    return f"{ref}-{detail}" if detail else ref


def spanish_message(code: str, status: int = 0) -> str:
    if code in MESSAGES:
        return MESSAGES[code]
    if status == 429:
        return MESSAGES["RATE_LIMIT"]
    if status >= 500:
        return MESSAGES["SERVER"]
    return "Swile ha contestado con un error que Hucha no conoce."


def offline() -> bool:
    return bool(os.environ.get("HUCHA_OFFLINE"))


# ───────────────────────── peticiones ─────────────────────────

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Solo para tests: usa este transporte (httpx.MockTransport) en vez de la red."""
    global _transport
    _transport = transport


def _looks_html(text: str) -> bool:
    head = text[:300].lstrip().lower()
    return head.startswith("<") or "<html" in head or "<!doctype" in head


def _request(method: str, url: str, *, headers: dict[str, str], params: dict | None = None,
             json: Any = None) -> tuple[int, Any, str]:
    """Una petición. Devuelve (estado, JSON o None, 'json' | 'html' | 'otro'). SwileError si no
    hay respuesta utilizable (red, tamaño, redirección). No interpreta los errores HTTP."""
    parts = httpx.URL(url)
    if parts.scheme != "https" or parts.host not in HOSTS:
        raise SwileError("BAD_INPUT", 0, "Hucha no habla con esa dirección.")
    if _transport is None and offline():
        raise SwileError("OFFLINE")
    try:
        with httpx.Client(timeout=TIMEOUT, transport=_transport, follow_redirects=False) as client:
            with client.stream(method, url, params=params, json=json, headers=headers) as response:
                status = response.status_code
                chunks, size = [], 0
                for chunk in response.iter_bytes():
                    size += len(chunk)
                    if size > MAX_BODY:
                        raise SwileError("TOO_BIG", status)
                    chunks.append(chunk)
                encoding = response.encoding or "utf-8"
    except httpx.TimeoutException:
        raise SwileError("TIMEOUT") from None
    except httpx.HTTPError:
        raise SwileError("NETWORK") from None
    if 300 <= status < 400:
        raise SwileError("REDIRECT", status)
    try:
        text = b"".join(chunks).decode(encoding, "replace")
    except LookupError:
        text = b"".join(chunks).decode("utf-8", "replace")
    try:
        data = _json.loads(text) if text.strip() else None
    except ValueError:
        return status, None, "html" if _looks_html(text) else "otro"
    return status, data, "json"


def _http_error(status: int, kind: str) -> SwileError:
    """Error para un estado HTTP >= 400 de una petición de datos."""
    if status == 429:
        return SwileError("RATE_LIMIT", status)
    if status >= 500:
        return SwileError("SERVER", status)
    if status == 401:
        return SwileError("UNAUTHORIZED", status)
    if status == 403:
        return SwileError("CHALLENGE" if kind != "json" else "FORBIDDEN", status)
    if status == 404:
        return SwileError("NOT_FOUND", status)
    return SwileError(f"HTTP_{status}", status)


def _get(url: str, access_token: str, params: dict | None = None, detail: str = "") -> dict:
    """GET de datos con el token de acceso. Devuelve el objeto JSON."""
    if not isinstance(access_token, str) or not ACCESS_RE.match(access_token):
        raise SwileError("UNAUTHORIZED", 0)
    headers = dict(DATA_HEADERS)
    headers["Authorization"] = f"Bearer {access_token}"
    status, data, kind = _request("GET", url, headers=headers, params=params)
    if status >= 400:
        raise _http_error(status, kind)
    if kind != "json":
        raise SwileError("NOT_JSON", status, detail=detail)
    if not isinstance(data, dict):
        raise SwileError("SHAPE", status, detail=detail)
    return data


# ───────────────────────── tokens ─────────────────────────

def _tokens_from(data: Any, status: int) -> dict:
    """{'access_token', 'refresh_token' ('' si no viene), 'expires_in'} de una respuesta 200."""
    if not isinstance(data, dict):
        raise SwileError("NO_TOKENS", status)
    access = data.get("access_token")
    if not isinstance(access, str) or not ACCESS_RE.match(access):
        raise SwileError("NO_TOKENS", status)
    refresh = data.get("refresh_token")
    if not isinstance(refresh, str) or not REFRESH_RE.match(refresh):
        refresh = ""
    expires = data.get("expires_in")
    if isinstance(expires, bool) or not isinstance(expires, (int, float)) or not 60 <= expires <= 86400 * 30:
        expires = DEFAULT_EXPIRES
    return {"access_token": access, "refresh_token": refresh, "expires_in": int(expires)}


def _error_fields(data: Any) -> tuple[str, str]:
    """(error, descripción) de un cuerpo de error OAuth, en minúsculas. Solo para decidir; no se enseñan."""
    if not isinstance(data, dict):
        return "", ""
    return str(data.get("error") or "").strip().lower()[:80], str(data.get("error_description") or "").lower()[:300]


def refresh_grant(refresh_token: str) -> dict:
    """Cambia un token de renovación por tokens nuevos. El de renovación que devuelve es OTRO:
    hay que guardarlo antes de usar nada. SwileError('INVALID_GRANT') si Swile ya no lo acepta."""
    if not isinstance(refresh_token, str) or not REFRESH_RE.match(refresh_token):
        raise SwileError("INVALID_GRANT", 0)
    body = {"client_id": CLIENT_ID, "grant_type": "refresh_token", "refresh_token": refresh_token}
    status, data, kind = _request("POST", TOKEN_URL, json=body,
                                  headers={"Content-Type": "application/json", "Accept": "application/json"})
    if status == 200 and kind == "json":
        return _tokens_from(data, status)
    if status == 429:
        raise SwileError("RATE_LIMIT", status)
    if status >= 500:
        raise SwileError("SERVER", status)
    error, _ = _error_fields(data)
    if status in (400, 401) and kind == "json" and error in ("invalid_grant", "invalid_token", "invalid_request",
                                                             "unauthorized_client", "invalid_client"):
        raise SwileError("INVALID_GRANT", status, detail=error)
    if kind != "json":
        raise SwileError("CHALLENGE" if status in (401, 403) else "NOT_JSON", status, detail="token")
    if status in (400, 401, 403):
        raise SwileError("INVALID_GRANT", status, detail=error or "sin_error")
    raise SwileError(f"HTTP_{status}" if status >= 400 else "SHAPE", status, detail="token")


def new_attempt_id() -> str:
    return str(uuid.uuid4())


def password_grant(email: str, password: str, attempt_id: str, *, code: str = "", channel: str = "") -> dict:
    """Inicio de sesión con correo y contraseña (camino SIN CONFIRMAR, ver el bloque de arriba).

    Sin `code`: lo normal es que lance NeedCode (Swile pide un código de un solo uso). Con
    `channel` pide que el código llegue por ese canal (y vuelve a lanzar NeedCode). Con `code`
    devuelve los tokens. NUNCA reintenta por su cuenta: cada intento puede mandar un código.
    La contraseña solo viaja en el cuerpo de esta petición; no se guarda ni se registra."""
    if not EMAIL_RE.match(email or "") or not password or len(password) > 500:
        raise SwileError("BAD_INPUT", 0, "Escribe tu correo de Swile y tu contraseña.")
    body: dict[str, str] = {"client_id": CLIENT_ID, "grant_type": "password", "username": email,
                            "password": password}
    if channel:
        if channel not in CHANNELS:
            raise SwileError("BAD_INPUT", 0, "Ese canal no es válido.")
        body["secondary_factor"] = channel
    if code:
        if not CODE_RE.match(code):
            raise SwileError("BAD_CODE", 0)
        body["authentication_code"] = code
    headers = dict(SIGNIN_HEADERS)
    if re.match(r"^[0-9a-f\-]{36}$", attempt_id or ""):
        headers["x-swile-signin-attempt-id"] = attempt_id
    status, data, kind = _request("POST", TOKEN_URL, json=body, headers=headers)
    if status == 200 and kind == "json":
        return _tokens_from(data, status)
    if status == 429:
        raise SwileError("RATE_LIMIT", status)
    if status >= 500:
        raise SwileError("SERVER", status)
    if kind != "json":
        raise SwileError("CAPTCHA" if status in (401, 403) else "NOT_JSON", status, detail="signin")
    error, description = _error_fields(data)
    if error == NEED_CODE_ERROR:
        channels = data.get("channels") if isinstance(data, dict) else None
        raise NeedCode([c for c in channels if c in CHANNELS] if isinstance(channels, list) else [])
    if "later" in description or "too many" in description or "locked" in description:
        raise SwileError("TEMP_BLOCK", status, detail=error)
    if "captcha" in error or "captcha" in description:
        raise SwileError("CAPTCHA", status, detail="captcha")
    if "authentication_code" in error or "code" in error or "factor" in error:
        raise SwileError("BAD_CODE", status, detail=error)
    if error in ("invalid_grant", "invalid_credentials", "access_denied"):
        # Con código, Swile no dice cuál de las dos cosas falla.
        raise SwileError("BAD_CODE" if code else "BAD_CREDENTIALS", status, detail=error,
                         message="Swile no ha aceptado el código (o la contraseña). Empieza otra vez."
                         if code else None)
    if status in (401, 403):
        raise SwileError("CAPTCHA", status, detail=error or "sin_error")
    raise SwileError(f"HTTP_{status}" if status >= 400 else "SHAPE", status, detail=error or "signin")


# ───────────────────────── lectura: importes ─────────────────────────

def _pick(obj: Any, *names: str) -> Any:
    """Primer campo presente (los nombres llegan en camelCase [N] o snake_case [I])."""
    if isinstance(obj, dict):
        for name in names:
            if name in obj and obj[name] is not None:
                return obj[name]
    return None


def _currency(amount: Any) -> tuple[str, Any]:
    """(código ISO en mayúsculas o '', decimalPosition o None) de un objeto {value, currency}."""
    cur = amount.get("currency") if isinstance(amount, dict) else None
    if isinstance(cur, str):
        return cur.strip().upper(), None
    if not isinstance(cur, dict):
        return "", None
    return str(_pick(cur, "iso3", "iso_3", "iso") or "").strip().upper(), _pick(cur, "decimalPosition",
                                                                                 "decimal_position")


def wallet_cents(amount: Any) -> tuple[int | None, str]:
    """Saldo de una cartera en céntimos, o (None, motivo: 'moneda' | 'unidades').

    Se acepta SOLO lo inequívoco: un entero con currency.decimalPosition == 2 son céntimos
    [N]; un número con decimalPosition == 0 son euros (lo que manda de verdad la web para el
    saldo); un número con decimales y sin decimalPosition son euros [I]. Cualquier otra
    combinación (un entero sin decimalPosition puede ser 94 € o 94 céntimos) se rechaza."""
    if not isinstance(amount, dict):
        return None, "unidades"
    iso, position = _currency(amount)
    if iso and iso != "EUR":
        return None, "moneda"
    value = amount.get("value")
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None, "unidades"
    if isinstance(value, int) and position == 2:
        cents = value
    elif position == 0 or (isinstance(value, float) and position is None and value != int(value)):
        # decimalPosition 0 = el valor va en EUROS (visto en la web real, 20 dic 2026: el saldo
        # de las carteras llega así, con decimales, aunque las operaciones vayan en céntimos).
        try:
            scaled = Decimal(repr(value)) * 100
        except InvalidOperation:
            return None, "unidades"
        if scaled != scaled.to_integral_value():
            return None, "unidades"
        cents = int(scaled)
    else:
        return None, "unidades"
    if not 0 <= cents <= MAX_WALLET_CENTS:
        return None, "unidades"
    return cents, ""


def part_cents(amount: Any) -> tuple[int | None, str]:
    """Importe con signo, en céntimos, de una operación o de una de sus partes [N][I]: tiene que
    ser un ENTERO (y, si viene decimalPosition, valer 2). (None, 'moneda' | 'unidades') si no.
    Un decimal no vale ni cuando es redondo: «13.0» puede ser 13 céntimos o 13 euros, y esa
    duda es justo la que no se resuelve adivinando."""
    if not isinstance(amount, dict):
        return None, "unidades"
    iso, position = _currency(amount)
    if iso and iso != "EUR":
        return None, "moneda"
    value = amount.get("value")
    if isinstance(value, bool) or not isinstance(value, int):
        return None, "unidades"
    if position is not None and position != 2:
        return None, "unidades"
    if abs(value) > MAX_PART_CENTS:
        return None, "unidades"
    return value, ""


# ───────────────────────── lectura: carteras ─────────────────────────

def get_wallets(access_token: str) -> dict:
    """Saldo de la cartera de tickets de comida.

    Devuelve {'wallet_id', 'label', 'cents' (None si no se puede leer con seguridad),
    'problem' ('' | 'moneda' | 'unidades'), 'others': nº de carteras que no son de comida}.
    SwileError('SHAPE') si la respuesta no trae la lista; 'NO_WALLET' si no hay cartera de comida."""
    data = _get(WALLETS_URL, access_token, detail="wallets")
    wallets = data.get("wallets")
    if not isinstance(wallets, list):
        raise SwileError("SHAPE", 200, detail="wallets")
    meal = []
    for w in wallets:
        if not isinstance(w, dict):
            continue
        kind = str(_pick(w, "type", "walletDisplayType", "wallet_display_type") or "").strip().lower()
        if kind != MEAL_TYPE:
            continue
        if _pick(w, "archivedAt", "archived_at"):
            continue
        meal.append(w)
    if not meal:
        raise SwileError("NO_WALLET", 200)
    # Si hubiera varias, la activada primero.
    meal.sort(key=lambda w: 0 if _pick(w, "isActivated", "is_activated") is True else 1)
    chosen = meal[0]
    cents, problem = wallet_cents(chosen.get("balance"))
    return {"wallet_id": str(chosen.get("id") or "")[:80], "label": " ".join(str(chosen.get("label") or "").split())[:60],
            "cents": cents, "problem": problem, "others": len([w for w in wallets if isinstance(w, dict)]) - len(meal)}


# ───────────────────────── lectura: operaciones ─────────────────────────

def parse_day(text: Any) -> date | None:
    """Fecha ISO (con o sin zona) -> día en la hora local de este ordenador."""
    if not isinstance(text, str) or not text.strip():
        return None
    raw = text.strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(raw)
    except ValueError:
        try:
            return date.fromisoformat(raw[:10])
        except ValueError:
            return None
    day = dt.astimezone().date() if dt.tzinfo is not None else dt.date()
    return day if 2000 <= day.year <= 2100 else None


def _upper(value: Any) -> str:
    return re.sub(r"[^A-Z0-9_]", "", str(value or "").strip().upper())[:30]


def _is_meal_part(part: dict) -> bool | None:
    """¿Esta parte es de la cartera de comida? None = no se puede saber."""
    wallet = part.get("wallet")
    if isinstance(wallet, dict) and wallet.get("type"):
        return str(wallet["type"]).strip().lower() == MEAL_TYPE
    method = str(_pick(part, "paymentMethod", "payment_method") or "")
    if "MealVoucher" in method or method.strip().lower() == MEAL_TYPE:
        return True
    return False if method else None


def _is_card_part(part: dict) -> bool:
    return str(_pick(part, "paymentMethod", "payment_method") or "").replace("_", "").lower() == "creditcard"


def parse_operation(op: Any) -> tuple[dict | None, str]:
    """Una operación de Swile -> (fila, '') o (None, motivo).

    Solo cuenta la parte pagada con la cartera de COMIDA: la de la tarjeta bancaria enlazada
    llegará por el banco y la de la cartera de regalo no es de esta cuenta.
    Motivos: 'rechazado', 'otra_cartera' (nada de comida), 'moneda', 'estado' (estado que Hucha
    no conoce: no se importa), 'invalido' (sin id, fecha o partes legibles), 'cero'.
    Lanza SwileError('UNITS') si un importe no es un entero de céntimos, o si las partes no
    cuadran con el importe de la operación entera (el único cuyo signo se ha visto de verdad:
    negativo en los pagos): eso no es una operación rara, es que la interfaz no es como se
    creía, y entonces no se importa NADA.
    Una operación con alguna parte de comida aún sin capturar va entera como pendiente (se
    borra y se vuelve a leer en cada sincronización) y solo se apunta cuando está completa.

    Fila: {id, date, cents (>0), debit, pending, name, kind ('gasto'|'ingreso'|'reembolso'),
    food (bool: va a la categoría comida), raw, code, card_cents (parte de la tarjeta, 0 si no
    hay), refund_hint (bool: Swile marca un reembolso dentro del propio pago), status}."""
    if not isinstance(op, dict):
        return None, "invalido"
    op_id = str(op.get("id") or "").strip()
    if not re.match(r"^[A-Za-z0-9_\-]{6,80}$", op_id):
        return None, "invalido"
    day = parse_day(op.get("date"))
    parts = op.get("transactions")
    if day is None or not isinstance(parts, list) or not parts:
        return None, "invalido"
    booked = pending = card = 0
    seen_meal = declined = unknown = foreign = refund_hint = False
    statuses = set()
    for part in parts:
        if not isinstance(part, dict):
            return None, "invalido"
        status = _upper(part.get("status"))
        cents, why = part_cents(part.get("amount"))
        if status in DECLINED_STATUSES:
            declined = True
            continue
        if _is_card_part(part):
            if cents is not None:
                card += abs(cents)
            continue
        meal = _is_meal_part(part)
        if meal is None:
            return None, "invalido"
        if not meal:
            continue
        seen_meal = True
        if why == "moneda":
            foreign = True
            continue
        if cents is None:
            raise SwileError("UNITS", 200, detail="operacion")
        statuses.add(status)
        refunded = _pick(part, "refundedAmount", "refunded_amount")
        if isinstance(refunded, dict):
            refunded = refunded.get("value")
        if status == "REFUNDED" or (isinstance(refunded, (int, float)) and not isinstance(refunded, bool) and refunded):
            refund_hint = True
        if status in BOOKED_STATUSES:
            booked += cents
        elif status in PENDING_STATUSES:
            pending += cents
        else:
            unknown = True
    if not seen_meal:
        return None, "rechazado" if declined else "otra_cartera"
    if foreign:
        return None, "moneda"
    if unknown:
        return None, "estado"
    is_pending = pending != 0
    cents = booked + pending
    if cents == 0:
        return None, "rechazado" if declined else "cero"
    # Segunda opinión: el importe de la operación entera. Si dice lo contrario que las partes
    # (un pago cuyas partes suman en positivo se apuntaría como reembolso), o si la operación
    # se pagó solo con la cartera de comida y no suman lo mismo, no se importa nada.
    whole, _why = part_cents(op.get("amount"))
    if whole:
        only_meal = not declined and all(isinstance(p, dict) and _is_meal_part(p) for p in parts)
        if (whole < 0) != (cents < 0) or (only_meal and whole != cents):
            raise SwileError("UNITS", 200, detail="signo" if (whole < 0) != (cents < 0) else "suma")
    name = " ".join(str(op.get("name") or "").split())[:MAX_NAME]
    op_type = str(op.get("type") or "")[:60]
    display = str(_pick(op, "displayType", "display_type") or "")[:40]
    icon = _pick(op, "smallIcon", "small_icon", "largeIcon", "large_icon")
    icon_cat = str(icon.get("category") or "")[:30].lower() if isinstance(icon, dict) else ""
    part_types = {_upper(p.get("type")) for p in parts if isinstance(p, dict)}
    marks = f"{op_type} {display} {icon_cat}".lower()
    debit = cents < 0
    if debit:
        kind = "gasto"
        # Tickets que caducan o que la empresa retira: sale saldo, pero no es comida comprada.
        food = not any(w in marks for w in ("expir", "decommission", "emission"))
    elif "emission" in marks or "TOPUP" in part_types:
        kind, food = "ingreso", False       # la recarga de la empresa
    elif "merchant" in marks or "refund" in marks or "REFUND" in part_types:
        kind, food = "reembolso", True      # un comercio devuelve dinero a la cartera
    else:
        kind, food = "ingreso", False       # otra entrada (no se sabe qué es): ingreso sin categoría
    return {
        "id": op_id, "date": day.isoformat(), "cents": abs(cents), "debit": debit, "pending": is_pending,
        "name": name, "kind": kind, "food": food,
        "raw": " | ".join(x for x in (name, op_type, display, icon_cat) if x)[:300],
        "code": ("SWILE " + (op_type or display or "operacion"))[:60],
        "card_cents": card if debit else 0, "refund_hint": bool(refund_hint),
        "status": ",".join(sorted(s for s in statuses if s)),
    }, ""


def check_units(rows: list[dict]) -> None:
    """Segunda comprobación de unidades sobre el conjunto: si hay bastantes pagos y TODOS valen
    menos de 1 €, lo más probable es que Swile esté dando euros y no céntimos: se rechaza todo."""
    payments = [r["cents"] for r in rows if r["debit"]]
    if len(payments) >= 5 and max(payments) < 100:
        raise SwileError("UNITS", 200, detail="pagos_menores_de_1")


def get_operations_page(access_token: str, before: str = "") -> tuple[list, str, bool]:
    """Una página de operaciones (las más recientes primero). Devuelve (items, cursor de la
    siguiente o '', hay más). SwileError('SHAPE') si no trae la lista."""
    params = {"per": str(OPERATIONS_PER_PAGE)}
    if before:
        if len(before) > 60 or not re.match(r"^[0-9T:.+\-Z ]+$", before):
            raise SwileError("SHAPE", 200, detail="cursor")
        params["before"] = before
    data = _get(OPERATIONS_URL, access_token, params=params, detail="operaciones")
    items = data.get("items")
    if not isinstance(items, list):
        raise SwileError("SHAPE", 200, detail="operaciones")
    cursor = _pick(data, "nextCursor", "next_cursor")
    more = _pick(data, "hasMore", "has_more")
    return items, cursor if isinstance(cursor, str) else "", more is True


def history_floor(today: date, days: int) -> date:
    return today - timedelta(days=days)
