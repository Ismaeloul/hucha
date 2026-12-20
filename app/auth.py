"""Acceso a Hucha: una sola contraseña (la del dueño) y sesiones por cookie.

No hay usuarios ni correo. Lo que se guarda:
  * `settings.auth_password_hash`: la contraseña pasada por scrypt, en una sola
    cadena que se describe a sí misma (`scrypt$n$r$p$sal$clave`, base64 url).
    Vacía = todavía no se ha creado y /entrar ofrece crearla.
  * tabla `sessions`: el SHA-256 de cada token de sesión. El token (32 bytes al
    azar) solo vive en la cookie `hucha_s` del navegador.
  * tabla `login_attempts`: los intentos, para frenar a quien pruebe contraseñas
    aunque el servidor se reinicie. El freno va POR CLIENTE (dispositivo conocido,
    sesión o dirección de red): los fallos de otro no dejan fuera al dueño.
  * `settings.auth_setup_code`: el SHA-256 del código de un solo uso que hace falta
    para CREAR la contraseña (primera vez y tras `reset`). El código en claro solo
    está en la consola del servidor y en el fichero `codigo-inicial.txt`, junto a
    la base de datos, hasta que se usa.
  * `settings.auth_device_secret`: clave con la que se firma la cookie `hucha_d`
    («dispositivo conocido»: ya entró bien alguna vez).

Uso desde las rutas y el middleware (ver app/main.py y app/routes/acceso.py):

    auth.has_password()                      -> bool
    auth.set_password("…")                   (ValueError si no cumple la longitud)
    auth.try_password("…", client, known)    -> Attempt(ok, blocked, wait)
    auth.client_key(request)                 -> (client, known) para el freno
    auth.ensure_setup_code() / auth.try_setup_code("…", client, known)
    token = auth.create_session(user_agent)  -> str (para la cookie)
    auth.check_session(token)                -> (válida, renovada)
    auth.close_session(token) / close_other_sessions(token) / close_all_sessions()
    auth.count_sessions()                    -> int
    auth.safe_next(texto)                    -> ruta relativa segura o "/"
    auth.current_token(request)              -> token de la cookie o ""
    auth.set_cookie(response, token, secure) / auth.clear_cookie(response)

Si se olvida la contraseña, en la máquina donde corre Hucha:

    python -m app.auth reset     borra la contraseña y todas las sesiones; escribe el código para crear otra
    python -m app.auth codigo    escribe un código nuevo para crear la contraseña (si aún no hay)
    python -m app.auth status    dice si hay contraseña y cuántas sesiones abiertas
    python -m app.auth dispositivo   código de desbloqueo (30 min, un uso) para entrar desde un
                                     dispositivo nuevo cuando el freno general hace esperar
    python -m app.auth desbloquear   olvida todos los intentos fallidos apuntados

Nada de este módulo imprime ni devuelve la huella de la contraseña ni los tokens
guardados. Lo único que se escribe en claro es el código de un solo uso para
crear la contraseña, que deja de valer en cuanto se usa.
"""
from __future__ import annotations

import base64
import hashlib
import hmac
import ipaddress
import math
import os
import socket
import time
import re
import secrets
import sys
import threading
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from urllib.parse import urlsplit

from . import db

COOKIE = "hucha_s"
# Por https la cookie lleva el prefijo `__Host-`: el navegador solo la acepta con `Secure`,
# `Path=/` y sin `Domain`, así que ni una página sin cifrar ni otra aplicación de otro
# subdominio pueden ponerla ni pisarla. Por http (red local) se usa el nombre de siempre.
SECURE_COOKIE = "__Host-hucha_s"
SESSION_DAYS = 30               # sin usarla durante estos días, la sesión caduca
SESSION_SECONDS = SESSION_DAYS * 24 * 3600
SESSION_MAX_DAYS = 90           # vida máxima de una sesión desde que se abrió, se use o no
SESSION_MAX_SECONDS = SESSION_MAX_DAYS * 24 * 3600
TOUCH_SECONDS = 3600            # la caducidad se renueva como mucho una vez por hora
MIN_LENGTH = 10
MAX_LENGTH = 200
# Contraseñas que cualquiera prueba primero (se comparan en minúsculas). No es una lista
# exhaustiva: junto con la longitud mínima y el freno de intentos basta para una sola llave.
COMMON_PASSWORDS = frozenset("""
1234567890 0123456789 0987654321 9876543210 1234567891 12345678910 123456789a 1q2w3e4r5t
1q2w3e4r5t6y qwertyuiop qwertyuiop1 qwerty12345 qwerty123456 1qaz2wsx3edc password12
password123 password1234 passwordpassword contraseña1 contrasena1 contraseña123 contrasena123
contraseña1234 contrasena1234 micontraseña micontrasena iloveyou12 iloveyou123 administrador
admin12345 administrator hucha12345 huchahucha mihucha123 abcdefghij abcdefghijk abc1234567
1122334455 1212121212 letmein123 welcome123 bienvenido1 bienvenido123 motdepasse motdepasse1
azertyuiop azerty12345 football123 superman123 sunshine123 princess123 changeme123 umbrel12345
umbrelumbrel
""".split())

