"""Cliente de Enable Banking (banca abierta). SOLO LECTURA: saldos y movimientos.

Aquí no hay ninguna llamada que mueva dinero, ni la habrá: de la API solo se
usan /application, /aspsps, /auth, /sessions y /accounts/{uid}/balances|transactions.

Cómo se identifica Hucha: cada petición lleva un JWT RS256 recién firmado con
la clave privada de la aplicación del dueño. Esa clave vive en un FICHERO junto
a la base de datos (`pem_path()`), nunca en la base de datos ni en git, y este
módulo no la devuelve, no la enseña y no la escribe en ningún registro. Tampoco
se registran los JWT ni los códigos de autorización.

Red: la dirección base es una constante; nunca se pide una URL que venga de
fuera. Con HUCHA_OFFLINE=1 no se sale a la red (se lanza BankError 'OFFLINE').
Los tests inyectan un transporte falso con `set_transport(httpx.MockTransport(...))`.

Datos de la API sacados de docs/enable-banking-notas.md.
"""
from __future__ import annotations

import os
import re
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import httpx
import jwt
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric import rsa

from . import db, repo

API_BASE = "https://api.enablebanking.com"
JWT_ISSUER = "enablebanking.com"
JWT_AUDIENCE = "api.enablebanking.com"
JWT_TTL = 300                          # segundos; se firma uno nuevo en cada petición
PEM_NAME = "enablebanking.pem"
PEM_MAX_BYTES = 20_000
TIMEOUT = httpx.Timeout(30.0, connect=8.0)
TX_TIMEOUT = httpx.Timeout(75.0, connect=8.0)   # el historial largo tarda: el banco contesta despacio
MAX_PAGES = 600                        # tope de páginas de movimientos por consulta (con 60, dos años de
                                       # una cuenta de uso diario se quedaban cortos: 3.000 movimientos)
MAX_CONSENT_SECONDS = 180 * 86400
ASPSP_CACHE_SECONDS = 600

UUID_RE = re.compile(r"^[0-9a-fA-F]{8}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{4}-[0-9a-fA-F]{12}$")
_ID_RE = re.compile(r"^[A-Za-z0-9._~\-]{1,200}$")      # uid de cuenta / id de sesión dentro de una ruta
COUNTRY_RE = re.compile(r"^[A-Z]{2}$")

# Códigos de error que significan «hay que volver a dar permiso en el banco».
SESSION_GONE = {"EXPIRED_SESSION", "REVOKED_SESSION", "CLOSED_SESSION", "SESSION_DOES_NOT_EXIST",
                "WRONG_SESSION_STATUS", "INVALID_SESSION", "CANCELLED_SESSION"}
RATE_LIMITED = {"ASPSP_RATE_LIMIT_EXCEEDED"}
# Fallos pasajeros: se reintenta más tarde sin cambiar el estado de la conexión.
TRANSIENT = {"ASPSP_ERROR", "ASPSP_TIMEOUT", "TIMEOUT", "NETWORK", "SERVER_ERROR", "OFFLINE",
             "ASPSP_RATE_LIMIT_EXCEEDED", "BAD_RESPONSE"}

