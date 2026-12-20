"""Conexión con el banco: cliente de la API, preparación, flujo de permiso, estado en pantalla."""
import logging
import re
from datetime import datetime, timedelta, timezone

import httpx
import jwt
import pytest

from tests.test_banco_fake import (APP_ID, BANK_URL, BOURSO, LEP, LIVRET, REVOLUT, FakeBank, account, balance,
                                   connect, days_ago, eb, rsa_key, session_response, tx, web)  # noqa: F401


def _state(eb):
    return eb.of("auth")[-1]["body"]["state"]


# ───────────────────────── cliente ─────────────────────────

def test_jwt_cabecera_y_contenido(eb):
    from app import banking
    data = banking.get_application()
    assert data["name"] == "Hucha de pruebas"
    call = eb.calls[-1]
    assert call["authorization"].startswith("Bearer ") and call["headers"]["accept"] == "application/json"
    token = call["authorization"][7:]
    header = jwt.get_unverified_header(token)
    assert header == {"typ": "JWT", "alg": "RS256", "kid": APP_ID}
    claims = jwt.decode(token, rsa_key()[1], algorithms=["RS256"], audience="api.enablebanking.com",
                        issuer="enablebanking.com")
    assert set(claims) == {"iss", "aud", "iat", "exp"}
    assert 0 < claims["exp"] - claims["iat"] <= 86400
    assert abs(claims["iat"] - datetime.now(timezone.utc).timestamp()) < 30


def test_jwt_nuevo_en_cada_peticion(eb, monkeypatch):
    from app import banking
    signed = []
    real = banking.make_jwt

    def counting(*args, **kwargs):
        signed.append(1)
        return real(now=1_800_000_000 + 7 * len(signed))

    monkeypatch.setattr(banking, "make_jwt", counting)
    banking.get_application()
    banking.get_application()
    a, b = eb.tokens()
    assert len(signed) == 2 and a != b


def test_errores_tipados_y_en_espanol(eb):
    from app import banking
    eb.fail["application"] = [(401, "UNAUTHORIZED_ACCESS"), (429, "ASPSP_RATE_LIMIT_EXCEEDED"),
                              (401, "EXPIRED_SESSION"), (500, "ASPSP_ERROR"), (418, "ALGO_NUEVO")]
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert (e.value.code, e.value.status) == ("UNAUTHORIZED_ACCESS", 401) and "identificador" in e.value.message
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.rate_limited and e.value.transient and not e.value.session_gone
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.session_gone and "caducado" in e.value.message
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.transient and not e.value.rate_limited
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.code == "ALGO_NUEVO" and "ALGO_NUEVO" in e.value.message and not e.value.transient


def test_tiempo_agotado_y_respuesta_rara(eb):
    from app import banking
    eb.raise_timeout = True
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.code == "TIMEOUT" and e.value.transient
    banking.set_transport(httpx.MockTransport(lambda request: httpx.Response(200, text="<html>hola</html>")))
    with pytest.raises(banking.BankError) as e:
        banking.get_application()
    assert e.value.code == "BAD_RESPONSE"


def test_sin_red_con_hucha_offline(eb, monkeypatch):
    """Con HUCHA_OFFLINE=1 y sin transporte de pruebas no se crea ni un cliente HTTP."""
    from app import bank_sync, banking
    banking.set_transport(None)

    def boom(*args, **kwargs):
        raise AssertionError("se ha intentado salir a la red")

    monkeypatch.setattr(httpx, "Client", boom)
    for call in (banking.get_application, lambda: banking.get_aspsps("FR"), lambda: banking.create_session("x"),
                 lambda: banking.get_balances("uid"), lambda: banking.get_transactions("uid")):
        with pytest.raises(banking.BankError) as e:
            call()
        assert e.value.code == "OFFLINE"
    assert bank_sync.start_scheduler() is False and bank_sync.scheduler_allowed() is False


def test_planificador_no_arranca_en_tests(web):
    from app import bank_sync
    assert bank_sync._thread is None or not bank_sync._thread.is_alive()


def test_paginacion_mismos_parametros(eb):
    from app import banking
    eb.transactions["u1"] = [tx(f"r{i}", "1.00", days_ago(i)) for i in range(7)]
    eb.page_size = 3
    rows, complete = banking.get_transactions("u1", date_from=days_ago(30), date_to=days_ago(0), strategy="default")
    assert complete and [r["entry_reference"] for r in rows] == [f"r{i}" for i in range(7)]
    calls = eb.of("transactions")
    assert len(calls) == 3
    assert [c["params"].get("continuation_key") for c in calls] == [None, "p3", "p6"]
    for c in calls:
        assert {k: v for k, v in c["params"].items() if k != "continuation_key"} == {
            "date_from": days_ago(30), "date_to": days_ago(0), "strategy": "default"}


