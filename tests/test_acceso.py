"""Acceso: crear la contraseña, entrar, salir, el freno a los intentos y la barrera de todas las rutas."""
import hashlib
import os
import re
import sqlite3
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from urllib.parse import parse_qs, quote, urlsplit

import pytest

from tests.conftest import TEST_PASSWORD, anonymous, app_routes, setup_code

IP = "ip:testclient"       # así ve app.auth al TestClient mientras no tiene la cookie de dispositivo

ROOT = Path(__file__).resolve().parent.parent


class Clock:
    """Reloj de mentira para app.auth: `clock.tick(segundos)` lo adelanta."""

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


def _login(client, password=TEST_PASSWORD, **data):
    return client.post("/entrar", data={"password": password, **data}, follow_redirects=False)


def _set_cookie(response) -> str:
    return response.headers.get("set-cookie", "")


# ───────────────────────── crear la contraseña ─────────────────────────

def test_first_visit_offers_to_create_the_password(fresh_client):
    r = fresh_client.get("/", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/entrar"
    page = fresh_client.get("/entrar")
    assert page.status_code == 200
    assert "Crea tu contraseña" in page.text and 'name="repeat"' in page.text
    assert "python -m app.auth reset" in page.text and "No hay recuperación por correo" in page.text
    assert 'data-chrome="none"' in page.text and "data-native" in page.text


def test_create_password_validation(fresh_client):
    from app import auth
    cases = [({"password": "12345", "repeat": "12345"}, "al menos 10"),
             ({"password": "x" * 201, "repeat": "x" * 201}, "no puede pasar de 200"),
             ({"password": "frase-inventada-7", "repeat": "frase-inventada-8"}, "no coinciden"),
             ({}, "al menos 10")]
    for data, message in cases:
        r = fresh_client.post("/entrar", data={**data, "code": setup_code()})
        assert r.status_code == 422 and message in r.text and 'role="alert"' in r.text
        assert "set-cookie" not in r.headers
        assert not auth.has_password()


def test_create_password_logs_in_and_then_entrar_is_the_login_form(fresh_client):
    from app import auth, db
    code_file = auth.setup_code_path()
    r = fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "next": "/ahorro",
                                           "code": setup_code()}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/ahorro"
    assert not code_file.exists()                                  # el código era de un solo uso
    assert "hucha_s=" in _set_cookie(r)
    assert fresh_client.get("/ahorro").status_code == 200          # la cookie ya vale
    with db.connect() as con:
        stored = con.execute("SELECT value FROM settings WHERE key = 'auth_password_hash'").fetchone()[0]
    assert stored.startswith("scrypt$16384$8$1$") and "frase-inventada-7" not in stored
    assert auth.verify_password("frase-inventada-7", stored) and not auth.verify_password("frase-inventada-7x", stored)

    from fastapi.testclient import TestClient
    other = anonymous(TestClient(fresh_client.app))
    page = other.get("/entrar")
    assert "Entra en Hucha" in page.text and "Crea tu contraseña" not in page.text and 'name="repeat"' not in page.text
    # ya no se puede «crear» otra por encima: el POST es un intento de entrada normal
    r = other.post("/entrar", data={"password": "otra-distinta", "repeat": "otra-distinta"}, follow_redirects=False)
    assert r.status_code == 422 and "set-cookie" not in r.headers
    assert auth.verify_password("frase-inventada-7", auth._stored_hash())


def test_hashes_are_salted_and_self_describing():
    from app import auth
    a, b = auth.hash_password("frase-inventada-7"), auth.hash_password("frase-inventada-7")
    assert a != b and a.count("$") == 5
    assert auth.verify_password("frase-inventada-7", a) and auth.verify_password("frase-inventada-7", b)
    for broken in ["", "scrypt$", "md5$1$1$1$aa$bb", "scrypt$16384$8$1$$", "scrypt$x$8$1$aaaa$bbbb", "a$b$c$d$e$f"]:
        assert auth.verify_password("frase-inventada-7", broken) is False


