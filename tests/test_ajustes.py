"""Ajustes: cuentas y conexiones, saldos, reparto, asistente y datos."""
import pytest
from fastapi.testclient import TestClient

GETS = ["/ajustes", "/ajustes/conexion/boursobank", "/ajustes/conexion/revolut",
        "/ajustes/conexion/swile", "/ajustes/saldos", "/ajustes/reparto"]


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _ok(r):
    assert r.status_code == 303, r.text[:500]
    assert "toast=" in r.headers["location"]
    return r


@pytest.mark.parametrize("url", GETS)
def test_paginas_con_datos_de_ejemplo(client, url):
    r = client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


@pytest.mark.parametrize("url", GETS)
def test_paginas_con_base_vacia(empty_client, url):
    r = empty_client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


def test_conexion_desconocida(client):
    assert client.get("/ajustes/conexion/lep").status_code == 404
    assert client.post("/ajustes/conexion/nada", data={}).status_code == 404


def test_estado_honesto(empty_client):
    html = empty_client.get("/ajustes").text
    assert "Conectada" not in html
    assert "Sin conectar" in html          # Boursobank y Revolut esperan a Enable Banking
    assert "Manual" in html                # Swile
    hoja = empty_client.get("/ajustes/conexion/boursobank").text
    assert "Enable Banking" in hoja and "solo lectura" in hoja and "Sin conectar" in hoja
    assert 'type="password"' not in hoja   # nunca se pide la contraseña del banco
    assert "Próximamente" not in hoja      # la conexión ya existe (app/routes/banco.py): se ofrece prepararla
    assert 'href="/banco"' in hoja


def test_saldo_a_mano_y_modo_manual(empty_client):
    from app import repo
    _ok(empty_client.post("/ajustes/conexion/revolut", data={"revolut": "123,45", "manual": "1"},
                          follow_redirects=False))
    acc = repo.account("revolut")
    assert acc["balance_cents"] == 12345 and acc["connection"] == "manual"
    assert "Manual" in empty_client.get("/ajustes").text
    _ok(empty_client.post("/ajustes/conexion/revolut", data={"revolut": "123,45"}, follow_redirects=False))
    acc = repo.account("revolut")
    assert acc["connection"] == "enable_banking" and acc["connection_status"] == "sin_conectar"


def test_boursobank_con_ahorro(empty_client):
    from app import repo
    _ok(empty_client.post("/ajustes/conexion/boursobank",
                          data={"boursobank": "-12,50", "lep": "9.400,00", "livret_a": "1250", "manual": "1"},
                          follow_redirects=False))
    accs = repo.accounts_by_key()
    assert accs["boursobank"]["balance_cents"] == -1250
    assert accs["lep"]["balance_cents"] == 940000
    assert accs["livret_a"]["balance_cents"] == 125000
    r = empty_client.post("/ajustes/conexion/boursobank", data={"lep": "-5"})
    assert r.status_code == 422
    assert empty_client.post("/ajustes/conexion/boursobank", data={"boursobank": "abc"}).status_code == 422
    assert empty_client.post("/ajustes/conexion/boursobank", data={"boursobank": "9" * 400}).status_code == 422


def test_swile(empty_client):
    from app import repo
    _ok(empty_client.post("/ajustes/conexion/swile", data={"swile": "52,30", "allowance": "250"},
                          follow_redirects=False))
    assert repo.account("swile")["balance_cents"] == 5230
    assert repo.account("swile")["monthly_allowance_cents"] == 25000
    assert repo.get_cents("swile_monthly_cents") == 25000
    assert empty_client.post("/ajustes/conexion/swile", data={"swile": "1", "allowance": ""}).status_code == 422


def test_saldos_de_golpe(client):
    from app import repo, seed
    antes = repo.accounts_by_key()
    _ok(client.post("/ajustes/saldos", data={
        "boursobank": "500,00", "revolut": "", "swile": "", "lep": "", "livret_a": ""}, follow_redirects=False))
    despues = repo.accounts_by_key()
    assert despues["boursobank"]["balance_cents"] == 50000
    assert despues["revolut"]["balance_cents"] == antes["revolut"]["balance_cents"]
    # El saldo puesto a mano sobrevive a borrar el ejemplo; el resto no queda fijado.
    seed.clear_demo()
    assert repo.account("boursobank")["balance_cents"] == 50000
    assert client.post("/ajustes/saldos", data={"swile": "-3"}).status_code == 422
    r = client.post("/ajustes/saldos", data={"revolut": "x"})
    assert r.status_code == 422 and 'role="alert"' in r.text