def test_paginacion_pagina_vacia_y_tope(eb):
    from app import banking
    eb.transactions["u1"] = [tx("a", "1.00", days_ago(1)), tx("b", "2.00", days_ago(2))]
    eb.empty_first_page, eb.page_size = True, 5
    rows, complete = banking.get_transactions("u1", date_from=days_ago(30))
    assert complete and len(rows) == 2 and len(eb.of("transactions")) == 2
    eb.calls.clear()
    eb.empty_first_page, eb.endless = False, True
    rows, complete = banking.get_transactions("u1", date_from=days_ago(30), max_pages=4)
    assert not complete and len(eb.of("transactions")) == 4


def test_no_se_piden_urls_de_fuera(eb):
    from app import banking
    for bad in ("../application", "a/b", "http://malo.example/x", "uid?x=1", ""):
        with pytest.raises(banking.BankError):
            banking.get_balances(bad)
    assert eb.calls == []


def test_fecha_de_caducidad_del_permiso():
    from app import banking
    now = datetime(2026, 12, 20, 12, 0, tzinfo=timezone.utc)
    assert banking.consent_valid_until(15552000, now) == now + timedelta(days=180) - timedelta(hours=1)
    assert banking.consent_valid_until(10 ** 9, now) == now + timedelta(days=180) - timedelta(hours=1)
    assert banking.consent_valid_until(None, now) == now + timedelta(days=180) - timedelta(hours=1)
    assert now < banking.consent_valid_until(7200, now) < now + timedelta(seconds=7200)


# ───────────────────────── preparación ─────────────────────────

def test_pantalla_de_preparacion(web, eb):
    html = web.get("/banco").text
    assert "http://testserver/banco/callback" in html           # la dirección exacta, derivada de cómo se entra
    assert "Activate by linking accounts" in html and "Production" in html
    assert "no dice si es gratis" in html and "No está confirmado" in html
    assert 'enctype="multipart/form-data"' in html and 'type="file"' in html
    assert 'href="/banco"' in web.get("/ajustes").text


def test_subir_clave_y_validaciones(empty_db):
    from fastapi.testclient import TestClient
    from app import banking
    from app.main import app
    pem, _ = rsa_key()
    with TestClient(app) as c:
        def post(app_id, content, name="clave.pem"):
            files = {"pem": (name, content, "application/x-pem-file")} if content is not None else None
            return c.post("/banco/credenciales", data={"app_id": app_id}, files=files, follow_redirects=False)

        assert "Falta" in c.get("/banco").text
        assert post("no-es-un-uuid", pem).status_code == 422
        assert post("", pem).status_code == 422                          # falta el identificador
        assert post(APP_ID, None).status_code == 422                     # falta el fichero
        assert post(APP_ID, b"hola, no soy una clave").status_code == 422
        assert post(APP_ID, b"-----BEGIN PRIVATE KEY-----\nAAAA\n-----END PRIVATE KEY-----\n").status_code == 422
        assert post(APP_ID, b"x" * 30_000).status_code == 422            # demasiado grande
        from cryptography.hazmat.primitives import serialization
        from cryptography.hazmat.primitives.asymmetric import ec
        ec_pem = ec.generate_private_key(ec.SECP256R1()).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
        r = post(APP_ID, ec_pem)
        assert r.status_code == 422 and "RSA" in r.text
        locked = serialization.load_pem_private_key(pem, None).private_bytes(
            serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8,
            serialization.BestAvailableEncryption(b"secreto"))
        assert post(APP_ID, locked).status_code == 422
        assert not banking.has_key() and banking.app_id() == ""          # nada a medias

        r = post(APP_ID.upper(), pem)
        assert r.status_code == 303 and "toast=" in r.headers["location"]
        assert banking.configured() and banking.app_id() == APP_ID
        assert banking.pem_path().parent == __import__("app.db", fromlist=["db"]).db_path().parent
        saved = banking.pem_path().read_bytes()
        assert b"PRIVATE KEY" in saved
        # nunca se vuelve a enseñar ni se puede descargar
        html = c.get("/banco").text
        body = b"".join(pem.splitlines()[1:-1]).decode()
        assert body[:40] not in html and "PRIVATE KEY" not in html
        assert c.get("/static/enablebanking.pem").status_code == 404
        assert c.get("/banco/enablebanking.pem").status_code == 404
        # se puede cambiar solo el identificador, y borrar la clave
        assert post(APP_ID, None).status_code == 303
        r = c.post("/banco/clave/quitar", follow_redirects=False)
        assert r.status_code == 303 and not banking.has_key()
        assert c.post("/banco/comprobar").status_code == 422