# Variables de entorno del despliegue (ver docs/GUIA_HUCHA.md, «Seguridad y despliegue»).
ENV_TRUSTED_PROXIES = "HUCHA_TRUSTED_PROXIES"   # direcciones o redes (CIDR) del proxy de delante, separadas por comas
ENV_REQUIRE_HTTPS = "HUCHA_REQUIRE_HTTPS"       # "1": nada que no sea /static se sirve por http sin cifrar

SCRYPT_N, SCRYPT_R, SCRYPT_P, SCRYPT_KEY = 2 ** 14, 8, 1, 32
SALT_BYTES = 16

FREE_FAILURES = 5               # fallos seguidos (del mismo cliente) sin espera
FIRST_WAIT = 30                 # segundos; se dobla con cada fallo más
MAX_WAIT = 15 * 60              # tope de la espera de un cliente
# Red de seguridad contra quien reparte los intentos entre muchas direcciones: como mucho
# estos fallos por hora entre TODOS los clientes desconocidos. No afecta a un dispositivo
# conocido (cookie `hucha_d`) ni a quien ya tiene la sesión abierta.
BACKSTOP_FAILURES = 30
BACKSTOP_SECONDS = 3600
ATTEMPT_KEEP_SECONDS = 24 * 3600     # los intentos de más de un día se olvidan

SETTING = "auth_password_hash"
SETUP_SETTING = "auth_setup_code"            # SHA-256 del código para crear la contraseña ('' = ninguno)
DEVICE_SETTING = "auth_device_secret"
SETUP_FILE = "codigo-inicial.txt"
SETUP_ALPHABET = "ABCDEFGHJKLMNPQRSTUVWXYZ23456789"     # sin 0/O ni 1/I
DEVICE_COOKIE = "hucha_d"
SECURE_DEVICE_COOKIE = "__Host-hucha_d"
DEVICE_SECONDS = 365 * 24 * 3600
UNLOCK_SETTING = "auth_unlock_code"          # '<SHA-256>:<caduca ISO>' del código de desbloqueo ('' = ninguno)
UNLOCK_SECONDS = 30 * 60
LOGIN_PATH = "/entrar"
LOGOUT_PATH = "/salir"


def _now() -> datetime:
    """Hora actual en UTC, sin zona. Los tests la sustituyen (monkeypatch) para mover el reloj."""
    return datetime.now(timezone.utc).replace(tzinfo=None, microsecond=0)


def _iso(moment: datetime) -> str:
    return moment.replace(microsecond=0).isoformat()


def _parse(text) -> datetime | None:
    try:
        return datetime.fromisoformat(str(text))
    except (TypeError, ValueError):
        return None


# ───────────────────────── contraseña ─────────────────────────

def _b64(data: bytes) -> str:
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _unb64(text: str) -> bytes:
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def _bytes(password: str) -> bytes:
    return str(password).encode("utf-8", "surrogatepass")


_scrypt_slots = threading.BoundedSemaphore(4)    # cada cálculo usa ~16 MB: como mucho 4 a la vez


def _scrypt(password: str, salt: bytes, n: int = SCRYPT_N, r: int = SCRYPT_R, p: int = SCRYPT_P,
            length: int = SCRYPT_KEY) -> bytes:
    with _scrypt_slots:
        return hashlib.scrypt(_bytes(password), salt=salt, n=n, r=r, p=p, dklen=length,
                              maxmem=256 * n * r + 2 ** 20)


def hash_password(password: str) -> str:
    """Huella de la contraseña: `scrypt$16384$8$1$<sal>$<clave>` con sal nueva de 16 bytes."""
    salt = secrets.token_bytes(SALT_BYTES)
    return "$".join(["scrypt", str(SCRYPT_N), str(SCRYPT_R), str(SCRYPT_P),
                     _b64(salt), _b64(_scrypt(password, salt))])


_DUMMY_SALT = secrets.token_bytes(SALT_BYTES)


def verify_password(password: str, stored: str) -> bool:
    """Compara en tiempo constante. SIEMPRE hace el cálculo de scrypt, también
    cuando no hay huella guardada o está estropeada (así no se nota la diferencia)."""
    try:
        scheme, n, r, p, salt, key = str(stored or "").split("$")
        n, r, p = int(n), int(r), int(p)
        salt, key = _unb64(salt), _unb64(key)
        if scheme != "scrypt" or not (2 <= n <= 2 ** 20 and 1 <= r <= 32 and 1 <= p <= 16) \
                or not salt or not 16 <= len(key) <= 64:
            raise ValueError
        candidate = _scrypt(password, salt, n, r, p, len(key))
    except (ValueError, TypeError, MemoryError, OverflowError):
        _scrypt(password, _DUMMY_SALT)
        return False
    return hmac.compare_digest(candidate, key)


def _stored_hash() -> str:
    with db.connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (SETTING,)).fetchone()
    return row["value"] if row is not None else ""


def has_password() -> bool:
    """¿Se ha creado ya la contraseña?"""
    return bool(_stored_hash())


def password_problem(password: str, repeat: str | None = None) -> str:
    """Texto del problema de una contraseña nueva, o '' si vale."""
    password = str(password or "")
    if len(password) < MIN_LENGTH:
        return f"La contraseña tiene que tener al menos {MIN_LENGTH} caracteres."
    if len(password) > MAX_LENGTH:
        return f"La contraseña no puede pasar de {MAX_LENGTH} caracteres."
    if repeat is not None and password != repeat:
        return "Las dos contraseñas no coinciden."
    if _too_easy(password):
        return "Esa contraseña es de las primeras que probaría cualquiera. Elige otra menos corriente."
    return ""