MESSAGES = {
    "OFFLINE": "Hucha está en modo sin conexión y no puede hablar con Enable Banking.",
    "NOT_CONFIGURED": "Falta el identificador de la aplicación o el fichero de la clave de Enable Banking.",
    "BAD_KEY": "El fichero de la clave guardado no se puede leer. Vuelve a subirlo.",
    "TIMEOUT": "Enable Banking o el banco han tardado demasiado en contestar. Prueba más tarde.",
    "NETWORK": "No se ha podido conectar con Enable Banking. Comprueba la conexión a internet.",
    "BAD_RESPONSE": "Enable Banking ha contestado algo que Hucha no entiende.",
    "SERVER_ERROR": "Enable Banking tiene un problema en este momento. Prueba más tarde.",
    "UNAUTHORIZED_ACCESS": "Enable Banking no reconoce la aplicación: revisa el identificador y que la clave sea la de esa aplicación.",
    "EXPIRED_SESSION": "El permiso del banco ha caducado. Hay que renovarlo.",
    "REVOKED_SESSION": "El permiso del banco se ha retirado. Hay que darlo de nuevo.",
    "CLOSED_SESSION": "El permiso del banco está cerrado. Hay que darlo de nuevo.",
    "SESSION_DOES_NOT_EXIST": "Enable Banking ya no conoce este permiso. Hay que darlo de nuevo.",
    "WRONG_SESSION_STATUS": "El permiso del banco ya no está activo. Hay que darlo de nuevo.",
    "ASPSP_ERROR": "El banco ha dado un error. Suele ser pasajero: prueba más tarde.",
    "ASPSP_TIMEOUT": "El banco no ha contestado a tiempo. Prueba más tarde.",
    "ASPSP_PSU_ACTION_REQUIRED": "El banco pide que hagas algo en su app o en su web antes de seguir.",
    "ASPSP_ACCOUNT_NOT_ACCESSIBLE": "El banco no deja consultar esa cuenta.",
    "ASPSP_RATE_LIMIT_EXCEEDED": "El banco no admite más consultas por hoy. Hucha volverá a probar dentro de unas horas.",
    "NO_ACCOUNTS_ADDED": "La aplicación de Enable Banking no tiene cuentas enlazadas. Enlaza tus cuentas en su panel («Activate by linking accounts»).",
    "EXPIRED_AUTHORIZATION_CODE": "El código de vuelta del banco ha caducado. Empieza la conexión otra vez.",
    "WRONG_AUTHORIZATION_CODE": "El código de vuelta del banco no vale (quizá ya se usó). Empieza la conexión otra vez.",
    "REDIRECT_URI_NOT_ALLOWED": "La dirección de vuelta no está registrada en tu aplicación de Enable Banking. Tiene que ser exactamente la que enseña Hucha.",
    "WRONG_ASPSP_PROVIDED": "Enable Banking no conoce ese banco con ese nombre y país.",
    "WRONG_REQUEST_PARAMETERS": "Enable Banking ha rechazado la petición por sus datos.",
    "ACCOUNT_DOES_NOT_EXIST": "Enable Banking ya no conoce esa cuenta. Renueva el permiso.",
    "INVALID_ACCOUNT_ID": "Enable Banking no reconoce esa cuenta. Renueva el permiso.",
    "PSU_HEADER_NOT_PROVIDED": "El banco pide datos del navegador que Hucha no ha podido enviar.",
    "WRONG_TRANSACTIONS_PERIOD": "El banco no da movimientos de ese periodo.",
    "WRONG_DATE_INTERVAL": "El banco no acepta ese intervalo de fechas.",
    "WRONG_CONTINUATION_KEY": "El banco ha cortado la descarga a medias. Prueba otra vez.",
}


class BankError(Exception):
    """Fallo al hablar con Enable Banking.

    `code`: código de la API ('EXPIRED_SESSION', ...) o uno propio (OFFLINE,
    NOT_CONFIGURED, BAD_KEY, TIMEOUT, NETWORK, BAD_RESPONSE, SERVER_ERROR,
    HTTP_<estado>). `status`: estado HTTP (0 si no hubo respuesta).
    `message`: texto en español para enseñar al dueño. Nunca lleva secretos.
    """

    def __init__(self, code: str, status: int = 0, message: str | None = None):
        self.code = str(code or "DESCONOCIDO")[:60]
        self.status = int(status or 0)
        self.message = message or spanish_message(self.code, self.status)
        super().__init__(f"{self.code} ({self.status})")

    @property
    def session_gone(self) -> bool:
        return self.code in SESSION_GONE

    @property
    def rate_limited(self) -> bool:
        return self.status == 429 or self.code in RATE_LIMITED

    @property
    def transient(self) -> bool:
        return self.rate_limited or self.code in TRANSIENT or self.status in (408, 500, 502, 503, 504)