def test_comprobar_ensena_la_respuesta_real(web, eb):
    html = web.post("/banco/comprobar").text
    assert "Hucha de pruebas" in html and "PRODUCTION" in html and "activa" in html
    assert "está registrada" in html
    eb.application["active"] = False
    eb.application["redirect_urls"] = ["https://otra.example/vuelta"]
    html = web.post("/banco/comprobar").text
    assert "sin activar" in html and "NO está entre las registradas" in html and "https://otra.example/vuelta" in html
    eb.fail["application"] = [(401, "UNAUTHORIZED_ACCESS")]
    html = web.post("/banco/comprobar").text
    assert "no ha aceptado" in html and "Hucha de pruebas" not in html


def test_direccion_de_vuelta_a_mano(web, eb):
    assert web.post("/banco/redirect", data={"url": "javascript:alert(1)"}).status_code == 422
    assert web.post("/banco/redirect", data={"url": "https://a b.example/x"}).status_code == 422
    r = web.post("/banco/redirect", data={"url": "https://hucha.example/banco/callback"}, follow_redirects=False)
    assert r.status_code == 303
    assert "https://hucha.example/banco/callback" in web.get("/banco").text
    connect(web, eb)
    assert eb.of("auth")[-1]["body"]["redirect_url"] == "https://hucha.example/banco/callback"
    web.post("/banco/redirect", data={"url": ""})
    assert "Ahora mismo se usa la que has escrito" not in web.get("/banco").text


# ───────────────────────── flujo de conexión ─────────────────────────

def test_lista_de_bancos_y_preseleccion(web, eb):
    html = web.get("/banco/conectar/boursobank").text
    assert re.search(r'value="BoursoBank" checked', html) and "BNP Paribas" in html
    assert eb.of("aspsps")[-1]["params"] == {"country": "FR", "psu_type": "personal"}
    web.get("/banco/conectar/boursobank")
    assert len(eb.of("aspsps")) == 1                              # la lista se guarda un rato en memoria
    html = web.get("/banco/conectar/revolut", params={"pais": "LT"}).text
    assert re.search(r'value="Revolut" checked', html) and 'value="LT" selected' in html
    html = web.get("/banco/conectar/revolut", params={"pais": "ES"}).text
    assert "no ofrece ningún banco" in html
    assert web.get("/banco/conectar/swile").status_code == 422
    assert web.get("/banco/conectar/revolut", params={"pais": "<script>"}).status_code == 200
    eb.fail["aspsps"] = [(500, "ASPSP_ERROR")]
    assert "No se ha podido pedir la lista" in web.get("/banco/conectar/revolut", params={"pais": "DE"}).text


def test_pedir_permiso_cuerpo_de_auth(web, eb):
    r = web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"] == BANK_URL
    body = eb.of("auth")[-1]["body"]
    assert body["aspsp"] == {"name": "BoursoBank", "country": "FR"}
    assert body["access"]["balances"] is True and body["access"]["transactions"] is True
    assert set(body["access"]) == {"valid_until", "balances", "transactions"}      # solo lectura: nada de pagos
    until = datetime.fromisoformat(body["access"]["valid_until"])
    left = until - datetime.now(timezone.utc)
    assert timedelta(days=179, hours=22) < left <= timedelta(days=180)
    assert body["psu_type"] == "personal" and body["language"] == "es"
    assert body["redirect_url"] == "http://testserver/banco/callback"
    assert len(body["state"]) >= 32
    # banco desconocido, sin elegir, o fallo de la API: de vuelta al formulario, sin 500
    assert web.post("/banco/conectar/boursobank", data={"aspsp": "Banco Inventado", "pais": "FR"}).status_code == 422
    assert web.post("/banco/conectar/boursobank", data={"aspsp": "", "pais": "FR"}).status_code == 422
    eb.fail["auth"] = [(400, "REDIRECT_URI_NOT_ALLOWED")]
    r = web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"})
    assert r.status_code == 422 and "no está registrada" in r.text


def test_solo_se_va_a_direcciones_https(web, eb):
    from app import banking, db

    def handler(request):
        if request.url.path == "/aspsps":
            return httpx.Response(200, json={"aspsps": eb.aspsps["FR"]})
        return httpx.Response(200, json={"url": "http://banco.example/sin-cifrar", "authorization_id": "a"})

    banking.set_transport(httpx.MockTransport(handler))
    r = web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    assert r.status_code == 422 and "location" not in r.headers
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM bank_auth_states").fetchone()[0] == 0