def _too_easy(password: str) -> bool:
    """¿Es una contraseña de las que se prueban primero? (lista corta, un solo carácter
    repetido, o una escalera de cifras o letras seguidas como 2345678901 / abcdefghij)."""
    low = password.casefold()
    if low in COMMON_PASSWORDS or len(set(low)) <= 2:
        return True
    steps = {(ord(b) - ord(a)) % 10 if a.isdigit() and b.isdigit() else ord(b) - ord(a)
             for a, b in zip(low, low[1:])}
    return steps in ({1}, {-1}, {9})


def set_password(password: str) -> None:
    """Guarda la contraseña (sustituye a la que hubiera). ValueError si es demasiado
    corta o larga. No toca las sesiones: ciérralas tú si hace falta. El código para
    crear la contraseña, si quedaba alguno, deja de valer."""
    problem = password_problem(password)
    if problem:
        raise ValueError(problem)
    hashed = hash_password(password)
    with db.connect() as con:
        _put(con, SETTING, hashed)
        _put(con, SETUP_SETTING, "")
        con.execute("DELETE FROM login_attempts")
    _remove_setup_file()


def _put(con, key: str, value: str) -> None:
    con.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))


def _get(key: str) -> str:
    with db.connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else ""


# ───────────────────────── código para crear la contraseña ─────────────────────────

def setup_code_path():
    """Fichero (junto a la base de datos) donde queda el código hasta que se usa."""
    return db.db_path().parent / SETUP_FILE


def _remove_setup_file() -> None:
    try:
        setup_code_path().unlink()
    except OSError:
        pass


def _code_digest(text) -> str:
    clean = "".join(ch for ch in str(text or "").upper() if ch.isalnum())
    return hashlib.sha256(("hucha-setup:" + clean).encode("utf-8", "surrogatepass")).hexdigest()


def new_setup_code() -> str:
    """Genera un código nuevo de un solo uso (el anterior deja de valer), guarda solo su
    SHA-256 y lo deja escrito en `codigo-inicial.txt`. Devuelve el código."""
    raw = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(10))
    code = f"{raw[:5]}-{raw[5:]}"
    with db.connect() as con:
        _put(con, SETUP_SETTING, _code_digest(code))
    try:
        setup_code_path().write_text(
            code + "\n\nCódigo de un solo uso para crear la contraseña de Hucha en /entrar.\n"
            "Este fichero se borra solo cuando la contraseña queda creada.\n", encoding="utf-8")
    except OSError:
        pass
    return code


def ensure_setup_code(fresh: bool = False) -> str | None:
    """Si todavía no hay contraseña, se asegura de que exista un código para crearla.
    Devuelve el código recién generado, o None si no ha hecho falta generar ninguno
    (ya hay contraseña, o ya había un código y no se pide uno nuevo con `fresh`)."""
    if has_password():
        if _get(SETUP_SETTING):
            with db.connect() as con:
                _put(con, SETUP_SETTING, "")
        _remove_setup_file()
        return None
    if fresh or not _get(SETUP_SETTING):
        return new_setup_code()
    return None


def announce_setup_code(code: str | None) -> None:
    """Escribe en la consola del servidor el código para crear la contraseña."""
    if not code:
        return
    try:
        print(f"Hucha: todavía no hay contraseña. Código para crearla en {LOGIN_PATH}: {code} "
              f"(también en {setup_code_path()})", flush=True)
    except (UnicodeError, OSError):          # consola que no admite acentos, o sin consola
        try:
            print(f"Hucha: codigo para crear la clave en {LOGIN_PATH}: {code}", flush=True)
        except (UnicodeError, OSError):
            pass


def _setup_code_matches(text) -> bool:
    stored = _get(SETUP_SETTING)
    return bool(stored) and hmac.compare_digest(_code_digest(text), stored)


# ───────────────────────── código de desbloqueo (solo desde la máquina) ─────────────────────────
# Detrás de un proxy todos los navegadores desconocidos comparten freno: alguien que falle a
# propósito puede dejar esperando a un dispositivo NUEVO del dueño. El dueño, que sí puede
# ejecutar órdenes en la máquina, saca un código (`python -m app.auth dispositivo`) y lo escribe
# en /entrar junto a su contraseña: ese intento tiene su propio contador y no espera por los
# fallos de nadie. El código no sustituye a la contraseña, vale 30 minutos y un solo acierto.

def new_unlock_code() -> str:
    """Genera un código de desbloqueo (el anterior deja de valer) y devuelve el texto."""
    raw = "".join(secrets.choice(SETUP_ALPHABET) for _ in range(10))
    code = f"{raw[:5]}-{raw[5:]}"
    expires = _iso(_now() + timedelta(seconds=UNLOCK_SECONDS))
    with db.connect() as con:
        _put(con, UNLOCK_SETTING, _unlock_digest(code) + ":" + expires)
    return code


def _unlock_digest(text) -> str:
    clean = "".join(ch for ch in str(text or "").upper() if ch.isalnum())
    return hashlib.sha256(("hucha-unlock:" + clean).encode("utf-8", "surrogatepass")).hexdigest()


