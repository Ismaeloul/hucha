"""Revisión de seguridad antes de publicar Hucha y de llevarla a un servidor casero.

Cada test cierra un hallazgo de la revisión (su identificador va en el nombre o en el
docstring). Todos los datos son inventados. Ver docs/GUIA_HUCHA.md, «Seguridad y despliegue».
"""
import ast
import re
from datetime import datetime, timedelta
from pathlib import Path

import pytest

from tests.conftest import TEST_PASSWORD, TEST_REPARTO, anonymous, ensure_password

ROOT = Path(__file__).resolve().parent.parent
FORM = {"content-type": "application/x-www-form-urlencoded"}


class Clock:
    def __init__(self):
        self.now = datetime(2026, 12, 20, 10, 0, 0)

    def __call__(self):
        return self.now

    def tick(self, seconds):
        self.now += timedelta(seconds=seconds)


@pytest.fixture()
def clock(monkeypatch):
    from app import auth
    c = Clock()
    monkeypatch.setattr(auth, "_now", c)
    return c


def _client(base_url="http://testserver"):
    from fastapi.testclient import TestClient
    from app.main import app
    return TestClient(app, base_url=base_url)


def _login(client, password=TEST_PASSWORD, **data):
    return client.post("/entrar", data={"password": password, **data}, follow_redirects=False)


def _cookies(response) -> str:
    return ", ".join(response.headers.get_list("set-cookie"))


# ───────────────────────── acceso-1 / despliegue-1: la cookie de sesión ─────────────────────────

def test_por_https_la_cookie_lleva_el_prefijo_host(demo_db):
    """Por https: `__Host-hucha_s` (Secure, Path=/, sin Domain). Una cookie `hucha_s` puesta por
    otra aplicación del mismo servidor o por una página http no vale."""
    from app import auth
    ensure_password()
    with _client("https://testserver") as c:
        anonymous(c)
        r = _login(c)
        assert r.status_code == 303
        cookies = _cookies(r)
        session = next(part for part in r.headers.get_list("set-cookie") if part.startswith("__Host-hucha_s="))
        low = session.lower()
        assert "secure" in low and "httponly" in low and "path=/" in low and "samesite=lax" in low
        assert "domain" not in low
        assert "__Host-hucha_d=" in cookies and "hucha_s=" not in cookies.replace("__Host-hucha_s=", "")
        token = re.match(r"__Host-hucha_s=([^;]+)", session).group(1)
        assert c.get("/ajustes", follow_redirects=False).status_code == 200
        assert r.headers.get("strict-transport-security", "") == "max-age=31536000"
    # El mismo token con el nombre de http no abre nada por https…
    with _client("https://testserver") as otro:
        anonymous(otro)
        otro.cookies.set(auth.COOKIE, token)
        assert otro.get("/ajustes", follow_redirects=False).status_code == 303
    # …ni el nombre de https por http.
    with _client() as plano:
        anonymous(plano)
        plano.cookies.set(auth.SECURE_COOKIE, token)
        assert plano.get("/ajustes", follow_redirects=False).status_code == 303
    assert auth.cookie_name(True) == "__Host-hucha_s" and auth.cookie_name(False) == "hucha_s"


def test_por_http_no_hay_hsts_y_salir_borra_la_cookie(anon_client):
    r = _login(anon_client)
    assert "strict-transport-security" not in r.headers
    assert "hucha_s=" in _cookies(r) and "__Host-" not in _cookies(r) and "secure" not in _cookies(r).lower()
    out = anon_client.post("/salir", follow_redirects=False)
    assert "hucha_s=" in _cookies(out)


