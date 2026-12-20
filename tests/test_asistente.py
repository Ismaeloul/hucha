"""Pregunta a Hucha: pantalla, envío con y sin JavaScript, respuestas locales y camino de Claude (simulado)."""
import types

import pytest

from app import assistant, repo
from app.web import eur

JSON = {"Accept": "application/json"}


# ───────────────────────── pantalla ─────────────────────────

def test_pagina_demo(client):
    r = client.get("/asistente")
    assert r.status_code == 200
    assert 'id="view"' in r.text and "Pregunta a Hucha" in r.text
    assert "Cálculo local" in r.text                      # sin clave
    for s in assistant.SUGERENCIAS:
        assert s in r.text
    assert "Pregúntame por tu dinero" in r.text           # conversación vacía


def test_pagina_vacia(empty_db):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/asistente").status_code == 200
        for q in assistant.SUGERENCIAS + ["hola", "qué tiempo hace", "gastos más grandes", "mi colchón",
                                          "suscripciones", "cuánto he gastado en comida", "saldo", "resumen",
                                          "cuánto tengo en el LEP", "y en Swile?", "Boursobank", "gasto del mes pasado"]:
            r = c.post("/asistente/preguntar", data={"pregunta": q}, headers=JSON)
            assert r.status_code == 200, q
            assert r.json()["html"]
        page = c.get("/asistente")
        assert page.status_code == 200 and "asistente-msg--assistant" in page.text


# ───────────────────────── envío ─────────────────────────

def test_envio_json_guarda_ambos(client):
    r = client.post("/asistente/preguntar", data={"pregunta": "¿Cuánto he gastado este mes?"}, headers=JSON)
    assert r.status_code == 200
    data = r.json()
    assert data["fuente"] == "local" and data["pregunta"] == "¿Cuánto he gastado este mes?"
    total = repo.spend_total()
    assert eur(total) in data["respuesta"]
    msgs = repo.chat_messages()
    assert [m["role"] for m in msgs] == ["user", "assistant"]
    assert "Pregúntame por tu dinero" not in client.get("/asistente").text