def test_saldos_sin_cambios_no_fija(client):
    import json
    from app import repo
    form = {k: "" for k in repo.ACCOUNT_KEYS}
    accs = repo.accounts_by_key()
    for k in repo.ACCOUNT_KEYS:
        c = accs[k]["balance_cents"]
        form[k] = f"{'-' if c < 0 else ''}{abs(c) // 100},{abs(c) % 100:02d}"
    _ok(client.post("/ajustes/saldos", data=form, follow_redirects=False))
    state = json.loads(repo.get_setting("demo_state"))
    assert not state.get("pinned")


def test_reparto(empty_client):
    from app import repo
    _ok(empty_client.post("/ajustes/reparto", data={
        "salary": "1.600,00", "payday": "27", "mom": "120", "savings": "650", "revolut_weekly": "40",
        "swile_monthly": "210"}, follow_redirects=False))
    assert repo.get_cents("salary_cents") == 160000
    assert repo.get_int("payday") == 27
    assert repo.get_cents("revolut_weekly_cents") == 4000
    assert repo.account("swile")["monthly_allowance_cents"] == 21000
    html = empty_client.get("/ajustes").text
    assert "Te queda de colchón" in html
    for bad in ({"salary": "", "payday": "28"}, {"salary": "1800", "payday": "40"},
                {"salary": "1800", "payday": "28", "mom": "-1"}, {"salary": "1" * 400, "payday": "28"}):
        assert empty_client.post("/ajustes/reparto", data=bad).status_code == 422


def test_clave_nunca_se_muestra(empty_client):
    from app import repo
    clave = "sk-ant-api03-ESTO-ES-SECRETO-1234567890abcd"
    _ok(empty_client.post("/ajustes/asistente", data={"api_key": clave, "model": ""}, follow_redirects=False))
    assert repo.get_setting("anthropic_api_key") == clave
    html = empty_client.get("/ajustes").text
    assert clave not in html and "ESTO-ES-SECRETO" not in html
    assert "abcd" in html and "Quitar" in html
    # Cambiar solo el modelo conserva la clave
    _ok(empty_client.post("/ajustes/asistente", data={"api_key": "", "model": "claude-x-1"}, follow_redirects=False))
    assert repo.get_setting("anthropic_api_key") == clave
    assert repo.get_setting("anthropic_model") == "claude-x-1"
    # Errores: no repinta la clave escrita
    r = empty_client.post("/ajustes/asistente", data={"api_key": "corta", "model": ""})
    assert r.status_code == 422 and 'value="corta"' not in r.text
    assert empty_client.post("/ajustes/asistente", data={"api_key": "", "model": "mal modelo <x>"}).status_code == 422
    _ok(empty_client.post("/ajustes/asistente/quitar", follow_redirects=False))
    assert repo.get_setting("anthropic_api_key") == ""
    assert "Sin clave" in empty_client.get("/ajustes").text


def test_datos_de_ejemplo(empty_client):
    from app import repo
    assert "Cargar" in empty_client.get("/ajustes").text
    _ok(empty_client.post("/ajustes/demo/cargar", follow_redirects=False))
    assert repo.has_demo()
    _ok(empty_client.post("/ajustes/demo/cargar", follow_redirects=False))      # ya cargados: aviso, sin 500
    assert "¿Borrar los datos de ejemplo?" in empty_client.get("/ajustes").text
    _ok(empty_client.post("/ajustes/demo/borrar", follow_redirects=False))
    assert not repo.has_demo()
    _ok(empty_client.post("/ajustes/demo/borrar", follow_redirects=False))
    for url in GETS:
        assert empty_client.get(url).status_code == 200


def test_cambio_y_chat(client):
    from app import repo
    _ok(client.post("/ajustes/cambio", follow_redirects=False))   # sin red en tests: aviso, nunca 500
    repo.add_chat_message("user", "hola")
    assert "1 mensaje" in client.get("/ajustes").text
    _ok(client.post("/ajustes/chat/vaciar", follow_redirects=False))
    assert repo.chat_messages() == []


# ───────────────────────── Asistente: probar conexión e interruptores (Claude simulado) ─────────────────────────
from urllib.parse import unquote_plus as _unq  # noqa: E402

from tests.claude_fake import (KEY, connection_error, fake_claude, set_key, status_error,  # noqa: E402,F401
                               timeout_error)


def test_probar_offline(empty_client, monkeypatch, fake_claude):
    set_key()
    monkeypatch.setenv("HUCHA_OFFLINE", "1")
    r = _ok(empty_client.post("/ajustes/asistente/probar", follow_redirects=False))
    assert "modo sin conexión" in _unq(r.headers["location"]) and "kind=error" in r.headers["location"]
    assert "HUCHA_OFFLINE" not in _unq(r.headers["location"])        # al dueño no se le habla en variables
    assert fake_claude.calls == []
    page = empty_client.get("/ajustes").text
    assert "Sin conexión" in page and KEY not in page and "Funciona" not in page