def unlock_client(code) -> str:
    """Cliente del freno ('c:<…>') para quien trae un código de desbloqueo válido; '' si no vale."""
    if not str(code or "").strip() or len(str(code)) > 60:
        return ""
    digest, _, expires = _get(UNLOCK_SETTING).partition(":")
    moment = _parse(expires)
    if not digest or moment is None or moment <= _now():
        return ""
    return "c:" + digest[:24] if hmac.compare_digest(_unlock_digest(code), digest) else ""


def clear_unlock_code() -> None:
    with db.connect() as con:
        _put(con, UNLOCK_SETTING, "")


def clear_attempts() -> int:
    """Olvida todos los intentos apuntados (`python -m app.auth desbloquear`)."""
    with db.connect() as con:
        return con.execute("DELETE FROM login_attempts").rowcount


def failures_summary(hours: int = 24) -> dict:
    """Intentos fallidos de entrar desde navegadores desconocidos en las últimas horas, para
    enseñárselo al dueño: {"fallos", "ultimo" (datetime UTC o None), "freno_general" (bool)}."""
    now = _now()
    with db.connect() as con:
        row = con.execute(
            "SELECT COUNT(*) AS n, MAX(at) AS last FROM login_attempts WHERE ok = 0 AND at > ?"
            " AND client NOT LIKE 'd:%' AND client NOT LIKE 's:%' AND client NOT LIKE 'c:%'",
            (_iso(now - timedelta(hours=hours)),)).fetchone()
        recent = con.execute(
            "SELECT COUNT(*) FROM login_attempts WHERE ok = 0 AND at > ? AND client NOT LIKE 'd:%'"
            " AND client NOT LIKE 's:%' AND client NOT LIKE 'c:%'",
            (_iso(now - timedelta(seconds=BACKSTOP_SECONDS)),)).fetchone()[0]
    return {"fallos": int(row["n"] or 0), "ultimo": _parse(row["last"]) if row["last"] else None,
            "freno_general": recent >= BACKSTOP_FAILURES}


# ───────────────────────── freno a quien prueba contraseñas ─────────────────────────

@dataclass(frozen=True)
class Attempt:
    """Resultado de `try_password`.

    ok       la contraseña era correcta
    blocked  no se ha llegado a mirar: hay que esperar `wait` segundos
    wait     segundos que quedan antes del siguiente intento (0 = se puede probar ya)
    """
    ok: bool
    blocked: bool = False
    wait: int = 0


def _wait_for(failures: int) -> int:
    if failures < FREE_FAILURES:
        return 0
    return min(FIRST_WAIT * 2 ** min(failures - FREE_FAILURES, 20), MAX_WAIT)


def _client(client) -> str:
    return str(client or "")[:80]


def _throttle(con, now: datetime, client: str = "", known: bool = False) -> int:
    """Segundos que le faltan a ESTE cliente para poder intentarlo.

    Cuenta sus fallos seguidos (los de otros clientes no le afectan). Además, un cliente
    desconocido espera si entre todos los desconocidos ya hay demasiados fallos en la
    última hora (quien reparte los intentos entre muchas direcciones tampoco pasa)."""
    client = _client(client)
    last_ok = con.execute("SELECT COALESCE(MAX(id), 0) FROM login_attempts WHERE ok = 1 AND client = ?",
                          (client,)).fetchone()[0]
    rows = con.execute("SELECT at FROM login_attempts WHERE ok = 0 AND client = ? AND id > ? ORDER BY id",
                       (client, last_ok)).fetchall()
    wait = _wait_for(len(rows))
    remaining = 0
    if wait:
        last = _parse(rows[-1]["at"]) or now
        remaining = math.ceil((last + timedelta(seconds=wait) - now).total_seconds())
        remaining = max(0, min(remaining, wait))      # min: un reloj que retrocede no alarga la espera
    if not known:
        since = _iso(now - timedelta(seconds=BACKSTOP_SECONDS))
        recent = con.execute(
            "SELECT at FROM login_attempts WHERE ok = 0 AND at > ? AND client NOT LIKE 'd:%'"
            " AND client NOT LIKE 's:%' AND client NOT LIKE 'c:%' ORDER BY id DESC LIMIT ?",
            (since, BACKSTOP_FAILURES)).fetchall()
        if len(recent) >= BACKSTOP_FAILURES:
            oldest = _parse(recent[-1]["at"]) or now
            general = math.ceil((oldest + timedelta(seconds=BACKSTOP_SECONDS) - now).total_seconds())
            remaining = max(remaining, min(max(0, general), BACKSTOP_SECONDS))
    return remaining


def wait_seconds(client: str = "", known: bool = False) -> int:
    """Segundos que ese cliente tiene que esperar ahora mismo antes de probar (0 = ninguno)."""
    with db.connect() as con:
        return _throttle(con, _now(), client, known)