def test_envio_sin_js_redirige(client):
    r = client.post("/asistente/preguntar", data={"pregunta": "¿Cuánto llevo ahorrado?"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/asistente")
    # La sugerencia (botón) gana al texto vacío
    r = client.post("/asistente/preguntar", data={"pregunta": "", "sugerencia": "¿Cuánto me deben?"},
                    follow_redirects=False)
    assert r.status_code == 303
    assert repo.chat_messages()[-2]["content"] == "¿Cuánto me deben?"
    page = client.get("/asistente").text
    assert "¿Cuánto llevo ahorrado?" in page and "asistente-cifra" in page


def test_pregunta_vacia(client):
    r = client.post("/asistente/preguntar", data={"pregunta": "   "}, headers=JSON)
    assert r.status_code == 422 and r.json()["error"]
    r = client.post("/asistente/preguntar", data={"pregunta": ""}, follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    assert repo.chat_messages() == []


def test_pregunta_larga_y_html_escapado(client):
    r = client.post("/asistente/preguntar", data={"pregunta": "<script>x</script>" + "a" * 2000}, headers=JSON)
    assert r.status_code == 200
    stored = repo.chat_messages()[0]["content"]
    assert len(stored) == assistant.MAX_QUESTION
    page = client.get("/asistente").text
    assert "<script>x</script>" not in page and "&lt;script&gt;" in page


def test_borrar(client):
    client.post("/asistente/preguntar", data={"pregunta": "hola"}, headers=JSON)
    r = client.post("/asistente/borrar", follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    assert repo.chat_messages() == []


# ───────────────────────── respuestas locales ─────────────────────────

@pytest.mark.parametrize("q,intent", [
    ("¿Cuánto he gastado este mes?", "gasto"),
    ("cuanto he gastado este mes", "gasto"),
    ("¿Cuánto llevo ahorrado?", "ahorro"),
    ("¿En qué se me va el dinero?", "categorias"),
    ("¿Qué me cobran este mes?", "cobros"),
    ("¿Cuánto me deben?", "deben"),
    ("¿Cuánto tengo en Revolut?", "cuenta"),
    ("CUÁNTO TENGO EN SWILE", "cuenta"),
    ("¿Cuánto me cuestan las suscripciones?", "suscripciones"),
    ("¿Cuáles son mis gastos más grandes?", "mayores"),
    ("¿Cuánto he gastado en comida?", "categoria"),
    ("¿Cuál es mi colchón?", "colchon"),
    ("saldos", "saldos"),
    ("Hola", "saludo"),
    ("¿Quién ganó el mundial?", "desconocida"),
])
def test_intenciones(q, intent, empty_db):
    assert assistant.detect(q)[0] == intent


def test_cifras_reales_demo(demo_db):
    t = assistant.local_answer("¿Cuánto llevo ahorrado?")
    assert eur(repo.savings_total()) in t
    t = assistant.local_answer("¿Cuánto tengo en Revolut?")
    rev = repo.account("revolut")
    assert eur(rev["balance_cents"]) in t
    t = assistant.local_answer("¿Cuánto me deben?")
    pending = repo.pending_refunds_cents()
    assert (eur(pending) in t) if pending else ("nadie te debe" in t)
    t = assistant.local_answer("¿Qué me cobran este mes?")
    subs_c, _ = repo.subscription_charges_due(None)
    inst_c, _ = repo.installments_due(None)
    assert (eur(subs_c + inst_c) in t) if (subs_c or inst_c) else ("ningún cobro" in t)


def test_vacio_no_inventa(empty_db):
    assert "aún no tienes gastos" in assistant.local_answer("¿Cuánto he gastado este mes?")
    assert "no puedo decirte" in assistant.local_answer("¿En qué se me va el dinero?")
    assert "nadie te debe" in assistant.local_answer("¿Cuánto me deben?")
    assert "No tienes suscripciones" in assistant.local_answer("suscripciones")
    unknown = assistant.local_answer("¿Quién ganó el mundial?")
    assert "€" not in unknown and "Puedo decirte" in unknown


def test_to_html_escapa():
    html = str(assistant.to_html("Hola **<b>1,00 €</b>**\n- uno\n- dos\n[[aviso]] nota"))
    assert "<b>" not in html and "&lt;b&gt;" in html
    assert "<ul><li>uno</li><li>dos</li></ul>" in html
    assert 'class="asistente-aviso"' in html


# ───────────────────────── Claude (simulado, nunca una petición real) ─────────────────────────

class _FakeAnthropic:
    """Sustituye anthropic.Anthropic: guarda la petición y devuelve una respuesta fija."""
    calls: list = []
    behaviour = "ok"

    def __init__(self, **kwargs):
        _FakeAnthropic.calls.append(("init", kwargs))
        create = self._create
        self.messages = types.SimpleNamespace(create=create)
        self.beta = types.SimpleNamespace(messages=types.SimpleNamespace(create=create))

    @staticmethod
    def _create(**params):
        _FakeAnthropic.calls.append(("create", params))
        if _FakeAnthropic.behaviour == "error":
            import anthropic
            import httpx2
            raise anthropic.APIConnectionError(request=httpx2.Request("POST", "https://api.invalid"))
        if _FakeAnthropic.behaviour == "refusal":
            return types.SimpleNamespace(stop_reason="refusal", content=[])
        return types.SimpleNamespace(stop_reason="end_turn", content=[
            types.SimpleNamespace(type="thinking", thinking=""),
            types.SimpleNamespace(type="text", text="Llevas **12,00 €**."),
        ])


@pytest.fixture()
def claude(monkeypatch, demo_db):
    import anthropic
    monkeypatch.setattr(anthropic, "Anthropic", _FakeAnthropic)
    monkeypatch.delenv("HUCHA_OFFLINE", raising=False)
    _FakeAnthropic.calls = []
    _FakeAnthropic.behaviour = "ok"
    repo.set_setting("anthropic_api_key", "sk-ant-PRUEBA-SECRETA")
    return _FakeAnthropic


def test_claude_ok(claude):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        page = c.get("/asistente").text
        assert "Claude" in page and "sk-ant-PRUEBA-SECRETA" not in page
        r = c.post("/asistente/preguntar", data={"pregunta": "¿Cuánto he gastado?"}, headers=JSON)
        assert r.status_code == 200
        data = r.json()
        assert data["fuente"] == "claude" and "12,00 €" in data["html"]
        assert "sk-ant-PRUEBA-SECRETA" not in r.text
    init = [k for name, k in claude.calls if name == "init"][0]
    assert init["api_key"] == "sk-ant-PRUEBA-SECRETA" and init["timeout"] <= 30
    params = [p for name, p in claude.calls if name == "create"][0]
    assert params["model"] == "claude-sonnet-5-5"
    assert params["fallbacks"] == "default"
    last = params["messages"][-1]
    assert last["role"] == "user" and "<datos>" in last["content"] and "¿Cuánto he gastado?" in last["content"]
    assert "sk-ant" not in str(params["messages"]) + params["system"]
    assert "Revolut" in last["content"] and "Últimos movimientos" in last["content"]


def test_claude_modelo_ajuste(claude):
    repo.set_setting("anthropic_model", "claude-haiku-4-5")
    text, source = assistant.answer("hola")
    assert source == "claude"
    params = [p for name, p in claude.calls if name == "create"][0]
    assert params["model"] == "claude-haiku-4-5"
    assert "fallbacks" not in params and "output_config" not in params


@pytest.mark.parametrize("behaviour", ["error", "refusal"])
def test_claude_falla_respuesta_local(claude, behaviour, caplog):
    claude.behaviour = behaviour
    text, source = assistant.answer("¿Cuánto llevo ahorrado?")
    assert source == "local"
    assert eur(repo.savings_total()) in text
    assert assistant.AVISO_CLAUDE in text
    assert "sk-ant-PRUEBA-SECRETA" not in caplog.text
    html = str(assistant.to_html(text))
    assert "asistente-aviso" in html


def test_offline_no_toca_la_red(claude, monkeypatch):
    monkeypatch.setenv("HUCHA_OFFLINE", "1")
    assert assistant.mode() == "local"
    text, source = assistant.answer("¿Cuánto llevo ahorrado?")
    assert source == "local" and claude.calls == []
    assert assistant.AVISO_CLAUDE not in text


def test_resumen_vacio_no_falla(empty_db):
    s = assistant.figures_summary()
    assert "No hay movimientos guardados." in s