def test_una_sesion_no_vive_mas_de_90_dias_aunque_se_use_cada_dia(anon_client, clock):
    """acceso-1: un token robado no se mantiene vivo para siempre usándolo."""
    from app import auth, db
    assert (auth.SESSION_DAYS, auth.SESSION_MAX_DAYS) == (30, 90)
    assert _login(anon_client).status_code == 303
    for _ in range(89):
        clock.tick(24 * 3600)
        assert anon_client.get("/ajustes", follow_redirects=False).status_code == 200
    with db.connect() as con:
        row = con.execute("SELECT created_at, expires_at FROM sessions").fetchone()
    created = datetime.fromisoformat(row["created_at"])
    assert datetime.fromisoformat(row["expires_at"]) == created + timedelta(days=90)     # nunca más allá
    clock.tick(24 * 3600 + 1)                                   # día 90: caducada, se use o no
    r = anon_client.get("/ajustes", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/entrar")
    assert auth.count_sessions() == 0


def test_lista_de_sesiones_y_cerrar_una(client):
    from app import auth
    otra = auth.create_session("Mozilla/5.0 (iPhone; CPU iPhone OS 19_0 like Mac OS X) Version/19.0 Mobile Safari/604.1")
    page = client.get("/ajustes").text
    assert page.count("data-sesion") == 2 and "iPhone · Safari" in page and "este navegador" in page
    assert otra not in page and auth._token_hash(otra) not in page          # ni el token ni su huella entera
    filas = auth.list_sessions(client.cookies.get(auth.COOKIE))
    ajena = next(s for s in filas if not s["current"])
    propia = next(s for s in filas if s["current"])
    assert f'action="/ajustes/seguridad/sesion/{ajena["id"]}"' in page
    assert f'action="/ajustes/seguridad/sesion/{propia["id"]}"' not in page
    # la propia no se cierra por aquí; un id inventado tampoco hace nada
    for sid in (propia["id"], "0" * 20, "zz", "%' OR 1=1 --"):
        r = client.post(f"/ajustes/seguridad/sesion/{sid}", follow_redirects=False)
        assert r.status_code in (303, 404) and auth.count_sessions() == 2
    r = client.post(f"/ajustes/seguridad/sesion/{ajena['id']}", follow_redirects=False)
    assert r.status_code == 303 and auth.count_sessions() == 1
    assert auth.check_session(otra) == (False, False)
    assert client.get("/ajustes").status_code == 200
    assert auth.device_label("Mozilla/5.0 (Windows NT 10.0) Chrome/140.0 Safari/537.36") == "Windows · Chrome"
    assert auth.device_label("") == "Navegador desconocido"


# ───────────────────────── secretos-2 / despliegue-2: http sin cifrar ─────────────────────────

def test_aviso_de_conexion_sin_cifrar(anon_client, empty_db):
    from app import auth, seed
    assert "no está cifrada" in anon_client.get("/entrar").text           # http://testserver: una red
    assert "no está cifrada" not in anon_client.get("/entrar", headers={"host": "localhost:8765"}).text
    assert "no está cifrada" not in anon_client.get("/entrar", headers={"host": "127.0.0.1:8765"}).text
    with _client("https://testserver") as c:
        anonymous(c)
        assert "no está cifrada" not in c.get("/entrar").text
    with _client() as dentro:
        page = dentro.get("/ajustes").text
        assert "Estás entrando por http, sin cifrar" in page and "viaja en claro" in page
        seed.clear_demo()                      # con datos de ejemplo no se enseñan los formularios de claves
        assert "viaja en claro" in dentro.get("/banco").text and "viaja en claro" in dentro.get("/swile").text
        assert "viaja en claro" not in dentro.get("/banco", headers={"x-forwarded-proto": "https"}).text
    assert auth.plain_http({"type": "http", "scheme": "http", "headers": [(b"host", b"[::1]:8000")]}) is False


def test_require_https_no_sirve_nada_por_http(anon_client, monkeypatch):
    """HUCHA_REQUIRE_HTTPS=1: ni la contraseña ni una sesión viajan por http."""
    from app import auth
    monkeypatch.setenv("HUCHA_REQUIRE_HTTPS", "1")
    assert anon_client.get("/entrar").status_code == 403
    r = _login(anon_client)
    assert r.status_code == 403 and "set-cookie" not in r.headers and "https" in r.text
    anon_client.cookies.set(auth.COOKIE, auth.create_session("x"))
    assert anon_client.get("/ajustes", follow_redirects=False).status_code == 403
    assert anon_client.get("/static/icon.svg").status_code == 200         # la comprobación de vida del contenedor
    with _client("https://testserver") as c:
        anonymous(c)
        assert c.get("/entrar").status_code == 200 and _login(c).status_code == 303
    # a través del proxy que termina el https
    assert anon_client.get("/entrar", headers={"x-forwarded-proto": "https"}).status_code == 200


# ───────────────────────── acceso-2 / despliegue-6: cuerpo de un POST sin sesión ─────────────────────────

def test_post_publico_troceado_no_se_salta_el_tope(anon_client):
    """Un envío «chunked» (sin Content-Length) de más de 16 kB a /entrar se corta con 413."""
    from app import auth, main

    def trozos(total):
        sent = 0
        yield b"password="
        while sent < total:
            yield b"x" * 4096
            sent += 4096

    r = anon_client.post("/entrar", content=trozos(main.MAX_PUBLIC_BODY * 4), headers=FORM)
    assert "content-length" not in {k.lower() for k in r.request.headers}      # de verdad sin Content-Length
    assert r.status_code == 413 and "set-cookie" not in r.headers
    assert auth.failures_summary()["fallos"] == 0                               # ni se llegó a mirar
    # con Content-Length grande, igual que antes
    assert anon_client.post("/entrar", content=b"password=" + b"x" * 20000, headers=FORM).status_code == 413
    # un formulario normal troceado y pequeño sigue entrando
    ok = anon_client.post("/entrar", content=iter([b"password=", TEST_PASSWORD.encode()]), headers=FORM,
                          follow_redirects=False)
    assert ok.status_code == 303 and "hucha_s=" in _cookies(ok)


def test_post_publico_solo_admite_formularios_normales(anon_client):
    """multipart (ficheros que Starlette vuelca al disco), JSON o sin tipo: 415 sin leer nada."""
    r = anon_client.post("/entrar", files={"f": ("grande.bin", b"0" * 4096)}, data={"password": TEST_PASSWORD})
    assert r.status_code == 415 and "set-cookie" not in r.headers
    assert anon_client.post("/entrar", json={"password": TEST_PASSWORD}).status_code == 415
    assert anon_client.post("/entrar", content=b"password=x").status_code == 415
    assert _login(anon_client).status_code == 303


# ───────────────────────── acceso-3 / despliegue-5: quién lo intenta ─────────────────────────

def _scope(peer, forwarded=None):
    headers = [(b"x-forwarded-for", forwarded.encode())] if forwarded is not None else []
    return {"type": "http", "client": (peer, 1234), "headers": headers}


def test_ip_del_cliente_detras_de_un_proxy_de_confianza(monkeypatch):
    from app import auth
    monkeypatch.delenv("HUCHA_TRUSTED_PROXIES", raising=False)
    # Sin proxies de confianza, X-Forwarded-For no cuenta: quien lo escriba no elige su identidad
    assert auth.client_ip(_scope("10.21.0.5", "203.0.113.9")) == "10.21.0.5"
    monkeypatch.setenv("HUCHA_TRUSTED_PROXIES", "10.21.0.0/16, 127.0.0.1, no-es-una-red, *")
    assert auth.client_ip(_scope("10.21.0.5", "203.0.113.9")) == "203.0.113.9"
    # lo que el cliente ponga delante no vale: manda lo último que añadió el proxy
    assert auth.client_ip(_scope("10.21.0.5", "1.2.3.4, 203.0.113.9")) == "203.0.113.9"
    assert auth.client_ip(_scope("10.21.0.5", "203.0.113.9, 10.21.0.7")) == "203.0.113.9"    # dos proxies
    assert auth.client_ip(_scope("10.21.0.5", "basura, 10.21.0.7")) == "10.21.0.5"
    assert auth.client_ip(_scope("10.21.0.5")) == "10.21.0.5"
    # una conexión directa (no viene del proxy) no puede usar la cabecera
    assert auth.client_ip(_scope("192.168.1.50", "203.0.113.9")) == "192.168.1.50"
    assert [str(n) for n in auth.trusted_proxies()] == ["10.21.0.0/16", "127.0.0.1/32"]       # '*' no se admite


def test_cada_cliente_tras_el_proxy_tiene_su_propio_freno(anon_client, monkeypatch):
    from app import auth
    monkeypatch.setenv("HUCHA_TRUSTED_PROXIES", "testclient-no-es-ip")       # nada de confianza
    for _ in range(auth.FREE_FAILURES):
        anon_client.post("/entrar", data={"password": "mala-mala-mala"}, headers={"x-forwarded-for": "198.51.100.7"})
    # Cambiar X-Forwarded-For no da otra identidad si el proxy no es de confianza
    r = anon_client.post("/entrar", data={"password": TEST_PASSWORD}, headers={"x-forwarded-for": "198.51.100.99"},
                         follow_redirects=False)
    assert r.status_code == 429


def test_codigo_de_desbloqueo_para_el_dueno(anon_client, clock):
    """acceso-3: con el freno puesto por los fallos de otro, el dueño entra desde un dispositivo
    nuevo con un código que solo se saca en la máquina. No sustituye a la contraseña."""
    from app import auth
    for _ in range(auth.FREE_FAILURES):
        assert _login(anon_client, "no-es-la-clave").status_code == 422
    bloqueado = _login(anon_client)
    assert bloqueado.status_code == 429 and "Código de desbloqueo" in bloqueado.text
    assert "python -m app.auth dispositivo" in bloqueado.text
    assert 'name="code"' not in anon_client.get("/entrar").text            # solo se ofrece al hacer esperar

    code = auth.new_unlock_code()
    assert re.fullmatch(r"[A-Z2-9]{5}-[A-Z2-9]{5}", code) and code not in auth._get(auth.UNLOCK_SETTING)
    assert _login(anon_client, code="AAAAA-AAAAA").status_code == 429     # un código inventado no desbloquea
    assert _login(anon_client, "no-es-la-clave", code=code).status_code == 422     # el código solo no entra
    ok = _login(anon_client, code=code.lower())
    assert ok.status_code == 303 and "hucha_s=" in _cookies(ok)
    assert auth.unlock_client(code) == ""                                 # un solo uso

    otro = auth.new_unlock_code()
    clock.tick(auth.UNLOCK_SECONDS + 1)
    assert auth.unlock_client(otro) == ""                                 # y caduca a los 30 minutos


def test_ordenes_dispositivo_y_desbloquear(empty_db, capsys):
    from app import auth
    ensure_password()
    for _ in range(auth.FREE_FAILURES + 1):
        auth.try_password("no-es-la-clave", "ip:203.0.113.5")
    assert auth.wait_seconds("ip:203.0.113.5") > 0
    assert auth._main(["dispositivo"]) == 0
    printed = capsys.readouterr().out
    code = re.search(r"[A-Z2-9]{5}-[A-Z2-9]{5}", printed).group(0)
    assert auth.unlock_client(code).startswith("c:")
    assert auth._main(["desbloquear"]) == 0 and auth.wait_seconds("ip:203.0.113.5") == 0
    assert auth._main(["reset"]) == 0 and auth.unlock_client(code) == ""  # reset también lo anula


def test_contrasena_minimo_10_y_no_de_las_corrientes(empty_db):
    from app import auth
    assert auth.MIN_LENGTH == 10
    for mala in ("123456", "corta", "1234567890", "0987654321", "qwertyuiop", "aaaaaaaaaaaa", "Password123",
                 "abcdefghij", "1212121212", "CONTRASEÑA123"):
        assert auth.password_problem(mala), mala
        with pytest.raises(ValueError):
            auth.set_password(mala)
    for buena in ("frase-inventada-7", "caballo grapa pila", "4821907356"):
        assert auth.password_problem(buena) == "", buena


def test_ajustes_ensena_los_intentos_fallidos(client, anon_client):
    assert "intentos fallidos" not in client.get("/ajustes").text and "intento fallido" not in client.get("/ajustes").text
    for _ in range(3):
        _login(anon_client, "no-es-la-clave")
    page = client.get("/ajustes").text
    assert "Ha habido 3 intentos fallidos de entrar en las últimas 24 horas" in page
    assert "alguien está probando contraseñas" in page


# ───────────────────────── acceso-4: nombre de máquina (DNS rebinding) ─────────────────────────

def test_un_nombre_de_maquina_desconocido_se_rechaza(anon_client, monkeypatch):
    for host in ("evil.example", "evil.example:8000", "hucha.attacker.test", "localhost.evil.example", ""):
        r = anon_client.get("/entrar", headers={"host": host})
        assert r.status_code == 400 and "HUCHA_ALLOWED_HOSTS" in r.text, host
        assert r.headers["x-frame-options"] == "DENY"                      # también con las cabeceras de seguridad
        assert anon_client.post("/entrar", data={"password": TEST_PASSWORD}, headers={"host": host}).status_code == 400
        assert anon_client.get("/static/icon.svg", headers={"host": host}).status_code == 400
    # detrás de un proxy, el nombre que cuenta es el que vio el proxy
    assert anon_client.get("/entrar", headers={"x-forwarded-host": "evil.example"}).status_code == 400
    for host in ("testserver", "localhost:8765", "127.0.0.1:8765", "192.168.1.20:4321", "[::1]:8000",
                 "umbrel.local:4321", "umbrel-2.local", "hucha.localhost"):
        assert anon_client.get("/entrar", headers={"host": host}).status_code == 200, host
    monkeypatch.setenv("HUCHA_ALLOWED_HOSTS", "hucha.example.org, *.ts.example")
    assert anon_client.get("/entrar", headers={"host": "hucha.example.org"}).status_code == 200
    assert anon_client.get("/entrar", headers={"host": "nas.ts.example:443"}).status_code == 200
    assert anon_client.get("/entrar", headers={"host": "testserver"}).status_code == 400       # ya no está en la lista
    assert anon_client.get("/entrar", headers={"host": "otra.example.org"}).status_code == 400


def test_nombres_admitidos(monkeypatch):
    from app import main
    monkeypatch.delenv("HUCHA_ALLOWED_HOSTS", raising=False)
    monkeypatch.delenv("HUCHA_PUBLIC_URL", raising=False)
    assert main.allowed_host("192.168.1.20") and main.allowed_host("::1") and main.allowed_host("umbrel.local")
    assert not main.allowed_host("testserver") and not main.allowed_host("evil.example") and not main.allowed_host("")
    assert not main.allowed_host("local") and not main.allowed_host("evil.example.local.attacker.test")
    monkeypatch.setenv("HUCHA_PUBLIC_URL", "https://hucha.example.org")
    assert main.allowed_host("hucha.example.org") and not main.allowed_host("example.org")
    monkeypatch.setenv("HUCHA_ALLOWED_HOSTS", "*")
    assert main.allowed_host("lo-que-sea.example")


def test_sin_openapi_ni_docs(client):
    for path in ("/openapi.json", "/docs", "/redoc"):
        assert client.get(path).status_code == 404, path


# ───────────────────────── despliegue-8: dirección pública y Psu-Ip-Address ─────────────────────────

def test_direccion_publica_para_la_vuelta_del_banco(client, monkeypatch):
    from app.routes import banco

    class Req:
        headers = {"host": "hucha-web-1:8000"}
        scope = {"type": "http", "scheme": "http", "headers": []}

    monkeypatch.delenv("HUCHA_PUBLIC_URL", raising=False)
    assert banco.derived_redirect_url(Req()) == "http://hucha-web-1:8000/banco/callback"
    monkeypatch.setenv("HUCHA_PUBLIC_URL", "https://hucha.example.org/")
    assert banco.derived_redirect_url(Req()) == "https://hucha.example.org/banco/callback"
    assert "https://hucha.example.org/banco/callback" in client.get("/banco").text
    monkeypatch.setenv("HUCHA_PUBLIC_URL", "https://hucha.example.org/ruta?x=1")     # no es solo una máquina: se ignora
    assert banco.derived_redirect_url(Req()).startswith("http://hucha-web-1")


def test_psu_ip_es_la_del_navegador_tras_el_proxy(monkeypatch):
    from app.routes import banco
    from starlette.requests import Request
    monkeypatch.setenv("HUCHA_TRUSTED_PROXIES", "10.21.0.0/16")
    request = Request({"type": "http", "method": "GET", "path": "/", "client": ("10.21.0.5", 5000),
                       "headers": [(b"x-forwarded-for", b"203.0.113.9"), (b"user-agent", b"Navegador")]})
    assert banco._psu_headers(request, None) == {"Psu-Ip-Address": "203.0.113.9", "Psu-User-Agent": "Navegador"}


# ───────────────────────── despliegue-3: zona horaria ─────────────────────────

def test_zona_horaria_avisa_cuando_el_servidor_va_en_utc(client, monkeypatch):
    import time
    from app import zona
    monkeypatch.delenv("HUCHA_TZ", raising=False)
    monkeypatch.delenv("TZ", raising=False)
    assert zona.problem() == ""                                  # el ordenador del dueño: la hora del sistema
    # un contenedor sin zona: UTC
    monkeypatch.setattr(zona, "_windows", lambda: False)
    monkeypatch.setattr(zona, "_offset_local", lambda moment: timedelta(0))
    monkeypatch.setattr(time, "tzname", ("UTC", "UTC"))
    assert "HUCHA_TZ" in zona.problem() and "UTC" in zona.problem()
    assert "está en hora UTC" in client.get("/ajustes").text
    # se pide una zona y el sistema no la aplica (falta tzdata) o no existe
    monkeypatch.setenv("HUCHA_TZ", "Europe/Paris")
    assert zona.name() == "Europe/Paris" and zona.problem(datetime(2026, 7, 1, 12, 0)) != ""
    monkeypatch.setenv("HUCHA_TZ", "Marte/Olympus")
    assert "no encuentra la zona" in zona.problem()
    zona.announce()                                              # nunca lanza


def test_zona_horaria_que_cuadra_no_avisa(monkeypatch):
    from app import zona
    zoneinfo = pytest.importorskip("zoneinfo")
    try:
        paris = zoneinfo.ZoneInfo("Europe/Paris")
    except Exception:
        pytest.skip("este sistema no tiene los datos de zonas horarias")
    monkeypatch.setenv("HUCHA_TZ", "Europe/Paris")
    monkeypatch.setattr(zona, "_offset_local", lambda moment: moment.replace(tzinfo=paris).utcoffset())
    assert zona.problem(datetime(2026, 7, 1, 0, 30)) == "" and zona.problem(datetime(2026, 12, 31, 23, 30)) == ""


# ───────────────────────── secretos-1/4/5/6, despliegue-4: lo que no debe salir ─────────────────────────

def _lines(name):
    return [l.strip() for l in (ROOT / name).read_text(encoding="utf-8").splitlines()
            if l.strip() and not l.strip().startswith("#")]


def test_dockerignore_es_una_lista_blanca():
    """Sin esto, un `COPY . .` desde la carpeta de trabajo metería data/ (base real, clave del
    banco, sesión de Swile, copias) en una imagen pública."""
    lines = _lines(".dockerignore")
    assert lines[0] == "*"                                       # todo fuera…
    allowed = [l for l in lines if l.startswith("!")]
    assert sorted(allowed) == ["!app/", "!requirements.txt"]     # …menos el código y sus dependencias
    for never in ("**/*.db", "**/*.db-*", "**/*.pem", "**/swile-sesion.json*", "**/codigo-inicial.txt",
                  "**/copias/", "**/.env", "**/__pycache__/"):
        assert never in lines, never
    assert lines.index("**/*.pem") > lines.index("!app/")        # las exclusiones van después de lo permitido
    # nada privado vive dentro de lo que sí entra
    privados = [p for p in (ROOT / "app").rglob("*")
                if p.suffix in (".db", ".pem", ".key") or p.name in ("swile-sesion.json", "codigo-inicial.txt")]
    assert privados == []


def test_gitignore_cubre_lo_que_hucha_escribe_junto_a_la_base():
    lines = _lines(".gitignore")
    for pattern in ("data/", "*.pem", "*.key", "*.db", "*.db-*", "*.db.*", "copias/", "codigo-inicial.txt",
                    "swile-sesion.json", ".env", ".claude/", "*.zip"):
        assert pattern in lines, pattern


def test_dependencias_con_version_exacta_y_sin_pytest_en_la_imagen():
    lines = _lines("requirements.txt")
    assert lines and all(re.fullmatch(r"[A-Za-z0-9_.\-]+(\[[a-z,]+\])?==[0-9][0-9A-Za-z.]*", l) for l in lines), lines
    names = {re.split(r"[\[=]", l)[0].lower() for l in lines}
    assert "pytest" not in names and {"fastapi", "starlette", "uvicorn", "python-multipart"} <= names
    assert any(l.startswith("pytest==") for l in _lines("requirements-dev.txt"))


# ───────────────────────── secretos-3: el presupuesto de nadie en el código ─────────────────────────

def _source_defaults() -> dict:
    tree = ast.parse((ROOT / "app" / "db.py").read_text(encoding="utf-8"))
    for node in tree.body:
        if isinstance(node, ast.Assign) and getattr(node.targets[0], "id", "") == "DEFAULT_SETTINGS":
            return ast.literal_eval(node.value)
    raise AssertionError("no encuentro DEFAULT_SETTINGS en app/db.py")


def test_los_ajustes_de_fabrica_no_llevan_ningun_reparto():
    """app/db.py es público: el reparto nace a 0 (día de cobro 1) y cada dueño pone el suyo."""
    defaults = _source_defaults()
    for key in TEST_REPARTO:
        assert defaults[key] == ("1" if key == "payday" else "0"), key
    assert defaults["salary_match"] == "" and defaults["anthropic_api_key"] == "" and defaults["eb_app_id"] == ""
    # y ninguna otra cifra de dinero escondida en un ajuste de fábrica
    assert [k for k, v in defaults.items() if k.endswith("_cents") and v != "0"] == []


def test_hucha_recien_instalada_funciona_sin_reparto(sin_reparto, empty_db):
    from app import consejo, db, repo, seed
    from datetime import date
    assert {k: repo.get_setting(k) for k in db.REPARTO_SETTINGS} == {
        "salary_cents": "0", "mom_cents": "0", "savings_cents": "0", "revolut_weekly_cents": "0",
        "swile_monthly_cents": "0", "payday": "1"}
    assert repo.account("swile")["monthly_allowance_cents"] is None
    with _client() as c:
        seed.clear_demo()
        repo.set_balance("boursobank", 50000)                # con todo a cero Inicio solo enseña «Empieza por tus saldos»
        for path in ("/", "/ahorro", "/resumen", "/ajustes", "/ajustes/reparto", "/asistente", "/suscripciones",
                     "/movimientos", "/categorias"):
            assert c.get(path).status_code == 200, path
        assert "Todavía no has puesto tu reparto mensual" in c.get("/").text
        r = c.post("/ajustes/reparto", data={"salary": "1800", "payday": "5", "mom": "0", "savings": "300",
                                             "revolut_weekly": "40", "swile_monthly": "0"}, follow_redirects=False)
        assert r.status_code == 303 and repo.get_cents("salary_cents") == 180000
        assert "Todavía no has puesto tu reparto mensual" not in c.get("/").text
    assert consejo.situacion(date.today()) and consejo.propuesta_reparto(date.today())["se_puede_proponer"] is False


def test_los_datos_de_ejemplo_traen_un_reparto_inventado_y_se_lo_llevan(sin_reparto, db_path):
    from app import db, repo, seed
    seed.load_demo()
    assert {k: repo.get_int(k) for k in db.REPARTO_SETTINGS} == seed.DEMO_REPARTO
    assert repo.account("swile")["monthly_allowance_cents"] == seed.DEMO_REPARTO["swile_monthly_cents"]
    assert any(t["description"] == "Nómina" and t["amount_cents"] == seed.DEMO_REPARTO["salary_cents"]
               for t in repo.transactions())
    repo.set_cents("savings_cents", 12300)                       # una cifra que ya es del dueño
    seed.clear_demo()
    assert repo.get_cents("savings_cents") == 12300              # lo suyo se queda
    assert (repo.get_cents("salary_cents"), repo.get_cents("mom_cents"), repo.get_int("payday")) == (0, 0, 1)
    assert repo.account("swile")["monthly_allowance_cents"] is None


def test_un_reparto_propio_no_lo_pisa_el_ejemplo(empty_db):
    from app import repo, seed
    antes = {k: repo.get_setting(k) for k in TEST_REPARTO}
    seed.load_demo()
    assert {k: repo.get_setting(k) for k in TEST_REPARTO} == antes == TEST_REPARTO
    seed.clear_demo()
    assert {k: repo.get_setting(k) for k in TEST_REPARTO} == TEST_REPARTO


# ───────────────────────── despliegue-5: cómo se arranca ─────────────────────────

def test_python_m_app_arranca_sin_creerse_cabeceras_de_proxy(monkeypatch):
    """uvicorn, por defecto, se cree X-Forwarded-For de cualquier conexión local y cambia la
    dirección del cliente antes de que Hucha la vea: `python -m app` lo apaga."""
    import uvicorn
    from app import __main__ as arranque
    for name in ("HUCHA_HOST", "HUCHA_PORT", "HUCHA_ACCESS_LOG"):
        monkeypatch.delenv(name, raising=False)
    assert arranque.options() == {"host": "127.0.0.1", "port": 8765, "proxy_headers": False, "access_log": False,
                                  "server_header": False, "workers": 1}
    monkeypatch.setenv("HUCHA_HOST", "0.0.0.0")
    monkeypatch.setenv("HUCHA_PORT", "8000")
    monkeypatch.setenv("HUCHA_ACCESS_LOG", "1")
    assert (arranque.options()["host"], arranque.options()["port"], arranque.options()["access_log"]) == ("0.0.0.0", 8000, True)
    monkeypatch.setenv("HUCHA_PORT", "no-es-un-puerto")
    assert arranque.options()["port"] == 8765
    calls = []
    monkeypatch.setattr(uvicorn, "run", lambda target, **kw: calls.append((target, kw)))
    arranque.main()
    assert calls[0][0] == "app.main:app" and calls[0][1]["proxy_headers"] is False


def test_el_https_de_la_cabecera_solo_se_le_cree_al_proxy_de_confianza(monkeypatch):
    from app import auth

    def scope(peer):
        return {"type": "http", "scheme": "http", "client": (peer, 1234),
                "headers": [(b"x-forwarded-proto", b"https")]}
    monkeypatch.delenv(auth.ENV_TRUSTED_PROXIES, raising=False)
    assert auth.is_https(scope("192.168.1.50"))                 # sin proxy declarado: como antes
    monkeypatch.setenv(auth.ENV_TRUSTED_PROXIES, "10.21.0.0/16")
    assert auth.is_https(scope("10.21.0.7"))                    # lo dice el proxy
    assert not auth.is_https(scope("192.168.1.50"))             # lo dice cualquiera: no vale


def test_el_proxy_de_confianza_se_puede_dar_por_nombre(monkeypatch):
    import socket
    from app import auth
    auth._PROXY_NAMES.clear()
    monkeypatch.setattr(socket, "getaddrinfo", lambda name, port, *a, **k: (
        [(socket.AF_INET, 0, 0, "", ("10.21.0.9", 0))] if name == "app_proxy" else (_ for _ in ()).throw(OSError())))
    monkeypatch.setenv(auth.ENV_TRUSTED_PROXIES, "dns:app_proxy, dns:no-existe, otro-nombre, *")
    scope = {"type": "http", "scheme": "http", "client": ("10.21.0.9", 1), "headers": [
        (b"x-forwarded-for", b"100.64.0.5"), (b"x-forwarded-proto", b"https")]}
    assert auth.client_ip(scope) == "100.64.0.5" and auth.is_https(scope)
    otro = dict(scope, client=("10.21.0.44", 1))                 # otra app de la misma red de contenedores
    assert auth.client_ip(otro) == "10.21.0.44" and not auth.is_https(otro)
    auth._PROXY_NAMES.clear()