# ───────────────────────── entrar ─────────────────────────

def test_wrong_and_right_password(anon_client):
    page = anon_client.get("/entrar")
    assert "Entra en Hucha" in page.text and "Crea tu contraseña" not in page.text
    bad = _login(anon_client, "no-es-esta")
    assert bad.status_code == 422 and "Contraseña incorrecta" in bad.text and "set-cookie" not in bad.headers
    assert "no-es-esta" not in bad.text                       # lo escrito no vuelve en el HTML
    assert anon_client.get("/", follow_redirects=False).status_code == 303
    ok = _login(anon_client)
    assert ok.status_code == 303 and ok.headers["location"] == "/"
    assert anon_client.get("/", follow_redirects=False).status_code == 200


def test_cookie_flags(anon_client):
    from app import auth, db
    r = _login(anon_client)
    cookie = _set_cookie(r)
    low = cookie.lower()
    token = re.match(r"hucha_s=([^;]+)", cookie).group(1)
    assert "httponly" in low and "samesite=lax" in low and "path=/" in low
    assert f"max-age={30 * 24 * 3600}" in low
    assert "secure" not in low                                 # http: sin Secure (si no, el navegador no la devolvería)
    assert len(token) >= 43
    with db.connect() as con:
        rows = [r["token_hash"] for r in con.execute("SELECT token_hash FROM sessions")]
    assert rows == [hashlib.sha256(token.encode()).hexdigest()]          # solo se guarda la huella
    assert token not in Path(os.environ["HUCHA_DB"]).read_bytes().decode("latin-1")

    from fastapi.testclient import TestClient
    for kwargs in [{"headers": {"X-Forwarded-Proto": "https"}}, {}]:
        base = "http://testserver" if kwargs else "https://testserver"
        c = anonymous(TestClient(anon_client.app, base_url=base))
        low = _set_cookie(_login(c, **{})).lower() if not kwargs else \
            _set_cookie(c.post("/entrar", data={"password": TEST_PASSWORD}, follow_redirects=False, **kwargs)).lower()
        assert "; secure" in low and "httponly" in low, base
    assert auth.count_sessions() == 3