def spanish_message(code: str, status: int = 0) -> str:
    if code in MESSAGES:
        return MESSAGES[code]
    if status == 429:
        return MESSAGES["ASPSP_RATE_LIMIT_EXCEEDED"]
    if status == 401:
        return MESSAGES["UNAUTHORIZED_ACCESS"]
    if status >= 500:
        return MESSAGES["SERVER_ERROR"]
    safe = re.sub(r"[^A-Z0-9_]", "", str(code).upper())[:40] or "desconocido"
    return f"Enable Banking ha contestado con un error ({safe})."


# ───────────────────────── credenciales de la aplicación ─────────────────────────

def offline() -> bool:
    return bool(os.environ.get("HUCHA_OFFLINE"))


def pem_path() -> Path:
    return db.db_path().parent / PEM_NAME


def has_key() -> bool:
    try:
        return pem_path().is_file()
    except OSError:
        return False


def app_id() -> str:
    return repo.get_setting("eb_app_id", "").strip()


def valid_app_id(text: str) -> bool:
    return bool(UUID_RE.match((text or "").strip()))


def configured() -> bool:
    return valid_app_id(app_id()) and has_key()


def _load_private_key(data: bytes):
    """Clave privada RSA de un PEM sin contraseña. ValueError con texto para el dueño si no lo es."""
    if not data or len(data) > PEM_MAX_BYTES:
        raise ValueError("El fichero no parece la clave: está vacío o es demasiado grande.")
    if b"PRIVATE KEY" not in data:
        raise ValueError("Ese fichero no es una clave privada en formato PEM (el que descarga Enable Banking acaba en .pem).")
    try:
        key = serialization.load_pem_private_key(data, password=None)
    except TypeError:
        raise ValueError("La clave está protegida con contraseña y Hucha no puede usarla así.") from None
    except Exception:
        raise ValueError("No se ha podido leer la clave del fichero. Súbelo tal como lo descargaste.") from None
    if not isinstance(key, rsa.RSAPrivateKey):
        raise ValueError("La clave tiene que ser RSA, que es la que genera Enable Banking.")
    if key.key_size < 2048:
        raise ValueError("La clave RSA es demasiado corta.")
    return key


def validate_pem(data: bytes) -> bytes:
    """Comprueba que `data` es una clave privada RSA y la devuelve normalizada (PKCS#8, PEM).
    Lanza ValueError con un mensaje en español si no vale."""
    key = _load_private_key(data)
    return key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
                             serialization.NoEncryption())


def save_pem(data: bytes) -> None:
    """Valida y guarda la clave junto a la base de datos, con permisos de solo dueño donde el
    sistema lo permite (en Windows `chmod` apenas hace nada: manda la carpeta)."""
    pem = validate_pem(data)
    path = pem_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(pem)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def remove_pem() -> bool:
    try:
        pem_path().unlink()
        return True
    except FileNotFoundError:
        return False


def make_jwt(application_id: str | None = None, now: int | None = None) -> str:
    """JWT de aplicación recién firmado. BankError NOT_CONFIGURED / BAD_KEY si no se puede."""
    application_id = (application_id or app_id()).strip()
    if not valid_app_id(application_id) or not has_key():
        raise BankError("NOT_CONFIGURED")
    try:
        key = _load_private_key(pem_path().read_bytes())
    except (OSError, ValueError):
        raise BankError("BAD_KEY") from None
    iat = int(now if now is not None else time.time())
    return jwt.encode(
        {"iss": JWT_ISSUER, "aud": JWT_AUDIENCE, "iat": iat, "exp": iat + JWT_TTL},
        key, algorithm="RS256", headers={"typ": "JWT", "kid": application_id})


# ───────────────────────── peticiones ─────────────────────────

_transport: httpx.BaseTransport | None = None