def test_probar_sin_clave(empty_client, fake_claude):
    r = _ok(empty_client.post("/ajustes/asistente/probar", follow_redirects=False))
    assert "No hay clave" in _unq(r.headers["location"])
    assert fake_claude.calls == []


def test_probar_funciona(empty_client, fake_claude):
    from app import repo
    set_key()
    page = empty_client.get("/ajustes").text
    assert "Clave sin probar" in page and "Probar conexión" in page and KEY not in page
    assert fake_claude.calls == []                      # el GET no prueba nada
    r = _ok(empty_client.post("/ajustes/asistente/probar", follow_redirects=False))
    msg = _unq(r.headers["location"])
    assert "Funciona" in msg and "claude-prueba" in msg and "kind=" not in r.headers["location"]
    p = fake_claude.requests()[0]
    assert p["model"] == "claude-sonnet-5-5" and p["max_tokens"] <= 64
    page = empty_client.get("/ajustes").text
    assert ">Funciona<" in page and KEY not in page
    repo.set_setting("anthropic_model", "claude-haiku-5-5")
    _ok(empty_client.post("/ajustes/asistente/probar", follow_redirects=False))
    assert fake_claude.requests()[-1]["model"] == "claude-haiku-5-5"
    # Guardar otra clave borra el resultado de la prueba anterior
    _ok(empty_client.post("/ajustes/asistente", data={"api_key": "sk-ant-OTRA-CLAVE-DE-PRUEBA-1234", "model": ""},
                          follow_redirects=False))
    assert "Clave sin probar" in empty_client.get("/ajustes").text


@pytest.mark.parametrize("exc,texto", [
    (status_error("AuthenticationError", 401), "La clave no es válida"),
    (status_error("PermissionDeniedError", 403), "no tiene permiso"),
    (status_error("PaymentRequiredError", 402), "no tiene crédito"),
    (status_error("NotFoundError", 404), "El modelo «claude-sonnet-5-5» no existe"),
    (status_error("RateLimitError", 429), "Demasiadas peticiones"),
    (status_error("BadRequestError", 400), "ha rechazado la petición"),
    (status_error("InternalServerError", 500), "tiene problemas"),
    (connection_error(), "¿Hay internet?"),
    (timeout_error(), "ha tardado demasiado"),
    (RuntimeError("boom"), "inesperado"),
])
def test_probar_errores(empty_client, fake_claude, exc, texto, caplog):
    set_key()
    fake_claude.replies = [exc]
    r = _ok(empty_client.post("/ajustes/asistente/probar", follow_redirects=False))
    msg = _unq(r.headers["location"])
    assert texto in msg and msg.count("No funciona") == 1 and "kind=error" in r.headers["location"]
    assert "detalle interno" not in msg and "secreto" not in msg and KEY not in msg
    assert KEY not in caplog.text and "detalle interno" not in caplog.text
    page = empty_client.get("/ajustes").text
    assert ">No funciona<" in page and texto.split("«")[0] in page


def test_interruptores(empty_client):
    from app import repo
    page = empty_client.get("/ajustes").text
    assert 'name="ai_auto_categorize"' in page and 'name="ai_weekly_summary"' in page
    assert "Qué se envía a Anthropic" in page and "se cobra en tu cuenta" in page
    assert 'href="/ajustes/reglas"' in page
    _ok(empty_client.post("/ajustes/asistente/opciones", data={"ai_weekly_summary": "1"}, follow_redirects=False))
    assert repo.get_setting("ai_auto_categorize") == "0" and repo.get_setting("ai_weekly_summary") == "1"
    _ok(empty_client.post("/ajustes/asistente/opciones", data={"ai_auto_categorize": "1"}, follow_redirects=False))
    assert repo.get_setting("ai_auto_categorize") == "1" and repo.get_setting("ai_weekly_summary") == "0"
    _ok(empty_client.post("/ajustes/asistente/opciones", data={"ai_auto_categorize": "x" * 5000},
                          follow_redirects=False))


def test_el_modelo_se_elige_de_una_lista(empty_client):
    from app import ai, repo
    html = empty_client.get("/ajustes").text
    assert '<select' in html and 'name="model"' in html
    for value, _ in ai.OPCIONES_MODELO:
        assert f'value="{value}"' in html
    repo.set_setting("anthropic_model", "claude-haiku-5-5")
    assert 'value="claude-haiku-5-5" selected' in empty_client.get("/ajustes").text
    repo.set_setting("anthropic_model", "claude-otro-9")           # uno escrito antes a mano no se pierde
    assert 'value="claude-otro-9" selected' in empty_client.get("/ajustes").text
    assert ai.model_for("categorizar") == "claude-otro-9"
    repo.set_setting("anthropic_model", "")
    assert ai.model_for("categorizar") == "claude-haiku-5-5" and ai.model_for("chat") == "claude-sonnet-5-5"