def test_authenticated_entrar_redirects(client):
    r = client.get("/entrar", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/"
    r = client.get("/entrar", params={"next": "/resumen?x=1"}, follow_redirects=False)
    assert r.headers["location"] == "/resumen?x=1"


# ───────────────────────── freno ─────────────────────────

def test_throttle_timing(anon_client, clock):
    from app import auth
    for i in range(4):
        r = _login(anon_client, "mala")
        assert r.status_code == 422 and "Espera" not in r.text, i
    fifth = _login(anon_client, "mala")
    assert fifth.status_code == 422 and "Espera 30 segundos" in fifth.text
    assert auth.wait_seconds(IP) == 30

    # durante la espera ni la buena entra, y probar no alarga la espera
    clock.tick(10)
    blocked = _login(anon_client)
    assert blocked.status_code == 429 and "Espera 20 segundos" in blocked.text and "set-cookie" not in blocked.headers
    for _ in range(5):
        assert _login(anon_client, "mala").status_code == 429
    assert auth.wait_seconds(IP) == 20
    clock.tick(19)
    assert _login(anon_client).status_code == 429 and auth.wait_seconds(IP) == 1

    # pasada la espera se puede probar; cada fallo más dobla: 60, 120, 240, 480, 900 (tope), 900...
    for expected in (60, 120, 240, 480, 900, 900, 900):
        clock.tick(auth.wait_seconds(IP))
        assert auth.wait_seconds(IP) == 0
        r = _login(anon_client, "mala")
        assert r.status_code == 422
        assert auth.wait_seconds(IP) == expected
    assert "Espera 15 minutos" in r.text

    # el tope son 15 minutos: nadie deja fuera al dueño para siempre
    clock.tick(899)
    assert _login(anon_client).status_code == 429
    clock.tick(1)
    ok = _login(anon_client)
    assert ok.status_code == 303 and "hucha_s=" in _set_cookie(ok)

    # un acierto pone el contador a cero
    assert auth.wait_seconds(IP) == 0
    other = anonymous(type(anon_client)(anon_client.app))
    for i in range(4):
        assert "Espera" not in _login(other, "mala").text
    assert auth.wait_seconds(IP) == 0


def test_throttle_survives_restart_and_blocked_attempts_cost_nothing(anon_client, clock, monkeypatch):
    from app import auth
    for _ in range(5):
        _login(anon_client, "mala")
    con = sqlite3.connect(os.environ["HUCHA_DB"])
    assert con.execute("SELECT COUNT(*) FROM login_attempts WHERE ok = 0").fetchone()[0] == 5    # está en la base
    con.close()
    calls = []
    real = auth._scrypt
    monkeypatch.setattr(auth, "_scrypt", lambda *a, **k: calls.append(1) or real(*a, **k))
    # bloqueado: se contesta sin hacer el cálculo caro (si no, cualquiera sin contraseña podría
    # tener ocupado el ordenador a base de intentos) y sin apuntar nada más en la base
    assert _login(anon_client).status_code == 429 and calls == []
    assert _login(anon_client, "x" * 5000).status_code == 429 and calls == []
    con = sqlite3.connect(os.environ["HUCHA_DB"])
    assert con.execute("SELECT COUNT(*) FROM login_attempts").fetchone()[0] == 5
    con.close()


# ───────────────────────── código de instalación ─────────────────────────

def test_crear_la_contrasena_exige_el_codigo(fresh_client):
    """Quien llegue antes que el dueño a una Hucha sin contraseña no puede quedársela."""
    from app import auth
    page = fresh_client.get("/entrar").text
    code = setup_code()
    assert 'name="code"' in page and code not in page                 # se pide, nunca se enseña
    assert re.fullmatch(r"[A-Z0-9]{5}-[A-Z0-9]{5}", code)
    for wrong in ("", "AAAAA-AAAAA", code[:-1]):
        r = fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "code": wrong},
                              follow_redirects=False)
        assert r.status_code == 422 and "codigo-inicial.txt" in r.text and "set-cookie" not in r.headers
        assert not auth.has_password() and code not in r.text
    r = fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "code": f" {code.lower()} "},
                          follow_redirects=False)
    assert r.status_code == 303 and auth.has_password()                # mayúsculas y espacios dan igual
    with sqlite3.connect(os.environ["HUCHA_DB"]) as con:
        stored = dict(con.execute("SELECT key, value FROM settings WHERE key LIKE 'auth_%'"))
    assert code not in "".join(stored.values()) and stored.get("auth_setup_code", "") == ""


def test_el_codigo_tambien_tiene_freno(fresh_client, clock):
    from app import auth
    code = setup_code()
    for _ in range(5):
        fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "code": "AAAAA-AAAAA"})
    r = fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "code": code},
                          follow_redirects=False)
    assert r.status_code == 429 and not auth.has_password()            # ni el bueno, durante la espera
    clock.tick(31)
    r = fresh_client.post("/entrar", data={"password": "frase-inventada-7", "repeat": "frase-inventada-7", "code": code},
                          follow_redirects=False)
    assert r.status_code == 303 and auth.has_password()


def test_reset_da_un_codigo_nuevo(empty_db):
    from app import auth
    auth.set_password("frase-inventada-7")
    assert not auth.setup_code_path().exists()
    auth.reset()
    assert not auth.has_password() and not auth.setup_code_path().exists()
    code = auth.ensure_setup_code()
    assert code and setup_code() == code
    assert auth.ensure_setup_code() is None                             # ya hay uno: no se cambia ni se repite
    assert auth.try_setup_code(code).ok


# ───────────────────────── el freno es por cliente ─────────────────────────