def test_conexion_completa(web, eb):
    from app import bank_sync, db, repo
    eb.set_balance("uid-bourso-1", "1234.56")
    eb.transactions["uid-bourso-1"] = [tx("e1", "23.40", days_ago(3), name="Carrefour")]
    r = connect(web, eb, accounts=[BOURSO, LEP, LIVRET])
    assert r.status_code == 303 and r.headers["location"].startswith("/banco/informe/boursobank")
    conn = bank_sync.connection("boursobank")
    assert conn["status"] == "conectada" and conn["aspsp_name"] == "BoursoBank" and conn["session_id"]
    assert conn["psu_headers"] == '["Psu-Ip-Address"]'
    accounts = {a["hucha_account"]: a for a in bank_sync.bank_accounts("boursobank")}
    assert set(accounts) == {"boursobank", "lep", "livret_a"}
    assert accounts["boursobank"]["iban_tail"] == "4321"
    with db.connect() as con:                                       # del IBAN solo quedan 4 caracteres
        dump = " ".join(str(v) for row in con.execute("SELECT * FROM bank_accounts") for v in tuple(row))
        assert "FR76" not in dump and "1234567890123456789" not in dump
        assert con.execute("SELECT COUNT(*) FROM bank_auth_states").fetchone()[0] == 0
    acc = repo.account("boursobank")
    assert acc["balance_cents"] == 123456 and acc["connection"] == "enable_banking"
    assert acc["connection_status"] == "conectada" and acc["last_sync"]
    html = web.get(r.headers["location"]).text
    assert "Movimientos nuevos" in html and "empieza el" in html
    ajustes = web.get("/ajustes").text
    assert "Conectada" in ajustes and "caduca el" in ajustes and "Sincronizado hoy" in ajustes
    hoja = web.get("/ajustes/conexion/boursobank").text
    assert "Sincronizar ahora" in hoja and "Renovar permiso" in hoja and "Desconectar" in hoja
    assert "lo fija el banco" in hoja and 'name="boursobank"' not in hoja and "Próximamente" not in hoja
    assert "ha caducado" not in web.get("/").text and "Renuévalo" not in web.get("/").text


def test_vuelta_con_error_del_banco(web, eb):
    from app import bank_sync, db
    web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    state = _state(eb)
    r = web.get("/banco/callback", params={"error": "access_denied", "error_description": "User cancelled",
                                           "state": state})
    assert r.status_code == 400 and "cancelado" in r.text and 'id="view"' in r.text
    assert bank_sync.connection("boursobank") is None
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM bank_auth_states").fetchone()[0] == 0
    # un detalle que no conocemos solo se enseña (escapado) si la vuelta salió de esta Hucha
    web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    r = web.get("/banco/callback", params={"error": "server_error", "error_description": "<b>ups</b>",
                                           "state": _state(eb)})
    assert r.status_code == 400 and "<b>ups</b>" not in r.text and "ups" in r.text
    assert len(eb.of("sessions")) == 0


def test_vuelta_con_error_inventado_no_ensena_texto_ajeno(web, eb):
    """Un enlace a /banco/callback fabricado por otro no puede poner su texto en una pantalla de Hucha."""
    texto = "Tu sesion ha caducado, llama al 600 000 000"
    for params in ({"error": "server_error", "error_description": texto},
                   {"error": "server_error", "error_description": texto, "state": "inventado"}):
        r = web.get("/banco/callback", params=params)
        assert r.status_code == 400 and "600 000 000" not in r.text and "caducado" not in r.text
        assert "El banco no ha dado el permiso. No se ha conectado nada." in r.text
    r = web.post("/banco/callback", data={"address": "https://x.test/banco/callback?error=e&error_description=" + texto})
    assert r.status_code == 422 and "600 000 000" not in r.text
    assert len(eb.of("sessions")) == 0


