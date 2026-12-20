"""Configuración común de los tests: base de datos temporal y sin salir a la red.

Uso en un test de una pantalla:

    def test_mi_pantalla(client):
        r = client.get("/ahorro")
        assert r.status_code == 200

`client` arranca la app sobre una base de datos nueva con los datos de ejemplo
cargados. `empty_db` da una base con cuentas y categorías pero sin datos.

ACCESO: la app exige contraseña, pero en los tests CUALQUIER TestClient entra ya
identificado sin hacer nada (fixture automática `_auto_login`: justo antes de su
primera petición se crea la contraseña de pruebas `TEST_PASSWORD` si falta y una
sesión real, y se le pone la cookie). Vale para `client` y para los clientes que
cree cada test por su cuenta. Para probar la app SIN sesión:

    def test_x(anon_client): ...     # contraseña creada, sin cookie
    def test_y(fresh_client): ...    # nadie ha creado la contraseña todavía (para crearla por
                                     # la web hace falta el código: `setup_code()`)
    c = TestClient(app); anonymous(c)   # o a mano, antes de la primera petición

No existe (ni debe existir) ningún interruptor que apague el acceso.

NINGÚN test puede tocar data/hucha.db: al importar este fichero HUCHA_DB ya
apunta a un fichero temporal, y además cada test recibe el suyo (fixture
automática `_isolated_db`), use o no las fixtures de abajo.
"""
import atexit
import ipaddress
import os
import shutil
import socket
import sqlite3
import sys
import tempfile
from pathlib import Path

import pytest

ROOT = Path(__file__).resolve().parent.parent
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

os.environ["HUCHA_OFFLINE"] = "1"      # los tipos de cambio nunca salen a la red en los tests
os.environ["HUCHA_DEV"] = "1"          # /dev/ui (catálogo de interfaz) solo existe con esto; los tests lo usan
os.environ["HUCHA_ALLOWED_HOSTS"] = "testserver"   # el nombre con el que llama TestClient (app.main.allowed_host)

TEST_PASSWORD = "clave-de-pruebas"

# Reparto mensual de las pruebas: cifras INVENTADAS. La app arranca sin reparto (todo a 0, día 1:
# cada dueño pone el suyo); casi todas las pruebas necesitan uno, así que cada base de datos de
# test nace con este. Para probar la app tal como se instala, pide la fixture `sin_reparto`.
TEST_REPARTO = {"salary_cents": "180000", "mom_cents": "15000", "savings_cents": "60000",
                "revolut_weekly_cents": "4000", "swile_monthly_cents": "20000", "payday": "28"}
_password_hash = None                  # scrypt tarda: se calcula una vez por sesión de pytest

# Red de seguridad para el código que se ejecute fuera de un test (al importar un módulo, p. ej.)
_FALLBACK_DIR = tempfile.mkdtemp(prefix="hucha-tests-")
os.environ["HUCHA_DB"] = str(Path(_FALLBACK_DIR) / "hucha-fuera-de-test.db")
atexit.register(shutil.rmtree, _FALLBACK_DIR, True)


def _fresh_rates(path: Path) -> None:
    """Marca los tipos de cambio como recién descargados (la app no intentará refrescarlos)."""
    from datetime import datetime
    con = sqlite3.connect(path)
    con.execute("UPDATE fx_rates SET fetched_at = ?", (datetime.now().replace(microsecond=0).isoformat(),))
    con.commit()
    con.close()


def app_routes(app) -> list[tuple[str, set[str]]]:
    """Todas las rutas de la app como (ruta, métodos), entrando en los routers incluidos.
    Los montajes (/static) salen con métodos vacíos."""
    found = []

    def walk(routes):
        for route in routes:
            inner = getattr(route, "original_router", None)
            if inner is not None:
                walk(inner.routes)
            elif getattr(route, "path", None) is not None:
                found.append((route.path, set(getattr(route, "methods", None) or ())))
            else:
                raise AssertionError(f"ruta de un tipo desconocido: {route!r}")

    walk(app.routes)
    return found


def ensure_password() -> None:
    """Crea el esquema si falta y, si nadie ha creado contraseña, pone TEST_PASSWORD."""
    global _password_hash
    from app import auth, db
    db.init()
    if auth.has_password():
        return
    if _password_hash is None:
        _password_hash = auth.hash_password(TEST_PASSWORD)
    with db.connect() as con:
        con.execute("UPDATE settings SET value = ? WHERE key = ?", (_password_hash, auth.SETTING))


def setup_code() -> str:
    """El código de un solo uso para crear la contraseña, leído de donde lo lee el dueño:
    el fichero `codigo-inicial.txt` que Hucha deja junto a la base de datos."""
    from app import auth
    return auth.setup_code_path().read_text(encoding="utf-8").split()[0]