def test_los_fallos_de_otro_no_dejan_fuera_al_dueno(anon_client, clock):
    """Quien solo puede llegar a /entrar no puede bloquear al dueño fallando a propósito."""
    from fastapi.testclient import TestClient
    from app import auth
    owner = anonymous(TestClient(anon_client.app))
    ok = _login(owner)
    assert ok.status_code == 303 and "hucha_d=" in _set_cookie(ok)      # su navegador queda como conocido
    owner.post("/salir")
    assert owner.cookies.get("hucha_d") and not owner.cookies.get("hucha_s")

    attacker = anonymous(TestClient(anon_client.app, client=("203.0.113.9", 4000)))
    for _ in range(5):
        _login(attacker, "mala")
    assert _login(attacker, "mala").status_code == 429 and auth.wait_seconds("ip:203.0.113.9") > 0
    back = _login(owner)
    assert back.status_code == 303 and "hucha_s=" in _set_cookie(back)  # el dueño entra a la primera

    # ni llenando el contador general (muchas direcciones): eso frena a los desconocidos, no al conocido
    with sqlite3.connect(os.environ["HUCHA_DB"]) as con:
        con.executemany("INSERT INTO login_attempts (at, ok, client) VALUES (?, 0, ?)",
                        [(auth._iso(clock.now), f"ip:198.51.100.{i}") for i in range(40)])
    stranger = anonymous(TestClient(anon_client.app, client=("192.0.2.77", 4000)))
    assert _login(stranger).status_code == 429                          # dirección nueva: espera
    owner.post("/salir")
    assert _login(owner).status_code == 303

    # una cookie de dispositivo inventada no cuenta como conocida
    fake = anonymous(TestClient(anon_client.app, client=("192.0.2.78", 4000)))
    fake.cookies.set("hucha_d", "inventada.0000")
    assert _login(fake).status_code == 429


def test_cambiar_la_contrasena_no_depende_de_los_fallos_de_entrar(client, clock):
    from fastapi.testclient import TestClient
    attacker = anonymous(TestClient(client.app, client=("203.0.113.9", 4000)))
    for _ in range(6):
        _login(attacker, "mala")
    r = client.post("/ajustes/seguridad/clave", data={"current": TEST_PASSWORD, "password": "otra-nueva-1", "repeat": "otra-nueva-1"},
                    follow_redirects=False)
    assert r.status_code == 303 and "kind=error" not in r.headers["location"]
    from app import auth
    assert auth.verify_password("otra-nueva-1", auth._stored_hash())


# ───────────────────────── respuestas de error ─────────────────────────

def test_un_fallo_interno_tambien_lleva_las_cabeceras_de_seguridad(client, monkeypatch):
    from fastapi.testclient import TestClient
    from app import repo

    def boom(*a, **k):
        raise RuntimeError("detalle interno que no debe salir")

    monkeypatch.setattr(repo, "accounts", boom)
    quiet = TestClient(client.app, raise_server_exceptions=False, cookies=dict(client.cookies))
    r = quiet.get("/ajustes")
    assert r.status_code == 500 and "detalle interno" not in r.text
    assert "default-src 'self'" in r.headers["content-security-policy"]
    assert r.headers["x-content-type-options"] == "nosniff" and r.headers["x-frame-options"] == "DENY"


def test_entrar_no_acepta_cuerpos_enormes(anon_client):
    r = anon_client.post("/entrar", data={"password": "x" * 20000}, follow_redirects=False)
    assert r.status_code == 413 and "set-cookie" not in r.headers
    from app import auth
    assert auth.wait_seconds(IP) == 0                                   # ni siquiera cuenta como intento


def test_no_password_yet_still_runs_scrypt(empty_db, monkeypatch):
    from app import auth
    calls = []
    real = auth._scrypt
    monkeypatch.setattr(auth, "_scrypt", lambda *a, **k: calls.append(1) or real(*a, **k))
    assert auth.try_password("frase-inventada-7").ok is False and len(calls) == 1


# ───────────────────────── barrera ─────────────────────────

def _example(path: str) -> str:
    return re.sub(r"\{[^}]+\}", "1", path)