def set_transport(transport: httpx.BaseTransport | None) -> None:
    """Solo para tests: usa este transporte (httpx.MockTransport) en vez de la red."""
    global _transport
    _transport = transport
    clear_cache()


def _request(method: str, path: str, *, params: dict | None = None, json: Any = None,
             headers: dict[str, str] | None = None, timeout: httpx.Timeout = TIMEOUT) -> Any:
    """Una petición a la API. Devuelve el JSON; BankError en cualquier otro caso."""
    if _transport is None and offline():
        raise BankError("OFFLINE")
    token = make_jwt()
    send = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    for name, value in (headers or {}).items():
        if value:
            send[str(name)] = str(value)[:500]
    try:
        with httpx.Client(base_url=API_BASE, timeout=timeout, transport=_transport,
                          follow_redirects=False) as client:
            response = client.request(method, path, params=params, json=json, headers=send)
    except httpx.TimeoutException:
        raise BankError("TIMEOUT") from None
    except httpx.HTTPError:
        raise BankError("NETWORK") from None
    if response.status_code >= 400:
        code = ""
        try:
            body = response.json()
            if isinstance(body, dict):
                code = str(body.get("error") or "")
        except ValueError:
            pass
        code = re.sub(r"[^A-Z0-9_]", "", code.upper())
        if not code:
            code = "SERVER_ERROR" if response.status_code >= 500 else f"HTTP_{response.status_code}"
        raise BankError(code, response.status_code)
    if response.status_code >= 300:
        raise BankError("BAD_RESPONSE", response.status_code)
    try:
        data = response.json()
    except ValueError:
        raise BankError("BAD_RESPONSE", response.status_code) from None
    if not isinstance(data, dict):
        raise BankError("BAD_RESPONSE", response.status_code)
    return data


def _safe_id(value: str) -> str:
    value = str(value or "")
    if not _ID_RE.match(value):
        raise BankError("INVALID_ACCOUNT_ID", 0)
    return value


def get_application() -> dict:
    """GET /application: name, environment, active, redirect_urls..."""
    return _request("GET", "/application")


_aspsp_cache: dict[tuple[str, str], tuple[float, list[dict]]] = {}
_cache_lock = threading.Lock()


def clear_cache() -> None:
    with _cache_lock:
        _aspsp_cache.clear()


def get_aspsps(country: str = "FR", psu_type: str = "personal", use_cache: bool = True) -> list[dict]:
    """Bancos disponibles en un país. Se guarda unos minutos en memoria."""
    country = (country or "").strip().upper()
    if not COUNTRY_RE.match(country):
        raise BankError("WRONG_REQUEST_PARAMETERS", 0, "Ese país no es válido.")
    key = (country, psu_type)
    if use_cache:
        with _cache_lock:
            hit = _aspsp_cache.get(key)
        if hit and time.monotonic() - hit[0] < ASPSP_CACHE_SECONDS:
            return hit[1]
    data = _request("GET", "/aspsps", params={"country": country, "psu_type": psu_type})
    items = data.get("aspsps")
    banks = [b for b in items if isinstance(b, dict) and b.get("name")] if isinstance(items, list) else []
    with _cache_lock:
        _aspsp_cache[key] = (time.monotonic(), banks)
    return banks