def login(client) -> str:
    """Identifica a un TestClient: sesión real en la base del test y su cookie. Devuelve el token."""
    from app import auth
    ensure_password()
    token = auth.create_session("pytest")
    client.cookies.set(auth.COOKIE, token)
    client.hucha_logged = True
    return token


def anonymous(client):
    """Marca un TestClient para que NO se identifique solo. Llamar antes de su primera petición."""
    client.hucha_anonymous = True
    return client


# ───────── sin red: ningún test abre una conexión hacia fuera de este ordenador ─────────
# HUCHA_OFFLINE apaga las descargas de la app, pero un test puede quitarlo (el Claude de
# mentira lo hace). Esto es el cerrojo de verdad: cualquier intento de conectar con algo que
# no sea este mismo ordenador falla al momento y queda apuntado en NETWORK_ATTEMPTS.
NETWORK_ATTEMPTS: list[str] = []
_real_connect = socket.socket.connect
_real_getaddrinfo = socket.getaddrinfo


def _is_local(host) -> bool:
    if isinstance(host, bytes):
        host = host.decode("ascii", "replace")
    if host in (None, "", "localhost", "testserver"):
        return True
    try:
        return ipaddress.ip_address(str(host).split("%")[0]).is_loopback
    except ValueError:
        return False


def _guarded_connect(self, address, *args, **kwargs):
    if isinstance(address, tuple) and address and not _is_local(address[0]):
        NETWORK_ATTEMPTS.append(str(address[0]))
        raise OSError(f"los tests no salen a la red (intento de conectar con {address[0]})")
    return _real_connect(self, address, *args, **kwargs)


def _guarded_getaddrinfo(host, *args, **kwargs):
    if not _is_local(host):
        NETWORK_ATTEMPTS.append(str(host))
        raise socket.gaierror(f"los tests no salen a la red (intento de resolver {host})")
    return _real_getaddrinfo(host, *args, **kwargs)


socket.socket.connect = _guarded_connect
socket.getaddrinfo = _guarded_getaddrinfo


@pytest.fixture(autouse=True)
def _no_network():
    """Si un test (o un hilo que arrancó) ha intentado salir a la red, falla y dice adónde."""
    before = len(NETWORK_ATTEMPTS)
    yield
    assert NETWORK_ATTEMPTS[before:] == [], f"este test ha intentado salir a la red: {NETWORK_ATTEMPTS[before:]}"


@pytest.fixture(autouse=True)
def _auto_login(monkeypatch):
    """Todos los TestClient entran identificados: ver la cabecera de este fichero."""
    from starlette.testclient import TestClient
    original = TestClient.request

    def request(self, method, url, **kwargs):
        if not getattr(self, "hucha_anonymous", False) and not getattr(self, "hucha_logged", False):
            login(self)
        return original(self, method, url, **kwargs)

    monkeypatch.setattr(TestClient, "request", request)


@pytest.fixture(autouse=True)
def _isolated_db(tmp_path, monkeypatch):
    """Todos los tests, sin pedirlo: HUCHA_DB apunta a un fichero temporal propio y vacío."""
    from app import db
    path = tmp_path / "hucha-test.db"
    monkeypatch.setenv("HUCHA_DB", str(path))
    monkeypatch.setenv("HUCHA_OFFLINE", "1")
    for key, value in TEST_REPARTO.items():
        monkeypatch.setitem(db.DEFAULT_SETTINGS, key, value)
    return path


@pytest.fixture()
def sin_reparto(_isolated_db, monkeypatch):
    """La app tal como se instala: sin reparto (los ajustes de fábrica de app/db.py). Pídela
    ANTES que `empty_db` / `client` en los argumentos del test."""
    from app import db
    for key in TEST_REPARTO:
        monkeypatch.setitem(db.DEFAULT_SETTINGS, key, "1" if key == "payday" else "0")
    return _isolated_db


@pytest.fixture()
def db_path(_isolated_db):
    """Ruta de la base de datos temporal del test (aún sin crear)."""
    return _isolated_db


@pytest.fixture()
def empty_db(db_path):
    """Esquema creado, cuentas y categorías listas, sin movimientos ni datos de ejemplo."""
    from app import db, seed
    db.init()
    seed.ensure_accounts()
    return db_path


@pytest.fixture()
def demo_db(db_path):
    """Base de datos con los datos de ejemplo cargados."""
    from app import seed
    seed.load_demo()
    _fresh_rates(db_path)
    return db_path


@pytest.fixture()
def client(demo_db):
    """Cliente HTTP contra la app con los datos de ejemplo. Ya identificado (sesión abierta)."""
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        login(c)
        yield c


@pytest.fixture()
def anon_client(demo_db):
    """Cliente SIN sesión; la contraseña (TEST_PASSWORD) ya está creada. Datos de ejemplo cargados."""
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        ensure_password()
        yield anonymous(c)


@pytest.fixture()
def fresh_client(demo_db):
    """Cliente SIN sesión en una Hucha recién instalada: nadie ha creado la contraseña todavía."""
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        yield anonymous(c)