def _guarded(check, client: str, known: bool) -> Attempt:
    """Un intento con freno: `check()` (lo caro) solo se ejecuta si a ese cliente no le toca esperar."""
    client = _client(client)
    remaining = wait_seconds(client, known)
    if remaining:                                    # ni se mira: no gasta CPU ni alarga la espera
        return Attempt(False, blocked=True, wait=remaining)
    matches = bool(check())
    now = _now()
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        remaining = _throttle(con, now, client, known)
        if remaining:
            return Attempt(False, blocked=True, wait=remaining)
        con.execute("DELETE FROM login_attempts WHERE at < ?",
                    (_iso(now - timedelta(seconds=ATTEMPT_KEEP_SECONDS)),))
        if matches:
            con.execute("DELETE FROM login_attempts WHERE client = ?", (client,))
            con.execute("INSERT INTO login_attempts (at, ok, client) VALUES (?, 1, ?)", (_iso(now), client))
            return Attempt(True)
        con.execute("INSERT INTO login_attempts (at, ok, client) VALUES (?, 0, ?)", (_iso(now), client))
        con.execute("DELETE FROM login_attempts WHERE id <= (SELECT MAX(id) FROM login_attempts) - 2000")
        return Attempt(False, wait=_throttle(con, now, client, known))


def try_password(password: str, client: str = "", known: bool = False) -> Attempt:
    """Comprueba la contraseña respetando el freno de ese cliente.

    `client` identifica a quien lo intenta (ver `client_key`; para un paso «confirma con
    tu contraseña» dentro de la app usa `session_client(token)` con `known=True`).
    Tras 5 fallos seguidos del mismo cliente hay que esperar 30 s, y el doble con cada
    fallo más, hasta 15 min. Mientras dura la espera el intento ni se mira ni cuenta
    (quien insista no alarga la espera ni hace trabajar al servidor). Un acierto pone
    su contador a cero. Los fallos de OTROS clientes no bloquean a este.
    """
    password = str(password or "")
    candidate = password if len(password) <= MAX_LENGTH else ""
    return _guarded(lambda: verify_password(candidate, _stored_hash()), client, known)


def try_setup_code(code: str, client: str = "", known: bool = False) -> Attempt:
    """Comprueba el código para crear la contraseña, con el mismo freno que las contraseñas."""
    return _guarded(lambda: _setup_code_matches(code), client, known)


# ───────────────────────── quién lo intenta ─────────────────────────

def _device_secret() -> bytes:
    secret = _get(DEVICE_SETTING)
    if not secret:
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            row = con.execute("SELECT value FROM settings WHERE key = ?", (DEVICE_SETTING,)).fetchone()
            secret = row["value"] if row is not None and row["value"] else secrets.token_urlsafe(32)
            _put(con, DEVICE_SETTING, secret)
    return secret.encode("ascii", "ignore")


def _device_signature(device_id: str) -> str:
    return hmac.new(_device_secret(), device_id.encode("utf-8", "surrogatepass"), hashlib.sha256).hexdigest()[:40]


def new_device_value() -> str:
    """Valor para la cookie `hucha_d`: un identificador al azar firmado por este servidor."""
    device_id = secrets.token_urlsafe(16)
    return f"{device_id}.{_device_signature(device_id)}"


def device_id(value) -> str:
    """Identificador de un dispositivo conocido a partir de su cookie ('' si no vale)."""
    device, _, signature = str(value or "").partition(".")
    if not device or not signature or len(device) > 60 or len(signature) > 80:
        return ""
    return device if hmac.compare_digest(signature, _device_signature(device)) else ""


def trusted_proxies() -> list:
    """Redes del proxy de delante (variable HUCHA_TRUSTED_PROXIES: direcciones o CIDR separados
    por comas). Vacía = no se cree ninguna cabecera X-Forwarded-For. Lo que no se entiende se
    ignora; '*' NO se admite (cualquiera podría elegir su dirección)."""
    nets = []
    for part in os.environ.get(ENV_TRUSTED_PROXIES, "").split(","):
        part = part.strip()
        if not part or part == "*":
            continue
        try:
            nets.append(ipaddress.ip_network(part, strict=False))
        except ValueError:
            if part.lower().startswith("dns:"):      # por nombre, pedido a propósito: dns:app_proxy
                nets.extend(_resolve_proxy(part[4:].strip()))
    return nets


_PROXY_NAMES: dict = {}          # nombre -> (cuándo se miró, redes): el DNS no se pregunta en cada petición
_PROXY_NAME_SECONDS = 60


def _resolve_proxy(name: str) -> list:
    """Un proxy de confianza dado por NOMBRE (en Umbrel, `app_proxy`: su dirección cambia en
    cada arranque): las direcciones que tiene ahora ese nombre. Si no se puede resolver, ninguna."""
    if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9_.-]{0,251}[A-Za-z0-9])?", name):
        return []
    now = time.monotonic()
    cached = _PROXY_NAMES.get(name)
    if cached and now - cached[0] < _PROXY_NAME_SECONDS:
        return cached[1]
    nets = []
    try:
        for info in socket.getaddrinfo(name, None):
            address = _ip(info[4][0])
            if address is not None:
                net = ipaddress.ip_network(str(address))
                if net not in nets:
                    nets.append(net)
    except OSError:
        nets = []
    _PROXY_NAMES[name] = (now, nets)
    return nets


def _ip(text):
    try:
        return ipaddress.ip_address(str(text).strip().split("%")[0])
    except ValueError:
        return None