def test_vuelta_con_state_malo_caducado_o_repetido(web, eb, monkeypatch):
    from app import bank_sync
    # desconocido
    eb.codes["c0"] = session_response("s0", [BOURSO])
    r = web.get("/banco/callback", params={"code": "c0", "state": "inventado"})
    assert r.status_code == 400 and "no vale" in r.text
    assert len(eb.of("sessions")) == 0 and bank_sync.connection("boursobank") is None
    # sin código o sin state
    assert web.get("/banco/callback", params={"code": "c0"}).status_code == 400
    assert web.get("/banco/callback", params={"state": "x"}).status_code == 400
    assert web.get("/banco/callback").status_code == 200
    # caducado: han pasado 31 minutos
    web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    state = _state(eb)
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(minutes=31))
    r = web.get("/banco/callback", params={"code": "c0", "state": state})
    assert r.status_code == 400 and "30 minutos" in r.text
    monkeypatch.setattr(bank_sync, "_now", real)
    assert len(eb.of("sessions")) == 0 and bank_sync.connection("boursobank") is None
    assert web.get("/banco/callback", params={"code": "c0", "state": state}).status_code == 400   # ya gastado
    # repetido: la primera vez vale, la segunda no cambia nada
    web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    state = _state(eb)
    r = web.get("/banco/callback", params={"code": "c0", "state": state}, follow_redirects=False)
    assert r.status_code == 303
    before = bank_sync.connection("boursobank")
    eb.codes["c1"] = session_response("s1", [BOURSO])
    r = web.get("/banco/callback", params={"code": "c1", "state": state})
    assert r.status_code == 400 and "no vale" in r.text
    assert bank_sync.connection("boursobank") == before and "c1" in eb.codes


def test_codigo_rechazado_no_guarda_nada(web, eb):
    from app import bank_sync
    web.post("/banco/conectar/revolut", data={"aspsp": "Revolut", "pais": "FR"}, follow_redirects=False)
    r = web.get("/banco/callback", params={"code": "codigo-falso", "state": _state(eb)})
    assert r.status_code == 400 and "No se ha guardado nada" in r.text
    assert bank_sync.connection("revolut") is None