def test_gate_covers_every_route(anon_client):
    seen = 0
    for route_path, methods in app_routes(anon_client.app):
        if not methods:
            assert route_path == "/static"          # el único montaje
            continue
        path = _example(route_path)
        for method in sorted(methods):
            if method == "HEAD" or (path == "/entrar" and method in ("GET", "POST")):
                continue
            seen += 1
            r = anon_client.request(method, path, follow_redirects=False)
            if method == "GET":
                assert r.status_code == 303, f"{method} {path} -> {r.status_code}"
                target = urlsplit(r.headers["location"])
                assert target.path == "/entrar"
                assert parse_qs(target.query).get("next", ["/"])[0] == path
                shell = anon_client.get(path, headers={"X-Requested-With": "Hucha"}, follow_redirects=False)
                assert shell.status_code == 401 and shell.headers["x-hucha-login"] == "1", path
            else:
                assert r.status_code == 401 and r.headers["x-hucha-login"] == "1", f"{method} {path} -> {r.status_code}"
            assert "set-cookie" not in r.headers
            assert len(r.content) < 200, f"{method} {path} deja ver contenido"
    assert seen > 40
    for path in ["/docs", "/openapi.json", "/redoc", "/no-existe", "/entrar/", "/static", "/ENTRAR", "/salir"]:
        r = anon_client.get(path, follow_redirects=False)
        assert r.status_code == 303 and r.headers["location"].startswith("/entrar"), path


def test_gate_keeps_query_and_blocks_writes(anon_client):
    from app import db
    r = anon_client.get("/movimientos?cuenta=revolut&q=caf%C3%A9", follow_redirects=False)
    assert r.headers["location"] == "/entrar?next=" + quote("/movimientos?cuenta=revolut&q=caf%C3%A9", safe="")
    with db.connect() as con:
        before = con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0]
    r = anon_client.post("/suscripciones/nueva", data={"name": "Colada", "price": "9,99"}, follow_redirects=False)
    assert r.status_code == 401 and r.headers["x-hucha-login"] == "1"
    r = anon_client.post("/ajustes/demo/borrar", follow_redirects=False)
    assert r.status_code == 401
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM subscriptions").fetchone()[0] == before
    # una cookie inventada no vale
    anon_client.cookies.set("hucha_s", "inventada")
    assert anon_client.get("/", follow_redirects=False).status_code == 303
    # los estáticos sí se sirven sin sesión
    anon_client.cookies.clear()
    for path in ["/static/app.css", "/static/app.js", "/static/manifest.webmanifest", "/static/icon.svg"]:
        assert anon_client.get(path).status_code == 200, path
    assert anon_client.get("/static/../ajustes", follow_redirects=False).status_code in (303, 404)


def test_login_page_leaks_nothing(anon_client, fresh_client):
    from app import repo
    for c in (anon_client, fresh_client):
        html = c.get("/entrar").text
        assert "Datos de ejemplo" not in html
        assert not re.search(r"\d,\d\d\s*€", html)            # ningún importe
        for tx in repo.transactions(limit=30):
            if tx["description"]:
                assert tx["description"] not in html
        assert 'data-chrome="none"' in html
        assert "<form" in html and all("data-native" in f for f in re.findall(r"<form[^>]*>", html))


def test_cross_site_login_post_is_rejected(anon_client):
    r = anon_client.post("/entrar", data={"password": TEST_PASSWORD}, headers={"Sec-Fetch-Site": "cross-site"},
                         follow_redirects=False)
    assert r.status_code == 403 and "set-cookie" not in r.headers


# ───────────────────────── next ─────────────────────────

BAD_NEXT = ["//evil.example", "/\\evil.example", "\\\\evil.example", "https://evil.example", "http://evil.example/x",
            "%2F%2Fevil.example", "/\t/evil.example", "/\n/evil.example", "javascript:alert(1)",
            "evil.example", "///evil.example", "/ok//evil", "/a?u=//evil", " /ajustes", "/entrar", "/entrar?next=/x",
            "/salir", "/" + "a" * 3000, "/\x00"]