def client_ip(scope_or_request) -> str:
    """Dirección de quien hace la petición. Normalmente la del otro extremo de la conexión.
    Si ese extremo es un proxy de confianza (HUCHA_TRUSTED_PROXIES), la última dirección de
    `X-Forwarded-For` que NO sea de un proxy de confianza: es la que el proxy vio de verdad;
    lo que el cliente escriba delante en esa cabecera no cuenta."""
    scope = scope_or_request if isinstance(scope_or_request, dict) else getattr(scope_or_request, "scope", None)
    if not isinstance(scope, dict):         # algo que solo se parece a una petición
        return str(getattr(getattr(scope_or_request, "client", None), "host", "") or "")
    peer = str((scope.get("client") or ("", 0))[0] or "")
    nets = trusted_proxies()
    address = _ip(peer)
    if not nets or address is None or not any(address in net for net in nets):
        return peer
    forwarded = ",".join(value.decode("latin-1") for name, value in scope.get("headers", [])
                         if name == b"x-forwarded-for")
    for part in reversed(forwarded.split(",")):
        candidate = _ip(part)
        if candidate is None:
            if part.strip():
                break                      # algo que no es una dirección: no se sigue más allá
            continue
        if not any(candidate in net for net in nets):
            return str(candidate)
    return peer


def client_key(request) -> tuple[str, bool]:
    """(cliente, conocido) de una petición, para el freno de intentos.

    Un navegador que ya entró bien alguna vez lleva la cookie firmada `hucha_d` y tiene
    su propio contador ('d:<id>', conocido): nadie más puede agotárselo. Los demás se
    cuentan por la dirección de red desde la que llegan ('ip:<dirección>', ver `client_ip`)."""
    device = device_id(request.cookies.get(device_cookie_name(is_https(request)), ""))
    if device:
        return "d:" + device, True
    return "ip:" + client_ip(request)[:60], False


def session_client(token: str | None) -> str:
    """Cliente del freno para una sesión ya abierta (cambiar la contraseña desde Ajustes)."""
    return "s:" + _token_hash(token or "")[:24]


def set_device_cookie(response, request, secure: bool) -> None:
    """Marca este navegador como dispositivo conocido (si no lo estaba ya)."""
    name = device_cookie_name(secure)
    if device_id(request.cookies.get(name, "")):
        return
    response.set_cookie(name, new_device_value(), max_age=DEVICE_SECONDS, path="/", httponly=True,
                        samesite="lax", secure=bool(secure))


def wait_text(seconds: int) -> str:
    """'30 segundos', '1 minuto', '15 minutos'."""
    seconds = max(1, int(seconds))
    if seconds < 60:
        return f"{seconds} segundo{'' if seconds == 1 else 's'}"
    minutes = math.ceil(seconds / 60)
    return f"{minutes} minuto{'' if minutes == 1 else 's'}"


# ───────────────────────── sesiones ─────────────────────────

def _token_hash(token: str) -> str:
    return hashlib.sha256(str(token).encode("utf-8", "surrogatepass")).hexdigest()


def create_session(user_agent: str = "") -> str:
    """Abre una sesión y devuelve el token para la cookie (no se guarda; solo su SHA-256)."""
    token = secrets.token_urlsafe(32)
    now = _now()
    with db.connect() as con:
        con.execute("DELETE FROM sessions WHERE expires_at IS NULL OR expires_at <= ?", (_iso(now),))
        con.execute(
            "INSERT INTO sessions (token_hash, created_at, last_seen, expires_at, user_agent) VALUES (?,?,?,?,?)",
            (_token_hash(token), _iso(now), _iso(now), _iso(now + timedelta(seconds=SESSION_SECONDS)),
             str(user_agent or "")[:300]),
        )
    return token


def _session_end(created: datetime, now: datetime) -> datetime:
    """Hasta cuándo vale una sesión usada ahora: 30 días más, sin pasar nunca de 90 desde que se abrió."""
    return min(now + timedelta(seconds=SESSION_SECONDS), created + timedelta(seconds=SESSION_MAX_SECONDS))


def check_session(token: str | None) -> tuple[bool, bool]:
    """(válida, renovada). Con cada uso la sesión se alarga 30 días más, pero solo
    se escribe (y `renovada` es True, para volver a mandar la cookie) si ha pasado
    más de una hora desde la última vez. Una sesión caducada se borra aquí mismo.
    Ninguna sesión vive más de 90 días desde que se abrió, se use lo que se use: un
    token robado no se puede mantener vivo para siempre."""
    if not token or len(token) > 200:
        return False, False
    digest = _token_hash(token)
    now = _now()
    with db.connect() as con:
        row = con.execute("SELECT created_at, last_seen, expires_at FROM sessions WHERE token_hash = ?",
                          (digest,)).fetchone()
        if row is None:
            return False, False
        expires = _parse(row["expires_at"])
        created = _parse(row["created_at"])
        too_old = created is None or created + timedelta(seconds=SESSION_MAX_SECONDS) <= now
        if expires is None or expires <= now or too_old:
            con.execute("DELETE FROM sessions WHERE expires_at IS NULL OR expires_at <= ?", (_iso(now),))
            con.execute("DELETE FROM sessions WHERE token_hash = ?", (digest,))
            return False, False
        seen = _parse(row["last_seen"])
        if seen is not None and 0 <= (now - seen).total_seconds() < TOUCH_SECONDS:
            return True, False
        con.execute("UPDATE sessions SET last_seen = ?, expires_at = ? WHERE token_hash = ?",
                    (_iso(now), _iso(_session_end(created, now)), digest))
        con.execute("DELETE FROM sessions WHERE expires_at IS NULL OR expires_at <= ?", (_iso(now),))
    return True, True