def consent_valid_until(maximum_consent_validity: Any, now: datetime | None = None) -> datetime:
    """Hasta cuándo pedir el permiso: lo máximo que deja el banco, con tope de 180 días y un pequeño margen."""
    try:
        seconds = int(maximum_consent_validity)
    except (TypeError, ValueError):
        seconds = MAX_CONSENT_SECONDS
    if seconds <= 0:
        seconds = MAX_CONSENT_SECONDS
    seconds = min(seconds, MAX_CONSENT_SECONDS)
    seconds -= min(3600, seconds // 20)
    return (now or datetime.now(timezone.utc)) + timedelta(seconds=seconds)


def start_auth(aspsp_name: str, aspsp_country: str, state: str, redirect_url: str,
               valid_until: datetime, psu_type: str = "personal", language: str = "es") -> dict:
    """POST /auth (solo lectura: saldos y movimientos). Devuelve {"url", "authorization_id", ...};
    `url` es siempre https (si no, BankError BAD_RESPONSE)."""
    body = {
        "access": {"valid_until": valid_until.astimezone(timezone.utc).isoformat(timespec="microseconds"),
                   "balances": True, "transactions": True},
        "aspsp": {"name": aspsp_name, "country": aspsp_country},
        "state": state, "redirect_url": redirect_url, "psu_type": psu_type, "language": language,
    }
    data = _request("POST", "/auth", json=body)
    url = str(data.get("url") or "")
    try:
        parts = httpx.URL(url)
        ok = parts.scheme == "https" and bool(parts.host)
    except Exception:
        ok = False
    if not ok or len(url) > 4000 or any(ch in url for ch in "\r\n\t "):
        raise BankError("BAD_RESPONSE", 200)
    return data


def create_session(code: str) -> dict:
    """POST /sessions: cambia el código de vuelta por la sesión (session_id, accounts, access)."""
    return _request("POST", "/sessions", json={"code": code})


def get_session(session_id: str) -> dict:
    return _request("GET", f"/sessions/{_safe_id(session_id)}")


def delete_session(session_id: str) -> dict:
    return _request("DELETE", f"/sessions/{_safe_id(session_id)}")


def get_balances(uid: str, psu_headers: dict[str, str] | None = None) -> list[dict]:
    data = _request("GET", f"/accounts/{_safe_id(uid)}/balances", headers=psu_headers)
    items = data.get("balances")
    return [b for b in items if isinstance(b, dict)] if isinstance(items, list) else []


def get_transactions(uid: str, date_from: str | None = None, date_to: str | None = None,
                     strategy: str | None = None, psu_headers: dict[str, str] | None = None,
                     max_pages: int = MAX_PAGES) -> tuple[list[dict], bool]:
    """Todos los movimientos de la consulta, siguiendo `continuation_key` con los MISMOS
    parámetros. Tolera páginas vacías con clave. Devuelve (movimientos, completo): `completo`
    es False si se llegó al tope de páginas o la clave se repitió (se corta para no dar vueltas).
    `last_fetch()` dice después cuántas páginas se pidieron y por qué paró."""
    base: dict[str, str] = {}
    if date_from:
        base["date_from"] = date_from
    if date_to:
        base["date_to"] = date_to
    if strategy:
        base["strategy"] = strategy
    path = f"/accounts/{_safe_id(uid)}/transactions"
    rows: list[dict] = []
    seen: set[str] = set()
    key: str | None = None
    info = {"pages": 0, "stop": "error", "max_pages": max(1, max_pages)}
    _fetch_info.value = info
    for _ in range(max(1, max_pages)):
        params = dict(base)
        if key:
            params["continuation_key"] = key
        data = _request("GET", path, params=params, headers=psu_headers, timeout=TX_TIMEOUT)
        info["pages"] += 1
        items = data.get("transactions")
        if isinstance(items, list):
            rows.extend(t for t in items if isinstance(t, dict))
        nxt = data.get("continuation_key")
        if not nxt:
            info["stop"] = "fin"
            return rows, True
        nxt = str(nxt)
        if nxt in seen:
            info["stop"] = "clave_repetida"
            return rows, False
        seen.add(nxt)
        key = nxt
    info["stop"] = "tope"
    return rows, False


_fetch_info = threading.local()


def last_fetch() -> dict:
    """Cómo acabó la última llamada a `get_transactions` de este hilo: {'pages', 'stop', 'max_pages'}.
    `stop`: 'fin' (el banco no dio más), 'tope' (se llegó a MAX_PAGES), 'clave_repetida' (el
    banco repitió la clave de continuación) o 'error'. {} si aún no se ha llamado."""
    return dict(getattr(_fetch_info, "value", None) or {})