def test_pegar_la_direccion_a_mano(web, eb):
    from app import bank_sync
    web.post("/banco/redirect", data={"url": "https://no-llega.example/vuelta"})
    web.post("/banco/conectar/revolut", data={"aspsp": "Revolut", "pais": "FR"}, follow_redirects=False)
    state = _state(eb)
    eb.codes["codigo-pegado"] = session_response("s-rev", [REVOLUT], days=90)
    assert web.post("/banco/callback", data={"address": ""}).status_code == 422
    assert web.post("/banco/callback", data={"address": "https://no-llega.example/vuelta"}).status_code == 422
    assert web.post("/banco/callback", data={"address": "esto no es una dirección"}).status_code == 422
    r = web.post("/banco/callback", data={"address": f"https://no-llega.example/vuelta?state={state}&code=codigo-pegado"},
                 follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/banco/cuentas/revolut")
    conn = bank_sync.connection("revolut")
    assert conn["session_id"] == "s-rev" and conn["psu_headers"] == '["Psu-Ip-Address", "Psu-User-Agent"]'
    r = web.post("/banco/callback", data={"address": f"https://no-llega.example/vuelta?state={state}&code=codigo-pegado"})
    assert r.status_code == 422 and "codigo-pegado" not in r.text          # ni se repite ni se enseña
    r = web.post("/banco/callback", data={"address": "https://x.example/v?error=access_denied&state=zz"})
    assert r.status_code == 422 and "cancelado" in r.text


def test_sin_cuentas_explica_las_cuentas_enlazadas(web, eb):
    web.post("/banco/conectar/revolut", data={"aspsp": "Revolut", "pais": "FR"}, follow_redirects=False)
    eb.codes["c"] = session_response("s", [])
    r = web.get("/banco/callback", params={"code": "c", "state": _state(eb)})
    assert r.status_code == 200 and "no ha devuelto ninguna cuenta" in r.text
    assert "Activate by linking accounts" in r.text
    r = web.post("/banco/cuentas/revolut", data={}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/banco?")
    assert len(eb.of("transactions")) == 0


def test_con_datos_de_ejemplo_no_se_conecta(client):
    from app import bank_sync, banking, repo
    bank = FakeBank()
    banking.save_pem(rsa_key()[0])
    repo.set_setting("eb_app_id", APP_ID)
    banking.set_transport(bank.transport())
    try:
        html = client.get("/banco/conectar/boursobank").text
        assert "datos de ejemplo" in html and 'action="/ajustes/demo/borrar"' in html and "Ir al banco" not in html
        r = client.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
        assert r.status_code == 422 and bank.of("auth") == []
        state = bank_sync.new_state("boursobank", "BoursoBank", "FR", "http://testserver/banco/callback")
        bank.codes["c"] = session_response("s", [BOURSO])
        r = client.get("/banco/callback", params={"code": "c", "state": state})
        assert r.status_code == 400 and "datos de ejemplo" in r.text
        assert bank.of("sessions") == [] and bank_sync.connection("boursobank") is None
        assert 'action="/ajustes/demo/borrar"' in client.get("/banco").text
    finally:
        banking.set_transport(None)


# ───────────────────────── reparto de cuentas ─────────────────────────

def test_propuesta_de_reparto():
    from app import bank_sync
    rows = [
        dict(id=1, hucha_account=None, currency="EUR", cash_account_type="CACC", name="Compte bancaire", product=""),
        dict(id=2, hucha_account=None, currency="EUR", cash_account_type="SVGS", name="LEP", product=""),
        dict(id=3, hucha_account=None, currency="EUR", cash_account_type="SVGS", name="Mon LIVRET A", product=""),
        dict(id=4, hucha_account=None, currency="USD", cash_account_type="CACC", name="Dollars", product=""),
        dict(id=5, hucha_account=None, currency="EUR", cash_account_type="SVGS", name="PEL", product=""),
        dict(id=6, hucha_account=None, currency="EUR", cash_account_type="CACC", name="Compte joint", product=""),
        dict(id=7, hucha_account=None, currency="EUR", cash_account_type="SVGS", name="",
             product="Livret d'Épargne Populaire"),
    ]
    assert bank_sync.suggest_mapping("boursobank", rows) == {
        1: "boursobank", 2: "lep", 3: "livret_a", 4: None, 5: None, 6: None, 7: None}
    assert bank_sync.suggest_mapping("boursobank", rows[6:]) == {7: "lep"}
    rev = [dict(id=1, hucha_account=None, currency="GBP", cash_account_type="CACC", name="Pounds", product=""),
           dict(id=2, hucha_account=None, currency="EUR", cash_account_type="CACC", name="Main", product="")]
    assert bank_sync.suggest_mapping("revolut", rev) == {1: None, 2: "revolut"}
    rows[5]["hucha_account"] = "boursobank"                       # lo que eligió el dueño manda
    assert bank_sync.suggest_mapping("boursobank", rows)[6] == "boursobank"
    assert bank_sync.suggest_mapping("boursobank", rows)[1] is None


def test_reparto_una_cuenta_de_hucha_solo_una_vez(web, eb):
    from app import bank_sync
    otra = account("uid-bourso-2", "hashbourso0000002zzzz", "Compte joint", "CACC", "FR7600000000000000000007777")
    dolares = account("uid-usd", "hashusd00000000001yyy", "Dollars", "CACC", "FR7600000000000000000008888", "USD")
    r = connect(web, eb, accounts=[BOURSO, otra, dolares],
                mapping={"uid-bourso-1": "boursobank", "uid-bourso-2": "boursobank"})
    assert r.status_code == 422 and "misma cuenta" in r.text
    ids = {a["uid"]: a["id"] for a in bank_sync.bank_accounts("boursobank")}
    r = web.post("/banco/cuentas/boursobank", data={f"cuenta_{ids['uid-bourso-1']}": "revolut"})
    assert r.status_code == 422                                   # Revolut no se alimenta desde Boursobank
    r = web.post("/banco/cuentas/boursobank", data={f"cuenta_{ids['uid-usd']}": "boursobank"})
    assert r.status_code == 422 and "euros" in r.text
    assert all(a["hucha_account"] is None for a in bank_sync.bank_accounts("boursobank"))
    assert eb.of("transactions") == []
    html = web.get("/banco/cuentas/boursobank").text
    assert "acaba en 4321" in html and "No usar" in html and "No está en euros" in html
    assert "no ha ofrecido ninguna cuenta de ahorro" in html     # LEP y Livret A siguen a mano, y se dice
    r = web.post("/banco/cuentas/boursobank", data={f"cuenta_{ids['uid-bourso-2']}": "boursobank"},
                 follow_redirects=False)
    assert r.status_code == 303
    assert {a["uid"]: a["hucha_account"] for a in bank_sync.bank_accounts("boursobank")} == {
        "uid-bourso-1": None, "uid-bourso-2": "boursobank", "uid-usd": None}
    assert [c["path"] for c in eb.of("transactions")] == ["/accounts/uid-bourso-2/transactions"]


def test_renovar_conserva_reparto_e_historial(web, eb):
    from app import bank_sync, repo
    eb.transactions["uid-bourso-1"] = [tx("e1", "10.00", days_ago(5), name="Panadería")]
    eb.set_balance("uid-bourso-1", "100.00")
    connect(web, eb, accounts=[BOURSO, LEP], session_id="sesion-vieja")
    assert len(repo.transactions(account="boursobank")) == 1
    nuevo = dict(BOURSO, uid="uid-bourso-NUEVO")
    eb.transactions["uid-bourso-NUEVO"] = eb.transactions["uid-bourso-1"] + [tx("e2", "5.00", days_ago(1), name="Kiosco")]
    eb.set_balance("uid-bourso-NUEVO", "95.00")
    html = web.get("/banco/conectar/boursobank").text
    assert "Renovar Boursobank" in html and "no se pierde nada" in html
    web.post("/banco/conectar/boursobank", data={"aspsp": "BoursoBank", "pais": "FR"}, follow_redirects=False)
    eb.codes["c-renovar"] = session_response("sesion-nueva", [nuevo])          # esta vez el banco no da el LEP
    r = web.get("/banco/callback", params={"code": "c-renovar", "state": _state(eb)}, follow_redirects=False)
    assert r.status_code == 303
    accounts = bank_sync.bank_accounts("boursobank")
    assert [(a["uid"], a["hucha_account"]) for a in accounts] == [("uid-bourso-NUEVO", "boursobank")]
    assert bank_sync.connection("boursobank")["session_id"] == "sesion-nueva"
    assert repo.account("lep")["connection"] == "manual"          # el LEP ya no viene del banco: vuelve a mano
    assert 'value="boursobank" selected' in web.get("/banco/cuentas/boursobank").text
    r = web.post("/banco/cuentas/boursobank", data={f"cuenta_{accounts[0]['id']}": "boursobank"}, follow_redirects=False)
    assert r.status_code == 303
    assert sorted(t["description"] for t in repo.transactions(account="boursobank")) == ["Kiosco", "Panadería"]
    assert balance("boursobank") == 9500


# ───────────────────────── acciones y estado ─────────────────────────

def test_sincronizar_ahora_manda_cabeceras_psu(web, eb):
    connect(web, eb, key="revolut")
    eb.calls.clear()
    r = web.post("/banco/sincronizar/revolut", headers={"user-agent": "NavegadorDePruebas/1.0"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/banco/informe/revolut")
    for call in eb.of("balances") + eb.of("transactions"):
        assert call["headers"]["psu-ip-address"] == "testclient"
        assert call["headers"]["psu-user-agent"] == "NavegadorDePruebas/1.0"
    assert eb.of("transactions")
    assert web.post("/banco/sincronizar/boursobank", follow_redirects=False).headers["location"].startswith("/banco?")
    assert web.post("/banco/sincronizar/swile").status_code == 422


def test_cabeceras_psu_todas_o_ninguna():
    from app.routes import banco

    class Req:
        client = None
        headers = {"user-agent": "UA"}

    assert banco._psu_headers(Req(), {"psu_headers": '["Psu-Ip-Address"]'}) is None       # falta la IP exigida
    assert banco._psu_headers(Req(), {"psu_headers": "[]"}) == {"Psu-User-Agent": "UA"}
    assert banco._psu_headers(Req(), {"psu_headers": '["Psu-Geo-Location"]'}) is None
    assert banco._psu_headers(Req(), {"psu_headers": "no es json"}) == {"Psu-User-Agent": "UA"}


def test_desconectar(web, eb):
    from app import bank_sync, repo
    eb.transactions["uid-bourso-1"] = [tx("e1", "10.00", days_ago(5), name="Panadería"),
                                       tx(None, "3.00", days_ago(0), name="Bar", status="PDNG")]
    eb.set_balance("uid-bourso-1", "50.00")
    connect(web, eb, session_id="sesion-a-cerrar")
    assert len(repo.transactions(account="boursobank")) == 2
    r = web.post("/banco/desconectar/boursobank", follow_redirects=False)
    assert r.status_code == 303 and eb.deleted == ["sesion-a-cerrar"]
    assert bank_sync.connection("boursobank") is None and bank_sync.bank_accounts("boursobank") == []
    acc = repo.account("boursobank")
    assert (acc["connection"], acc["connection_status"], acc["balance_cents"]) == ("manual", "sin_conectar", 5000)
    assert [t["description"] for t in repo.transactions(account="boursobank")] == ["Panadería"]   # el asentado se queda
    hoja = web.get("/ajustes/conexion/boursobank").text
    assert "Sin conectar" in hoja and 'name="boursobank"' in hoja and "Conectar Boursobank" in hoja
    assert web.post("/banco/desconectar/boursobank", follow_redirects=False).status_code == 303
    assert web.get("/banco/informe/boursobank", follow_redirects=False).status_code == 303


def test_desconectar_sin_poder_avisar_se_dice(web, eb):
    connect(web, eb)
    eb.fail["delete_session"] = [(500, "ASPSP_ERROR")]
    r = web.post("/banco/desconectar/boursobank", follow_redirects=False)
    assert "toast_kind=aviso" in r.headers["location"] and "seguir" in r.headers["location"]


def test_aviso_en_inicio(web, eb, monkeypatch):
    from app import bank_sync, db
    assert bank_sync.home_warning() is None
    connect(web, eb)
    assert bank_sync.home_warning() is None and "Renuévalo" not in web.get("/").text
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(days=170))
    html = web.get("/").text
    assert "El permiso de Boursobank caduca en" in html and 'href="/ajustes/conexion/boursobank"' in html
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(days=181))
    assert "ha caducado" in web.get("/").text
    assert "Permiso caducado" in web.get("/ajustes").text and "Renovar permiso" in web.get("/banco").text
    assert "Sincronizar ahora" not in web.get("/ajustes/conexion/boursobank").text
    monkeypatch.setattr(bank_sync, "_now", real)
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET last_error = 'El banco ha dado un error.'")
    assert "ha fallado" in web.get("/").text
    assert "Error" in web.get("/ajustes").text and "El banco ha dado un error." in web.get("/banco").text


def test_ajustes_no_pisa_el_saldo_del_banco(web, eb):
    eb.set_balance("uid-bourso-1", "500.00")
    connect(web, eb)
    r = web.post("/ajustes/conexion/boursobank", data={"boursobank": "1,00", "lep": "77,00", "manual": "1"},
                 follow_redirects=False)
    assert r.status_code == 303
    from app import repo
    acc = repo.account("boursobank")
    assert acc["balance_cents"] == 50000 and acc["connection"] == "enable_banking"
    assert balance("lep") == 7700                                 # el LEP sigue a mano


# ───────────────────────── secretos ─────────────────────────

def test_ni_paginas_ni_registros_llevan_secretos(web, eb, caplog):
    from app import banking
    caplog.set_level(logging.DEBUG)
    eb.transactions["uid-bourso-1"] = [tx("e1", "10.00", days_ago(5), name="Panadería")]
    eb.set_balance("uid-bourso-1", "50.00")
    pages = [web.get("/banco").text, web.post("/banco/comprobar").text, web.get("/banco/conectar/boursobank").text]
    r = connect(web, eb, code="CODIGO-SUPERSECRETO-123")
    pages.append(web.get(r.headers["location"]).text)
    for path in ("/banco", "/banco/cuentas/boursobank", "/ajustes", "/ajustes/conexion/boursobank", "/",
                 "/banco/callback"):
        pages.append(web.get(path).text)
    eb.fail["balances"] = [(401, "EXPIRED_SESSION")]
    pages.append(web.get(web.post("/banco/sincronizar/boursobank", follow_redirects=False).headers["location"]).text)
    pages.append(web.get("/banco/callback", params={"code": "CODIGO-SUPERSECRETO-456", "state": "nada"}).text)
    pem = banking.pem_path().read_text()
    key_lines = [line for line in pem.splitlines() if line and "-----" not in line]
    secrets_ = ["CODIGO-SUPERSECRETO", "PRIVATE KEY", key_lines[0], key_lines[3], *eb.tokens()]
    assert len(eb.tokens()) > 5
    # El propio cliente de pruebas apunta las direcciones que ÉL pide (http://testserver/...): eso no es
    # un registro de Hucha. Todo lo demás (incluido el httpx que habla con la API) sí cuenta.
    records = [r for r in caplog.records if "http://testserver" not in r.getMessage()]
    assert any("api.enablebanking.com" in r.getMessage() for r in records)
    haystack = "\n".join(pages) + "\n" + "\n".join(r.getMessage() + str(r.__dict__) for r in records)
    for secret in secrets_:
        assert secret not in haystack
    from app import repo
    assert not any("PRIVATE" in v or key_lines[0] in v for v in repo.all_settings().values())


def test_el_registro_de_accesos_no_guarda_el_codigo():
    import app.routes.banco  # noqa: F401  (instala el filtro)
    logger = logging.getLogger("uvicorn.access")
    seen = []

    class Catch(logging.Handler):
        def emit(self, record):
            seen.append(record.getMessage())

    handler = Catch()
    logger.addHandler(handler)
    old = logger.level
    logger.setLevel(logging.INFO)
    try:
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET",
                    "/banco/callback?code=CODIGO-SECRETO&state=abc", "1.1", 303)
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET",
                    "/entrar?next=%2Fbanco%2Fcallback%3Fcode%3DCODIGO-SECRETO", "1.1", 200)
        logger.info('%s - "%s %s HTTP/%s" %d', "127.0.0.1:5000", "GET", "/movimientos?cuenta=revolut", "1.1", 200)
    finally:
        logger.removeHandler(handler)
        logger.setLevel(old)
    assert len(seen) == 3 and "CODIGO-SECRETO" not in "".join(seen)
    assert "/banco/callback?[oculto]" in seen[0] and "/movimientos?[oculto]" in seen[2] and "cuenta=revolut" not in seen[2]