GOOD_NEXT = ["/", "/ajustes", "/movimientos?cuenta=revolut&q=caf%C3%A9", "/suscripciones/3/editar", "/a%2Fb"]


def test_safe_next():
    from app import auth
    for bad in BAD_NEXT + [None, "", 5]:
        assert auth.safe_next(bad) == "/", repr(bad)
    for good in GOOD_NEXT:
        assert auth.safe_next(good) == good


@pytest.mark.parametrize("raw", ["//evil.example", "/\\evil.example", "https://evil.example", "%2F%2Fevil.example",
                                 "%252F%252Fevil.example", "/%5Cevil.example", "%5C%5Cevil.example"])
def test_open_redirect_attempts(anon_client, client, raw):
    # tal cual llegaría en la URL (el servidor descodifica una vez los %XX)
    page = anon_client.get("/entrar?next=" + raw)
    hidden = re.search(r'name="next" value="([^"]*)"', page.text).group(1)
    assert hidden == "/", raw
    r = anon_client.post("/entrar", data={"password": TEST_PASSWORD, "next": raw.replace("%2F", "/").replace("%5C", "\\")},
                         follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/", raw
    r = client.get("/entrar?next=" + raw, follow_redirects=False)        # con sesión: redirige, pero nunca fuera
    assert r.status_code == 303 and r.headers["location"] == "/", raw


def test_next_is_followed_after_login(anon_client):
    r = anon_client.get("/ahorro", follow_redirects=False)
    page = anon_client.get(r.headers["location"])
    assert 'name="next" value="/ahorro"' in page.text
    r = _login(anon_client, next="/ahorro")
    assert r.headers["location"] == "/ahorro"
    # y tras un fallo el destino no se pierde
    c = anonymous(type(anon_client)(anon_client.app))
    bad = c.post("/entrar", data={"password": "mala", "next": "/resumen"})
    assert 'name="next" value="/resumen"' in bad.text


# ───────────────────────── salir y sesiones ─────────────────────────

def test_logout(client):
    from app import auth
    assert client.get("/ajustes").status_code == 200 and auth.count_sessions() == 1
    token = client.cookies.get("hucha_s")
    r = client.post("/salir", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/entrar"
    cleared = _set_cookie(r).lower()
    assert "hucha_s=" in cleared and ("max-age=0" in cleared or "expires=" in cleared)
    assert auth.count_sessions() == 0
    client.cookies.set("hucha_s", token)                       # ni devolviendo la cookie antigua
    assert client.get("/ajustes", follow_redirects=False).status_code == 303


def test_change_password_closes_other_sessions(client):
    from app import auth
    from fastapi.testclient import TestClient
    other = anonymous(TestClient(client.app))
    assert _login(other).status_code == 303 and other.get("/ajustes").status_code == 200
    assert auth.count_sessions() == 2
    page = client.get("/ajustes")
    assert "Seguridad" in page.text and "2, contando este navegador" in page.text
    assert 'action="/salir"' in page.text and "Cerrar las demás" in page.text
    assert client.get("/ajustes/seguridad/clave").status_code == 200

    for data, message in [
        ({"current": "no-es", "password": "nueva-clave", "repeat": "nueva-clave"}, "actual no es esa"),
        ({"current": TEST_PASSWORD, "password": "corta", "repeat": "corta"}, "al menos 10"),
        ({"current": TEST_PASSWORD, "password": "nueva-clave", "repeat": "otra-cosa"}, "no coinciden"),
        ({}, "al menos 10"),
    ]:
        r = client.post("/ajustes/seguridad/clave", data=data)
        assert r.status_code == 422 and message in r.text and 'role="alert"' in r.text, data
    assert auth.count_sessions() == 2 and auth.try_password(TEST_PASSWORD).ok

    r = client.post("/ajustes/seguridad/clave", follow_redirects=False,
                    data={"current": TEST_PASSWORD, "password": "nueva-clave", "repeat": "nueva-clave"})
    assert r.status_code == 303 and urlsplit(r.headers["location"]).path == "/ajustes"
    assert auth.count_sessions() == 1
    assert client.get("/ajustes", follow_redirects=False).status_code == 200       # esta sigue abierta
    assert other.get("/ajustes", follow_redirects=False).status_code == 303        # la otra no
    assert not auth.try_password(TEST_PASSWORD).ok and auth.try_password("nueva-clave").ok
    assert "Solo este navegador" in client.get("/ajustes").text


def test_close_other_sessions(client):
    from app import auth
    from fastapi.testclient import TestClient
    others = [anonymous(TestClient(client.app)) for _ in range(2)]
    for o in others:
        _login(o)
    assert auth.count_sessions() == 3
    r = client.post("/ajustes/seguridad/sesiones", follow_redirects=False)
    assert r.status_code == 303 and "2+sesiones+cerradas" in r.headers["location"]
    assert auth.count_sessions() == 1
    assert client.get("/", follow_redirects=False).status_code == 200
    assert all(o.get("/", follow_redirects=False).status_code == 303 for o in others)
    r = client.post("/ajustes/seguridad/sesiones", follow_redirects=False)
    assert r.status_code == 303 and "toast_kind=aviso" in r.headers["location"]


def test_sliding_expiry_and_expired_session(anon_client, clock):
    from app import auth, db

    def row():
        with db.connect() as con:
            return dict(con.execute("SELECT * FROM sessions").fetchone())

    r = _login(anon_client)
    first = row()
    assert first["expires_at"] == (clock.now + timedelta(days=30)).isoformat()

    clock.tick(30 * 60)                                         # media hora: vale y NO se escribe
    r = anon_client.get("/ajustes", follow_redirects=False)
    assert r.status_code == 200 and "set-cookie" not in r.headers
    assert row() == first

    clock.tick(31 * 60)                                         # más de una hora: se renueva y se reenvía la cookie
    r = anon_client.get("/ajustes", follow_redirects=False)
    assert r.status_code == 200
    renewed = row()
    assert renewed["last_seen"] == clock.now.isoformat()
    assert renewed["expires_at"] == (clock.now + timedelta(days=30)).isoformat()
    cookie = _set_cookie(r).lower()
    assert "hucha_s=" in cookie and "httponly" in cookie and "samesite=lax" in cookie and "max-age=2592000" in cookie
    r = anon_client.get("/ajustes", follow_redirects=False)
    assert "set-cookie" not in r.headers and row() == renewed

    clock.tick(29 * 24 * 3600)                                  # 29 días sin usarla: aún vale
    assert anon_client.get("/ajustes", follow_redirects=False).status_code == 200
    clock.tick(30 * 24 * 3600 + 1)                              # 30 días sin usarla: caducada
    r = anon_client.get("/ajustes", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == "/entrar?next=%2Fajustes"
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 0     # y se ha borrado
    assert auth.count_sessions() == 0


def test_expired_sessions_are_cleaned_on_login(anon_client, clock):
    from app import auth, db
    for _ in range(3):
        auth.create_session("viejo")
    clock.tick(61 * 24 * 3600)
    assert auth.count_sessions() == 0
    _login(anon_client)
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM sessions").fetchone()[0] == 1


# ───────────────────────── línea de órdenes ─────────────────────────

def _cli(*args):
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}
    return subprocess.run([sys.executable, "-m", "app.auth", *args], cwd=ROOT, env=env, capture_output=True,
                          text=True, encoding="utf-8", timeout=60)


def test_cli_status_and_reset(client):
    from app import auth, db
    from fastapi.testclient import TestClient
    assert client.get("/ajustes").status_code == 200
    out = _cli("status")
    assert out.returncode == 0 and "Contraseña: creada" in out.stdout and "Sesiones abiertas: 1" in out.stdout
    assert "scrypt" not in out.stdout + out.stderr

    out = _cli("reset")
    assert out.returncode == 0 and "1 sesión" in out.stdout and "scrypt" not in out.stdout + out.stderr
    assert not auth.has_password() and auth.count_sessions() == 0
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] > 0      # los datos siguen
    assert client.get("/ajustes", follow_redirects=False).status_code == 303
    fresh = anonymous(TestClient(client.app))
    assert "Crea tu contraseña" in fresh.get("/entrar").text
    out = _cli("status")
    assert "Contraseña: sin crear" in out.stdout and "Sesiones abiertas: 0" in out.stdout

    for args in ([], ["otra"], ["reset", "sobra"]):
        bad = _cli(*args)
        assert bad.returncode == 2 and "Uso:" in bad.stderr


# ───────────────────────── cabeceras ─────────────────────────

def _assert_security_headers(r, where):
    h = r.headers
    assert h["x-content-type-options"] == "nosniff", where
    assert h["referrer-policy"] == "same-origin", where
    assert h["x-frame-options"] == "DENY", where
    csp = h["content-security-policy"]
    for part in ["default-src 'self'", "script-src 'self' 'unsafe-inline'", "style-src 'self' 'unsafe-inline'",
                 "img-src 'self' data:", "font-src 'self'", "connect-src 'self'", "frame-ancestors 'none'",
                 "base-uri 'self'", "form-action 'self' https:"]:
        assert part in csp, (where, part)
    assert "http://" not in csp and "*" not in csp


def test_security_headers_everywhere(client, anon_client):
    cases = [
        ("página", client.get("/")),
        ("hoja", client.get("/ajustes/saldos")),
        ("422", client.post("/suscripciones/nueva", data={"name": ""})),
        ("redirección", client.post("/ajustes/cambio", follow_redirects=False)),
        ("404", client.get("/no-existe")),
        ("estático", client.get("/static/app.css")),
        ("entrar", anon_client.get("/entrar")),
        ("303 sin sesión", anon_client.get("/", follow_redirects=False)),
        ("401 sin sesión", anon_client.post("/salir", follow_redirects=False)),
        ("403 otra web", client.post("/salir", headers={"Sec-Fetch-Site": "cross-site"}, follow_redirects=False)),
    ]
    for where, r in cases:
        _assert_security_headers(r, where)
        if where == "estático":
            assert "no-store" not in r.headers.get("cache-control", "")
        else:
            assert r.headers["cache-control"] == "no-store", where


# ───────────────────────── páginas de desarrollo ─────────────────────────

def test_dev_pages_only_with_hucha_dev(client, tmp_path):
    assert client.get("/dev/ui").status_code == 200           # conftest pone HUCHA_DEV=1
    code = (
        "from fastapi.testclient import TestClient\n"
        "from app.main import app\n"
        "from app import auth\n"
        "paths = list(app.openapi()['paths'])\n"
        "assert '/ajustes' in paths and not [p for p in paths if p.startswith('/dev')], 'rutas /dev registradas'\n"
        "with TestClient(app) as c:\n"
        "    auth.set_password('frase-inventada-7'); c.cookies.set(auth.COOKIE, auth.create_session('x'))\n"
        "    assert c.get('/ajustes').status_code == 200\n"
        "    assert c.get('/dev/ui').status_code == 404 and c.get('/dev/ui/hoja').status_code == 404\n"
        "    assert c.post('/dev/ui/eco').status_code == 404\n"
        "print('sin-dev-ok')\n"
    )
    for value in (None, "0", "true"):
        env = {**os.environ, "HUCHA_DB": str(tmp_path / f"sin-dev-{value}.db"), "HUCHA_OFFLINE": "1"}
        env.pop("HUCHA_DEV", None)
        if value is not None:
            env["HUCHA_DEV"] = value
        out = subprocess.run([sys.executable, "-c", code], cwd=ROOT, env=env, capture_output=True, text=True, timeout=120)
        assert out.returncode == 0 and "sin-dev-ok" in out.stdout, out.stderr[-2000:]