def close_session(token: str | None) -> bool:
    if not token:
        return False
    with db.connect() as con:
        return con.execute("DELETE FROM sessions WHERE token_hash = ?", (_token_hash(token),)).rowcount > 0


def close_other_sessions(keep_token: str | None) -> int:
    """Cierra todas las sesiones menos la de `keep_token`. Devuelve cuántas ha cerrado."""
    with db.connect() as con:
        return con.execute("DELETE FROM sessions WHERE token_hash != ?",
                           (_token_hash(keep_token) if keep_token else "",)).rowcount


def close_all_sessions() -> int:
    with db.connect() as con:
        return con.execute("DELETE FROM sessions").rowcount


def list_sessions(current_token: str | None = None) -> list[dict]:
    """Sesiones abiertas, la más reciente primero, para enseñárselas al dueño:
    {"id" (para `close_session_id`), "created", "last_seen" (datetime UTC), "user_agent",
    "device" (texto corto), "current" (¿es la de este navegador?)}. Nunca el token ni su huella entera."""
    mine = _token_hash(current_token) if current_token else ""
    with db.connect() as con:
        rows = con.execute("SELECT token_hash, created_at, last_seen, user_agent FROM sessions"
                           " WHERE expires_at > ? ORDER BY last_seen DESC, created_at DESC",
                           (_iso(_now()),)).fetchall()
    return [{"id": r["token_hash"][:SESSION_ID_CHARS], "created": _parse(r["created_at"]),
             "last_seen": _parse(r["last_seen"]), "user_agent": r["user_agent"] or "",
             "device": device_label(r["user_agent"]), "current": r["token_hash"] == mine} for r in rows]


SESSION_ID_CHARS = 20


def close_session_id(session_id: str, keep_token: str | None = None) -> bool:
    """Cierra UNA sesión por el identificador que da `list_sessions`. No cierra la de `keep_token`
    (para esa está «Cerrar sesión»)."""
    session_id = str(session_id or "").lower()
    if len(session_id) != SESSION_ID_CHARS or any(ch not in "0123456789abcdef" for ch in session_id):
        return False
    with db.connect() as con:
        return con.execute("DELETE FROM sessions WHERE substr(token_hash, 1, ?) = ? AND token_hash != ?",
                           (SESSION_ID_CHARS, session_id, _token_hash(keep_token) if keep_token else "")).rowcount > 0


def device_label(user_agent) -> str:
    """'iPhone · Safari', 'Windows · Chrome'… a partir del User-Agent (solo para orientarse)."""
    ua = str(user_agent or "")
    low = ua.lower()
    system = next((name for mark, name in (
        ("iphone", "iPhone"), ("ipad", "iPad"), ("android", "Android"), ("windows", "Windows"),
        ("mac os", "Mac"), ("macintosh", "Mac"), ("cros", "ChromeOS"), ("linux", "Linux")) if mark in low), "")
    browser = next((name for mark, name in (
        ("edg/", "Edge"), ("edgios", "Edge"), ("opr/", "Opera"), ("firefox", "Firefox"), ("fxios", "Firefox"),
        ("crios", "Chrome"), ("chrome", "Chrome"), ("safari", "Safari")) if mark in low), "")
    if not system and not browser:
        return ua[:40] or "Navegador desconocido"
    return " · ".join(part for part in (system, browser) if part)


def count_sessions() -> int:
    """Sesiones abiertas (sin contar las caducadas)."""
    with db.connect() as con:
        return con.execute("SELECT COUNT(*) FROM sessions WHERE expires_at > ?", (_iso(_now()),)).fetchone()[0]


# ───────────────────────── cookie y redirección ─────────────────────────

def cookie_name(secure: bool) -> str:
    """Nombre de la cookie de sesión según cómo llega la petición (ver SECURE_COOKIE)."""
    return SECURE_COOKIE if secure else COOKIE


def device_cookie_name(secure: bool) -> str:
    return SECURE_DEVICE_COOKIE if secure else DEVICE_COOKIE


def current_token(request) -> str:
    """Token de la cookie de esta petición ('' si no hay)."""
    return request.cookies.get(cookie_name(is_https(request)), "") or ""


def require_https() -> bool:
    """¿Está puesto HUCHA_REQUIRE_HTTPS=1? Entonces solo /static se sirve por http sin cifrar."""
    return os.environ.get(ENV_REQUIRE_HTTPS, "").strip().lower() in ("1", "true", "si", "sí", "yes")


def host_name(scope_or_request) -> str:
    """Nombre (sin puerto, en minúsculas) con el que el navegador ha llamado a Hucha: el de
    `X-Forwarded-Host` si lo pone un proxy; si no, el de `Host`."""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    headers = {name: value.decode("latin-1") for name, value in scope.get("headers", [])
               if name in (b"host", b"x-forwarded-host")}
    host = (headers.get(b"x-forwarded-host") or headers.get(b"host") or "").split(",")[0].strip().lower()
    if host.startswith("["):
        return host[1:].split("]", 1)[0]
    return host.rsplit(":", 1)[0] if host.count(":") == 1 else host


def plain_http(scope_or_request) -> bool:
    """¿La petición viaja SIN cifrar por una red? (http y no es este mismo ordenador). Sirve
    para avisar al dueño antes de que escriba una contraseña o una clave."""
    if is_https(scope_or_request):
        return False
    name = host_name(scope_or_request)
    if name == "localhost" or name.endswith(".localhost"):
        return False
    address = _ip(name)
    return not (address is not None and address.is_loopback)


def is_https(scope_or_request) -> bool:
    """¿La petición llegó por https (directamente o a través de un proxy)?"""
    scope = getattr(scope_or_request, "scope", scope_or_request)
    if scope.get("scheme") == "https":
        return True
    nets = trusted_proxies()
    if nets:
        # Con un proxy de confianza declarado, «vino por https» solo se le cree a él: si no,
        # cualquiera podría escribir la cabecera a mano y saltarse HUCHA_REQUIRE_HTTPS.
        peer = _ip((scope.get("client") or ("", 0))[0] or "")
        if peer is None or not any(peer in net for net in nets):
            return False
    for name, value in scope.get("headers", []):
        if name == b"x-forwarded-proto":
            return value.decode("latin-1").split(",")[0].strip().lower() == "https"
    return False


def set_cookie(response, token: str, secure: bool) -> None:
    response.set_cookie(cookie_name(secure), token, max_age=SESSION_SECONDS, path="/", httponly=True,
                        samesite="lax", secure=bool(secure))


def cookie_header(token: str, secure: bool) -> str:
    """El mismo Set-Cookie que `set_cookie`, como texto (para el middleware)."""
    return (f"{cookie_name(secure)}={token}; HttpOnly; Max-Age={SESSION_SECONDS}; Path=/; SameSite=lax"
            + ("; Secure" if secure else ""))


def clear_cookie(response, secure: bool = False) -> None:
    """Borra la cookie de sesión de este navegador (la de http y, por https, también la `__Host-`)."""
    response.delete_cookie(COOKIE, path="/", httponly=True, samesite="lax")
    if secure:
        response.delete_cookie(SECURE_COOKIE, path="/", httponly=True, samesite="lax", secure=True)


def safe_next(value) -> str:
    """Destino tras entrar: solo una ruta relativa de esta misma web; si no, "/".

    Tiene que empezar por UNA barra y no llevar "//", barra invertida, esquema ni
    caracteres de control (un navegador podría leer `//evil`, `/\\evil` o
    `/<tab>/evil` como otra web)."""
    text = str(value or "")
    if not text.startswith("/") or len(text) > 2000:
        return "/"
    if "//" in text or "\\" in text or any(ord(ch) < 32 or ord(ch) == 127 for ch in text):
        return "/"
    try:
        parts = urlsplit(text)
    except ValueError:
        return "/"
    if parts.scheme or parts.netloc:
        return "/"
    if parts.path in (LOGIN_PATH, LOGOUT_PATH):
        return "/"
    return text


# ───────────────────────── línea de órdenes ─────────────────────────

def reset() -> int:
    """Borra la contraseña, las sesiones, los intentos y los dispositivos conocidos. Devuelve
    cuántas sesiones se han cerrado. Para crear otra contraseña hará falta un código nuevo
    (`new_setup_code`): sin él, quien llegue antes a /entrar no puede quedarse con Hucha."""
    db.init()
    with db.connect() as con:
        con.execute("UPDATE settings SET value = '' WHERE key = ?", (SETTING,))
        _put(con, SETUP_SETTING, "")
        _put(con, DEVICE_SETTING, "")
        _put(con, UNLOCK_SETTING, "")
        closed = con.execute("DELETE FROM sessions").rowcount
        con.execute("DELETE FROM login_attempts")
    _remove_setup_file()
    return closed


def _main(argv: list[str]) -> int:
    command = argv[0] if argv else ""
    if command == "reset" and len(argv) == 1:
        closed = reset()
        code = new_setup_code()
        print(f"Contraseña borrada y {closed} sesión(es) cerrada(s). "
              f"Abre Hucha, entra en {LOGIN_PATH} y crea una contraseña nueva con este código: {code}")
        print(f"(también queda en {setup_code_path()} hasta que lo uses)")
        return 0
    if command == "codigo" and len(argv) == 1:
        db.init()
        if has_password():
            print("Ya hay una contraseña creada: no hace falta ningún código. "
                  "Si la has olvidado, usa: python -m app.auth reset")
            return 0
        print(f"Código para crear la contraseña en {LOGIN_PATH}: {new_setup_code()}")
        print(f"(también queda en {setup_code_path()} hasta que lo uses)")
        return 0
    if command == "status" and len(argv) == 1:
        db.init()
        print("Contraseña: " + ("creada" if has_password() else "sin crear"))
        print(f"Sesiones abiertas: {count_sessions()}")
        return 0
    if command == "dispositivo" and len(argv) == 1:
        db.init()
        print(f"Código de desbloqueo: {new_unlock_code()}")
        print(f"Escríbelo en {LOGIN_PATH} junto a tu contraseña (aparece el campo cuando Hucha te hace esperar). "
              f"Vale {UNLOCK_SECONDS // 60} minutos y una sola vez; no sustituye a la contraseña.")
        return 0
    if command == "desbloquear" and len(argv) == 1:
        db.init()
        print(f"Intentos olvidados: {clear_attempts()}. Ya se puede volver a probar en {LOGIN_PATH}.")
        return 0
    print("Uso: python -m app.auth reset | codigo | status | dispositivo | desbloquear", file=sys.stderr)
    return 2


if __name__ == "__main__":
    sys.exit(_main(sys.argv[1:]))
