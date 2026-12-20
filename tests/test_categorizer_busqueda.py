"""Categorizar de verdad: tipo de comercio del banco (MCC), memoria de lo que Claude no supo,
búsqueda en internet en segundo plano (simulada), tope de búsquedas, coste y tarjeta de Movimientos.
Todos los comercios y cifras son inventados."""
import json
from datetime import date, timedelta
from urllib.parse import unquote_plus

import pytest
from fastapi.testclient import TestClient

from app import ai, categorizer, db, repo
from tests.claude_fake import (KEY, categorize_reply, connection_error, fake_claude, search_message,  # noqa: F401
                               search_reply, set_key)


def _gasto(desc, cents=1250, raw=None, mcc=None, code=None, ext=None, when="2026-12-10"):
    tx = repo.add_transaction("revolut", cents, desc, when=when, kind="gasto")
    with db.connect() as con:
        con.execute("UPDATE transactions SET raw_description = ?, bank_mcc = ?, bank_code = ?,"
                    " external_id = IFNULL(?, external_id) WHERE id = ?", (raw, mcc, code, ext, tx))
    return tx


def _tarjeta(desc, n, **kw):
    """Un pago con tarjeta como los que llegan del banco."""
    return _gasto(desc, raw=kw.pop("raw", desc), code="CARD_PAYMENT", ext=f"eb:prueba:{n}", **kw)


def _row(tx_id):
    with db.connect() as con:
        r = con.execute("SELECT t.category_source, c.key FROM transactions t LEFT JOIN categories c"
                        " ON c.id = t.category_id WHERE t.id = ?", (tx_id,)).fetchone()
    return r["key"], r["category_source"]


def _rules():
    return {r["pattern"]: (r["category_key"], r["source"], r["source_label"]) for r in categorizer.rules()}


def _memory():
    return json.loads(repo.get_setting(categorizer.UNKNOWN_SETTING, "{}"))


@pytest.fixture()
def en_el_acto(monkeypatch):
    """La búsqueda «en segundo plano» se hace en el acto, dentro de la misma llamada."""
    monkeypatch.setattr(categorizer, "_spawn", lambda work: work())


@pytest.fixture()
def cola(monkeypatch):
    """La búsqueda se queda sin empezar; el test la lanza cuando quiere con `cola.pop()()`."""
    works = []
    monkeypatch.setattr(categorizer, "_spawn", works.append)
    yield works
    for work in works:            # nada se queda «buscando» para el test siguiente
        work()


def _buscar(**kw):
    return categorizer.categorize_pending(search=True, **kw)


# ───────────────────────── nombre corto con cifras ─────────────────────────

def test_nombre_de_tres_signos(empty_db):
    assert categorizer.merchant_key("Z9K") == "z9k" and categorizer.merchant_key("B12") == "b12"
    # Solo cuando es todo lo que hay: una referencia junto a otras cosas sigue siendo ruido.
    assert categorizer.merchant_key("CB 1234 09/12 14:32") == "" and categorizer.merchant_key("A123") == ""
    assert categorizer.merchant_key("Bar X12") == "bar"
    # Con clave, ya puede tener regla: antes ni la del dueño servía para ese comercio.
    mio = _tarjeta("Z9K", 1)
    repo.update_transaction(mio, category="comida")
    categorizer.learn(mio, "comida")
    tx = _tarjeta("Z9K", 2)
    assert categorizer.categorize_pending(use_claude=False)["reglas"] == 1
    assert _row(tx) == ("comida", "regla")


# ───────────────────────── tipo de comercio del banco ─────────────────────────

@pytest.mark.parametrize("mcc,cat", [
    ("5812", "comida"), ("5814", "comida"), ("5813", "comida"), ("5462", "comida"), ("5411", "comida"),
    ("5541", "transporte"), ("7523", "transporte"), ("4784", "transporte"), ("4121", "transporte"),
    ("4112", "transporte"), ("4511", "transporte"), ("3007", "transporte"), ("4111", "transporte"),
    ("5912", "salud"), ("8011", "salud"), ("8021", "salud"), ("8043", "salud"),
    ("5651", "ropa"), ("5661", "ropa"),
    ("7832", "ocio"), ("7933", "ocio"), ("7994", "ocio"), ("7996", "ocio"),
    ("5712", "hogar"), ("5200", "hogar"), ("4900", "hogar"), ("4814", "hogar"),
    # Sin entrada: apuestas, grandes almacenes, hoteles, tiendas varias, cosas digitales.
    ("7995", None), ("5311", None), ("3501", None), ("7011", None), ("5999", None), ("5815", None),
    (None, None), ("", None), ("581", None), ("58120", None), ("abcd", None), (5812, "comida"),
])
def test_tabla_mcc(mcc, cat):
    assert categorizer.mcc_category(mcc) == cat


def test_tabla_mcc_solo_categorias_que_existen(empty_db):
    keys = {c["key"] for c in repo.categories()}
    assert set(categorizer.MCC_CATEGORIES.values()) <= keys
    assert all(len(code) == 4 and code.isdigit() for code in categorizer.MCC_CATEGORIES)


def test_mcc_categoriza_y_ensena_la_regla(empty_db):
    a = _tarjeta("Chez Zorba Lyon", 1, mcc="5812")
    viejo = _tarjeta("Chez Zorba Lyon", 2)                    # de antes: el banco no dio el tipo
    sin_tabla = _tarjeta("Almacenes Trueno", 3, mcc="5311")
    r = categorizer.categorize_pending(use_claude=False)
    # «mcc» cuenta solo el pago cuyo propio tipo decidió; el otro sale por la regla aprendida.
    assert r["mcc"] == 1 and r["reglas"] == 1 and r["sin_categoria"] == 1
    assert _row(a) == ("comida", "mcc")
    # Lo que enseñó el banco vale para los otros gastos de ese comercio, y lo dice.
    assert _row(viejo) == ("comida", "mcc") and _row(sin_tabla) == (None, None)
    assert _rules() == {"chez zorba": ("comida", "claude", "Por el tipo de comercio que dice el banco")}
    assert categorizer.SOURCE_LABELS["mcc"] == "Por el tipo de comercio que dice el banco"


def test_mcc_precedencia(empty_db):
    # La regla del dueño manda sobre el tipo de comercio...
    mio = _tarjeta("Gasolinera Pico", 1, mcc="5541")
    categorizer.learn(mio, "familia")
    otro = _tarjeta("Gasolinera Pico", 2, mcc="5541")
    # ...y el tipo de comercio manda sobre el diccionario incluido y sobre lo que dijo Claude.
    super_gasolina = _tarjeta("Carrefour Station", 3, mcc="5541")
    with db.connect() as con:
        cat = con.execute("SELECT id FROM categories WHERE key = 'ocio'").fetchone()[0]
        con.execute("INSERT INTO category_rules (pattern, category_id, source) VALUES ('bar luna', ?, 'claude')", (cat,))
    bar = _tarjeta("Bar Luna", 4, mcc="5813")
    r = categorizer.categorize_pending(use_claude=False)
    assert r["reglas"] == 1 and r["mcc"] == 2
    assert _row(otro) == ("familia", "regla")
    assert _row(super_gasolina) == ("transporte", "mcc") and _row(bar) == ("comida", "mcc")
    # No pisa la regla que ya había para ese comercio.
    assert _rules()["bar luna"][0] == "ocio"


def test_el_dueno_corrige_lo_del_mcc(empty_db):
    a = _tarjeta("Chez Zorba", 1, mcc="5812")
    b = _tarjeta("Chez Zorba", 2, mcc="5812")
    categorizer.categorize_pending(use_claude=False)
    assert _row(a) == ("comida", "mcc")
    repo.update_transaction(a, category="ocio")
    assert categorizer.learn(a, "ocio") == 1
    assert _row(a) == ("ocio", "manual") and _row(b) == ("ocio", "regla")
    assert _rules() == {"chez zorba": ("ocio", "manual", "Aprendida de ti")}
    # Un gasto nuevo con su tipo de comercio ya sigue la regla del dueño.
    c = _tarjeta("Chez Zorba", 3, mcc="5812")
    categorizer.categorize_pending(use_claude=False)
    assert _row(c) == ("ocio", "regla")


# ───────────────────────── qué sale para buscar ─────────────────────────

def test_texto_para_buscar(empty_db):
    largo = _tarjeta("Salon Recreativo Trueno Azul Gran Via Madrid", 1,
                     raw="CARTE 03/12/26 SALON RECREATIVO TRUENO AZUL GRAN VIA MADRID CB*1234 45,10 EUR")
    with db.connect() as con:
        row = con.execute("SELECT * FROM transactions WHERE id = ?", (largo,)).fetchone()
    assert categorizer.claude_text_for(row) == "salon recreativo trueno azul gran"       # la clave, recortada
    assert categorizer.search_text_for(row) == "salon recreativo trueno azul gran via madrid"
    assert categorizer.search_text("Bazar Variado VALENCIA 45,10 EUR 03/12 CB*1234") == "bazar variado valencia"
    assert categorizer.search_text("12345678 03/12") == ""
    # La puerta es la de siempre: de una transferencia no sale nada, tampoco para buscar.
    for desc, raw, code in [("To Marie Dupont", "To Marie Dupont", "TRANSFER"),
                            ("Marie Dupont", "VIR SEPA MARIE DUPONT", None),
                            ("Marie Dupont", "Marie Dupont", None)]:
        assert categorizer.search_text_for({"description": desc, "raw_description": raw, "bank_code": code,
                                            "external_id": "eb:prueba:9"}) == ""


# ───────────────────────── memoria de «sin respuesta» ─────────────────────────

def test_memoria_formato_antiguo(empty_db):
    repo.set_setting(categorizer.UNKNOWN_SETTING, json.dumps(["bazar variado", "otra cosa"]))
    assert categorizer._memory() == {"bazar variado": {"t": "", "e": "simple"}, "otra cosa": {"t": "", "e": "simple"}}
    for raro in ["", "no es json", "3", '{"x": 1}', '["a", 2, null]']:
        repo.set_setting(categorizer.UNKNOWN_SETTING, raro)
        assert isinstance(categorizer._memory(), dict)


def test_la_lista_antigua_se_busca_entera(empty_db, fake_claude, en_el_acto):
    """Lo que estaba apuntado como «Claude no lo sabe» ya no es para siempre: al pulsar el botón
    se vuelve a preguntar y, lo que siga sin saberse, se busca."""
    set_key()
    a = _tarjeta("Bazar Variado Valencia", 1)
    b = _tarjeta("Trueno Azul", 2)
    repo.set_setting(categorizer.UNKNOWN_SETTING, json.dumps(["bazar variado", "trueno azul"]))
    # Sin pulsar el botón (la sincronización): ni se repite la pregunta ni se busca.
    r = categorizer.categorize_pending()
    assert r["claude_estado"] == "sin_pendientes" and fake_claude.requests() == []
    fake_claude.replies = [categorize_reply({"bazar variado": "desconocida", "trueno azul": "desconocida"}),
                           search_reply({1: "ocio", 2: "otros"})]       # el más reciente va primero
    r = _buscar()
    assert r["claude"] == 0 and r["buscando"] == 2 and r["error"] is None
    assert _row(a) == ("otros", "busqueda") and _row(b) == ("ocio", "busqueda")
    assert _rules() == {"bazar variado": ("otros", "claude", "Buscada en internet"),
                        "trueno azul": ("ocio", "claude", "Buscada en internet")}
    assert _memory() == {}
    assert categorizer.SOURCE_LABELS["busqueda"] == "Buscado en internet"


# ───────────────────────── la búsqueda ─────────────────────────

def test_busqueda_peticion_y_resultado(empty_db, fake_claude, en_el_acto):
    set_key()
    a = _tarjeta("Trueno Azul Madrid", 1, cents=4510, raw="CARD 03/12 TRUENO AZUL MADRID 45,10 EUR")
    a2 = _tarjeta("Trueno Azul Madrid", 2)
    b = _tarjeta("Bazar Variado Valencia", 3)
    persona = _gasto("Marie Dupont", raw="VIR SEPA MARIE DUPONT", ext="eb:prueba:4")
    lidl = _tarjeta("Lidl", 5)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida", "bazar variado": "desconocida"}),
                           search_reply({1: "ocio", 2: "desconocida"}, input_tokens=20000, output_tokens=500)]
    r = _buscar()
    assert (r["reglas"], r["mcc"], r["claude"], r["buscando"], r["no_enviados"]) == (1, 0, 0, 2, 1)
    assert _row(a) == ("ocio", "busqueda") and _row(a2) == ("ocio", "busqueda")
    assert _row(b) == (None, None) and _row(persona) == (None, None) and _row(lidl) == ("comida", "regla")

    plain, search = fake_claude.requests()
    assert plain["model"] == "claude-haiku-5-5" and "tools" not in plain
    # La petición de búsqueda: modelo de la tarea «buscar», la herramienta tal como la documenta
    # Anthropic, con tope de búsquedas y SIN `user_location`: Ajustes promete que solo sale el
    # nombre del comercio con su ciudad (ni el país ni la zona horaria del dueño).
    assert search["model"] == ai.MODELOS["buscar"] == "claude-sonnet-5-5"
    assert search["tools"] == [{"type": "web_search_20260318", "name": "web_search", "max_uses": 4,
                                "allowed_callers": ["direct"]}]
    assert "user_location" not in ai.web_search_tool(3)
    assert "format" not in search.get("output_config", {})          # las citas no admiten salida con esquema
    sent = json.dumps([search["system"], search["messages"]], ensure_ascii=False).lower()
    # Sale el nombre con su ciudad, el comercio con más gastos primero, y nada más.
    assert "#1: trueno azul madrid" in sent and "#2: bazar variado valencia" in sent
    for secreto in ["45,10", "4510", "03/12", "2026", "marie", "dupont", "lidl", "revolut", KEY.lower()]:
        assert secreto not in sent
    for req in (plain, search):
        whole = json.dumps(req, ensure_ascii=False).lower()
        assert "marie" not in whole and "45,10" not in whole and "4510" not in whole and KEY.lower() not in whole

    # Lo encontrado se olvida de la memoria; lo no encontrado queda apuntado como buscado hoy.
    assert _memory() == {"bazar variado": {"t": date.today().isoformat(), "e": "busqueda"}}
    state = categorizer.run_state()
    assert state["estado"] == "hecho" and state["comercios"] == 2 and state["hechos"] == 2
    assert (state["encontrados"], state["no_encontrados"], state["sin_buscar"], state["busqueda"]) == (1, 1, 0, 2)
    assert state["busquedas"] == 2 and state["tokens_entrada"] == 20000 and state["tokens_salida"] == 500
    # 2 búsquedas a 10 $ el millar + tokens de Sonnet (2 $ y 10 $ por millón).
    assert state["coste_usd"] == pytest.approx(0.02 + 0.04 + 0.005, abs=1e-4)
    assert ai.WEB_SEARCH_USD_POR_1000 == 10.0
    # En el estado guardado solo hay cifras: ningún nombre de comercio.
    stored = repo.get_setting(categorizer.STATE_SETTING).lower()
    assert "trueno" not in stored and "bazar" not in stored

    card = categorizer.card_state()
    text = " ".join(card["lines"])
    assert not card["running"] and card["retry"]
    assert "1 por reglas" in text and "2 tras buscar en internet" in text
    assert "he encontrado 1 de 2 comercios; 1 sin encontrar." in text
    assert "1 gasto no se envía a Claude porque es una transferencia o no trae nombre de comercio" in text
    assert "los pagos con tarjeta sí se envían" in text
    assert "unas 2 búsquedas" in text and "0,07 $" in text


def test_no_encontrado_espera_30_dias_o_volver_a_intentar(empty_db, fake_claude, en_el_acto, monkeypatch):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), search_reply({1: "desconocida"})]
    assert _buscar()["buscando"] == 1 and _row(tx) == (None, None)
    # Pulsar otra vez no gasta nada: ya se buscó.
    fake_claude.calls.clear()
    r = _buscar()
    assert fake_claude.requests() == [] and r["buscando"] == 0 and r["en_espera"] == 1
    assert "1 comercio ya se buscó sin éxito" in categorizer.summary_toast(r)[0]
    assert "no se vuelve a buscar hasta dentro de 30 días" in " ".join(categorizer.card_state()["lines"])
    # Ni la sincronización.
    categorizer.categorize_pending()
    assert fake_claude.requests() == []
    # «Volver a intentar» sí.
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), search_reply({1: "ocio"})]
    r = _buscar(retry=True)
    assert r["buscando"] == 1 and _row(tx) == ("ocio", "busqueda") and _memory() == {}


def test_pasados_30_dias_se_vuelve_a_preguntar(empty_db, fake_claude, en_el_acto):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    hace = lambda days: (date.today() - timedelta(days=days)).isoformat()  # noqa: E731
    repo.set_setting(categorizer.UNKNOWN_SETTING, json.dumps({"trueno azul": {"t": hace(29), "e": "busqueda"}}))
    assert _buscar()["en_espera"] == 1 and fake_claude.requests() == []
    repo.set_setting(categorizer.UNKNOWN_SETTING, json.dumps({"trueno azul": {"t": hace(30), "e": "busqueda"}}))
    fake_claude.replies = [categorize_reply({"trueno azul": "ocio"})]
    r = _buscar()
    assert r["claude"] == 1 and r["buscando"] == 0 and _row(tx) == ("ocio", "claude") and _memory() == {}


def test_tope_de_busquedas_por_pulsacion(empty_db, fake_claude, en_el_acto, monkeypatch):
    set_key()
    monkeypatch.setattr(categorizer, "SEARCH_MAX_PER_RUN", 5)
    monkeypatch.setattr(categorizer, "SEARCH_BATCH", 2)
    names = ["alfa", "beta", "gamma", "delta", "epsilon", "dseta", "eta", "zeta"]
    txs = [_tarjeta(f"Local {name}", i) for i, name in enumerate(names)]
    fake_claude.replies = [categorize_reply({})]              # no contesta ninguno: todos a buscar

    def contesta(params):                                     # gasta todas las búsquedas que le dejan
        uses = params["tools"][0]["max_uses"]
        n = params["messages"][0]["content"].count("#")
        return search_reply({i + 1: "ocio" for i in range(n)},
                            searches=[("q", [("https://ejemplo.invalid", "t")])] * uses)
    fake_claude.default = contesta
    r = _buscar()
    assert r["buscando"] == 8
    searches = [p for p in fake_claude.requests() if p.get("tools")]
    # 2 comercios x 2 búsquedas, luego otras 4 no caben: queda 1 búsqueda -> 1 comercio con tope 1.
    assert [p["tools"][0]["max_uses"] for p in searches] == [4, 1]
    state = categorizer.run_state()
    assert state["busquedas"] == 5 <= categorizer.SEARCH_MAX_PER_RUN
    assert state["encontrados"] == 3 and state["sin_buscar"] == 5 and state["hechos"] == 3
    assert sum(_row(t)[0] == "ocio" for t in txs) == 3
    assert "Quedan 5 por buscar" in " ".join(categorizer.card_state()["lines"])
    # La siguiente pulsación sigue con los que faltan.
    fake_claude.calls.clear()
    fake_claude.replies = [categorize_reply({})]
    assert _buscar()["buscando"] == 5
    assert sum(_row(t)[0] == "ocio" for t in txs) == 6


def test_sin_contador_se_cuenta_el_tope(empty_db, fake_claude, en_el_acto):
    """Si la respuesta no dice cuántas búsquedas ha hecho, se da por gastado todo lo permitido."""
    from tests.claude_fake import message
    set_key()
    _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), message("#1 = ocio")]
    _buscar()
    assert categorizer.run_state()["busquedas"] == categorizer.SEARCH_PER_MERCHANT


def test_turno_en_pausa_se_reanuda(empty_db, fake_claude, en_el_acto):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    paused = search_message("", searches=[("trueno azul", [("https://ejemplo.invalid/a", "A")])],
                            stop_reason="pause_turn", input_tokens=1000, output_tokens=10)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), paused,
                           search_reply({1: "ocio"}, input_tokens=3000, output_tokens=40)]
    _buscar()
    assert _row(tx) == ("ocio", "busqueda")
    _plain, first, second = fake_claude.requests()
    assert [m["role"] for m in first["messages"]] == ["user"]
    # Se reenvía tal cual lo que devolvió el servidor, sin añadir ningún mensaje del usuario.
    assert [m["role"] for m in second["messages"]] == ["user", "assistant"]
    assert second["messages"][1]["content"] is paused.content
    # El tope es de todo el turno: la reanudación sale solo con las búsquedas que quedan.
    assert first["tools"][0]["max_uses"] == 2 and second["tools"][0]["max_uses"] == 1
    assert {k: v for k, v in second["tools"][0].items() if k != "max_uses"} == \
        {k: v for k, v in first["tools"][0].items() if k != "max_uses"}
    state = categorizer.run_state()
    assert state["busquedas"] == 2 and state["tokens_entrada"] == 4000 and state["tokens_salida"] == 50


def test_turno_que_no_sale_de_la_pausa(empty_db, fake_claude, en_el_acto):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"})]
    fake_claude.default = lambda params: search_message("", stop_reason="pause_turn")
    _buscar()
    assert len(fake_claude.requests()) == 1 + ai.MAX_PAUSAS + 1
    state = categorizer.run_state()
    assert state["estado"] == "hecho" and "no ha terminado a tiempo" in state["error"]
    assert _row(tx) == (None, None) and _memory()["trueno azul"]["e"] == "simple"      # sigue por buscar


@pytest.mark.parametrize("reply", [connection_error(), ValueError("x"), "texto sin respuestas",
                                   search_message("No he podido buscar.", errors=["too_many_requests"],
                                                  stop_reason="max_tokens")])
def test_busqueda_que_falla_no_pierde_nada(empty_db, fake_claude, en_el_acto, reply):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), reply]
    r = _buscar()                                             # nunca lanza
    assert r["buscando"] == 1 and _row(tx) == (None, None)
    state = categorizer.run_state()
    assert state["estado"] == "hecho" and not categorizer._search_active.is_set()
    if isinstance(reply, BaseException):
        assert state["error"] and state["sin_buscar"] == 1 and _memory()["trueno azul"]["e"] == "simple"
        assert "Claude no ha funcionado" in " ".join(categorizer.card_state()["lines"])
    elif isinstance(reply, str):
        # Contestó entera sin decir nada de ese comercio: buscado y no encontrado.
        assert state["no_encontrados"] == 1 and _memory()["trueno azul"]["e"] == "busqueda"
    else:
        # Respuesta cortada: no se da por buscado.
        assert state["sin_buscar"] == 1 and _memory()["trueno azul"]["e"] == "simple"
        assert state["busquedas"] == 0                        # las búsquedas con error no se cobran
    # Se puede volver a pulsar.
    assert categorizer._search_lock.acquire(blocking=False)
    categorizer._search_lock.release()


def test_si_falla_la_primera_pasada_no_se_busca(empty_db, fake_claude, en_el_acto):
    set_key()
    _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [connection_error()]
    r = _buscar()
    assert r["claude_estado"] == "fallo" and r["buscando"] == 0 and len(fake_claude.requests()) == 1
    assert categorizer.run_state()["error"]


def test_nunca_dos_busquedas_a_la_vez(empty_db, fake_claude, cola):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"})]
    r = _buscar()
    assert r["buscando"] == 1 and len(cola) == 1
    card = categorizer.card_state()
    assert card["running"] and not card["retry"]
    assert "Buscando 1 comercio en internet… (0 de 1)" in " ".join(card["lines"])
    assert "Buscando 1 comercio en internet" in categorizer.summary_toast(r)[0]
    # Otra pulsación (o la sincronización) mientras tanto: ni otra búsqueda ni otra pregunta.
    for again in (_buscar(), _buscar(retry=True), categorizer.categorize_pending()):
        assert again["buscando"] == 0 and again["claude_estado"] in ("ocupado", "sin_pendientes")
    assert len(cola) == 1 and len(fake_claude.requests()) == 1
    assert categorizer.run_state()["estado"] == "buscando"      # no se ha pisado el avance
    # El gasto se categoriza a mano mientras tanto: ya no se gasta una búsqueda en él.
    repo.update_transaction(tx, category="ocio")
    cola.pop()()
    assert len(fake_claude.requests()) == 1
    state = categorizer.run_state()
    assert state["estado"] == "hecho" and state["busquedas"] == 0 and state["sin_buscar"] == 0


def test_busqueda_interrumpida_por_un_reinicio(empty_db):
    repo.set_setting(categorizer.STATE_SETTING, json.dumps({"estado": "buscando", "comercios": 4, "hechos": 1,
                                                            "encontrados": 1}))
    assert categorizer.run_state()["estado"] == "interrumpido"
    card = categorizer.card_state()
    assert not card["running"] and "Se quedó a medias" in " ".join(card["lines"])
    for raro in ["", "x", "[]", "3", '{"estado": 5, "reglas": "muchas", "comercios": -3}']:
        repo.set_setting(categorizer.STATE_SETTING, raro)
        categorizer.card_state()                               # nunca rompe la pantalla


def test_sin_clave_no_se_busca(empty_db, fake_claude, en_el_acto):
    _tarjeta("Trueno Azul", 1)
    r = _buscar()
    assert r["claude_estado"] == "sin_clave" and r["buscando"] == 0 and fake_claude.calls == []
    assert categorizer.card_state() is None or not categorizer.card_state()["running"]


def test_coste(empty_db):
    assert ai.cost_usd("claude-sonnet-5-5", 1_000_000, 100_000, 40) == pytest.approx(0.40 + 2.0 + 1.0)
    assert ai.cost_usd("claude-haiku-5-5", 1_000_000, 0, 0) == pytest.approx(0.10)
    assert ai.cost_usd("modelo-desconocido", 1_000_000, 1_000_000, 3) == pytest.approx(0.03)
    assert ai.usage_of(object()) == {"entrada": 0, "salida": 0, "busquedas": None}
    assert ai.search_errors(search_message("x", errors=["max_uses_exceeded", "unavailable"],
                                           searches=[("q", [])])) == ["max_uses_exceeded", "unavailable"]


# ───────────────────────── el botón y la tarjeta ─────────────────────────

@pytest.fixture()
def cliente(empty_db):
    from app.main import app
    return TestClient(app)


def _pulsar(client, **data):
    r = client.post("/movimientos/categorizar", data=data, follow_redirects=False)
    assert r.status_code == 303
    return unquote_plus(r.headers["location"])


def test_boton_busca_y_la_tarjeta_lo_cuenta(cliente, fake_claude, cola):
    set_key()
    tx = _tarjeta("Trueno Azul Madrid", 1)
    otro = _tarjeta("Bazar Variado", 2)
    _gasto("Marie Dupont", raw="VIR SEPA MARIE DUPONT", ext="eb:prueba:3")
    # Con los mismos gastos cada uno, se buscan en el orden de la lista: el más reciente primero.
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida", "bazar variado": "desconocida"}),
                           search_reply({1: "desconocida", 2: "ocio"})]
    toast = _pulsar(cliente)
    assert "3 sin categoría." in toast and "Buscando 2 comercios en internet" in toast
    # Mientras busca: la tarjeta lo dice, sin botón, y la pantalla se vuelve a pedir sola.
    page = cliente.get("/movimientos").text
    assert "Buscando 2 comercios en internet… (0 de 2)" in page and 'data-categorizar="buscando"' in page
    assert 'action="/movimientos/categorizar"' not in page and "Hucha.refresh()" in page
    cola.pop()()
    page = cliente.get("/movimientos").text
    assert 'data-categorizar="hecho"' in page and "Hucha.refresh()" not in page
    assert "2 gastos sin categoría" in page and "1 tras buscar en internet" in page
    assert "he encontrado 1 de 2 comercios; 1 sin encontrar." in page
    assert "1 gasto no se envía a Claude" in page and "unas 2 búsquedas" in page
    assert "Ver los que quedan" in page and "categoria=sin_categoria" in page
    assert "Volver a intentar" in page and 'name="reintentar" value="1"' in page
    assert KEY not in page
    detail = cliente.get(f"/movimientos/{tx}").text
    assert "Buscado en internet" in detail
    assert "Buscada en internet" in cliente.get("/ajustes/reglas").text
    # El dueño lo corrige: manda él y se aprende la regla.
    r = cliente.post(f"/movimientos/{tx}/categoria", data={"category": "familia"}, follow_redirects=False)
    assert r.status_code == 303 and _row(tx) == ("familia", "manual")
    assert _rules()["trueno azul"] == ("familia", "manual", "Aprendida de ti")
    # «Volver a intentar» busca otra vez el que no se encontró.
    fake_claude.replies = [categorize_reply({"bazar variado": "desconocida"}), search_reply({1: "otros"})]
    assert "Buscando 1 comercio en internet" in _pulsar(cliente, reintentar="1")
    cola.pop()()
    assert _row(otro) == ("otros", "busqueda")
    assert "Volver a intentar" not in cliente.get("/movimientos").text


def test_tarjeta_por_tipo_de_comercio(cliente):
    tx = _tarjeta("Chez Zorba", 1, mcc="5812")
    resto = _tarjeta("Almacenes Trueno", 2, mcc="5311")
    toast = _pulsar(cliente)
    assert "1 por el tipo de comercio del banco, 1 sin categoría." in toast and "Claude no se ha usado" in toast
    page = cliente.get("/movimientos").text
    assert "1 por el tipo de comercio que dice el banco" in page and "1 gasto sin categoría" in page
    assert "Por el tipo de comercio que dice el banco" in cliente.get(f"/movimientos/{tx}").text
    assert _row(resto) == (None, None)


def test_ajustes_dice_que_se_busca_en_internet(cliente):
    page = cliente.get("/ajustes").text
    assert "Qué se envía a Anthropic" in page and "lo busca en internet" in page
    assert "con su ciudad" in page and "nunca transferencias" in page
    assert f"Nunca se hacen más de {categorizer.SEARCH_MAX_PER_RUN} búsquedas por pulsación" in page
    assert "lo que apuntas a mano no se busca nunca" in page and "lo que Claude lee de los resultados" in page


# ───────────────────────── revisión final: lo que no debe volver a pasar ─────────────────────────

def _fila(tx_id):
    with db.connect() as con:
        return con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()


def test_para_buscar_no_sale_el_texto_original_del_banco(empty_db):
    """El texto del banco lleva palabras que no son del comercio (el titular, el formato): para
    buscar sale solo el nombre que ve el dueño."""
    gimnasio = _gasto("Gimnasio Titan", raw="PRLV SEPA GIMNASIO TITAN MME QUINTANILLA MARIPAZ CONTRAT ABO",
                      code="PRLV", ext="eb:prueba:1")
    bazar = _tarjeta("Bazar Lumen Toledo", 2, raw="CARTE 09/12/26 BAZAR LUMEN TOLEDO CB*1234 QUINTANILLA M")
    vales = _gasto("Chez Zorba", raw="Chez Zorba | Paiement | Carte | Titres restaurant", ext="sw:prueba:3")
    sin_descripcion = _gasto("", raw="CARTE 09/12/26 LOCAL ALFA BETA GAMMA DELTA EPSILON DSETA TOLEDO",
                             code="CARD_PAYMENT", ext="eb:prueba:4")
    assert categorizer.search_text_for(_fila(gimnasio)) == "gimnasio titan"
    assert categorizer.search_text_for(_fila(bazar)) == "bazar lumen toledo"           # la ciudad sí
    assert categorizer.search_text_for(_fila(vales)) == "chez zorba"
    # Sin descripción solo queda el texto del banco: sale la clave corta, no el texto alargado.
    assert categorizer.search_text_for(_fila(sin_descripcion)) == categorizer.claude_text_for(_fila(sin_descripcion))
    groups, _ = categorizer._groups([_fila(t) for t in (gimnasio, bazar, vales, sin_descripcion)])
    todo = " ".join(g["text"] for g in groups.values())
    for palabra in ("quintanilla", "maripaz", "contrat", "paiement", "titres", "mme"):
        assert palabra not in todo


def test_lo_escrito_a_mano_no_se_busca_en_internet(empty_db, fake_claude, en_el_acto):
    """Lo que el dueño escribe puede ser el nombre de una persona: se pregunta a Claude por el
    nombre, como siempre, pero nunca se lleva a un buscador."""
    set_key()
    a = _gasto("Dr Anselmo Villaverde consulta")
    b = _gasto("Cena cumple Maripaz Quintanilla")
    assert categorizer.search_text_for(_fila(a)) == "" and categorizer.claude_text_for(_fila(a))
    fake_claude.replies = [categorize_reply({})]              # Claude no los reconoce por el nombre
    r = _buscar()
    assert r["buscando"] == 0 and r["a_mano"] == 2
    assert len(fake_claude.requests()) == 1 and "tools" not in fake_claude.requests()[0]
    assert _row(a) == (None, None) and _row(b) == (None, None)
    text = " ".join(categorizer.card_state()["lines"])
    assert "2 comercios que escribiste a mano no se buscan en internet" in text


def test_el_tope_vale_para_todo_el_turno_aunque_se_pause(empty_db, fake_claude, en_el_acto, monkeypatch):
    """El tope de la API es por petición: al reanudar un turno en pausa solo se piden las búsquedas
    que quedan, y sin búsquedas que queden no se reanuda."""
    set_key()
    monkeypatch.setattr(categorizer, "SEARCH_MAX_PER_RUN", 10)
    txs = [_tarjeta(f"Local {name}", i) for i, name in enumerate(["alfa", "beta", "gamma", "delta", "epsilon"])]
    fake_claude.replies = [categorize_reply({})]

    def pausa_gastando_todo(params):
        uses = params["tools"][0]["max_uses"]
        return search_message("", searches=[("q", [("https://ejemplo.invalid", "t")])] * min(uses, 4),
                              stop_reason="pause_turn")
    fake_claude.default = pausa_gastando_todo
    _buscar()
    tops = [p["tools"][0]["max_uses"] for p in fake_claude.requests() if p.get("tools")]
    assert tops == [10, 6, 2]                                 # 4 + 4 + 2 = 10 y se acabó
    state = categorizer.run_state()
    assert state["busquedas"] == 10 <= categorizer.SEARCH_MAX_PER_RUN
    # No contestó: nada queda «buscado y no encontrado».
    assert all(_row(t) == (None, None) for t in txs)
    assert all(e["e"] == "simple" for e in _memory().values()) and state["no_encontrados"] == 0


def test_lo_gastado_antes_de_un_fallo_se_cuenta(empty_db, fake_claude, en_el_acto):
    from tests.claude_fake import timeout_error
    set_key()
    _tarjeta("Trueno Azul", 1)
    paused = search_message("", searches=[("trueno azul", [("https://ejemplo.invalid/a", "A")])],
                            stop_reason="pause_turn", input_tokens=50000, output_tokens=10)
    fake_claude.replies = [categorize_reply({"trueno azul": "desconocida"}), paused, timeout_error()]
    _buscar()
    state = categorizer.run_state()
    assert state["error"] and state["tokens_entrada"] == 50000
    # La búsqueda hecha y, como la segunda petición se cortó sin respuesta, la que le quedaba.
    assert state["busquedas"] == 2 and state["coste_usd"] >= 0.02 + 0.10
    text = " ".join(categorizer.card_state()["lines"])
    assert "Coste aproximado: unas 2 búsquedas" in text
    # Sin internet no se ha enviado nada: ahí no se cuenta ninguna búsqueda.
    _tarjeta("Bazar Variado", 2)
    fake_claude.replies = [categorize_reply({"bazar variado": "desconocida", "trueno azul": "desconocida"}),
                           connection_error()]
    _buscar()
    assert categorizer.run_state()["busquedas"] == 0


@pytest.mark.parametrize("codigo", ["too_many_requests", "unavailable"])
def test_si_el_buscador_no_contesta_nada_queda_en_espera(empty_db, fake_claude, en_el_acto, codigo):
    """Límite de peticiones o buscador caído: el modelo dice «desconocida» sin haber buscado. Eso
    no es «buscado y no encontrado»: se queda para otro día y la tarjeta lo dice."""
    set_key()
    txs = [_tarjeta(f"Local {name}", i) for i, name in enumerate(["alfa", "beta", "gamma"])]
    otros = [_tarjeta(f"Sitio {name}", 10 + i) for i, name in enumerate(["uno", "dos", "tres", "cuatro"])]
    fake_claude.replies = [categorize_reply({}),
                           search_reply({1: "desconocida", 2: "desconocida", 3: "desconocida", 4: "desconocida",
                                         5: "desconocida"}, searches=[], errors=[codigo] * 3, requests=0)]
    _buscar()
    state = categorizer.run_state()
    assert state["busquedas"] == 0 and state["no_encontrados"] == 0 and state["sin_buscar"] == 7
    assert "buscador de internet no ha contestado" in state["error"]
    assert all(e["e"] == "simple" for e in _memory().values()) and len(_memory()) == 7
    assert len([p for p in fake_claude.requests() if p.get("tools")]) == 1       # se para: no insiste
    card = categorizer.card_state()
    assert not card["retry"] and "no se vuelve" not in " ".join(card["lines"])
    assert "Quedan 7 por buscar." in " ".join(card["lines"])
    # La siguiente pulsación los busca de verdad.
    fake_claude.replies = [categorize_reply({})]
    fake_claude.default = lambda p: search_reply({i + 1: "ocio" for i in range(p["messages"][0]["content"].count("#"))})
    assert _buscar()["buscando"] == 7
    assert all(_row(t) == ("ocio", "busqueda") for t in txs + otros)


def test_categoria_con_cifras_en_la_clave(empty_db, fake_claude, en_el_acto):
    set_key()
    with db.connect() as con:
        con.execute("INSERT INTO categories (key, name, sort) VALUES ('viaje_2027', 'Viaje 2027', 50)")
    a = _tarjeta("Trueno Azul", 1)
    b = _tarjeta("Bazar Variado", 2)
    fake_claude.replies = [categorize_reply({}), search_reply({1: "viaje_2027", 2: "inventada_9"})]
    _buscar()
    assert _row(b) == ("viaje_2027", "busqueda")              # el más reciente es el n.º 1
    # Una clave que no existe se descarta, y ese comercio no queda como «buscado y no encontrado».
    assert _row(a) == (None, None) and _memory()["trueno azul"]["e"] == "simple"
    assert categorizer.run_state()["no_encontrados"] == 0


def test_el_tipo_de_un_pago_no_pisa_al_diccionario(empty_db):
    """El tipo de comercio es de UN pago: la gasolinera de un súper no convierte el súper en
    transporte, ni un taxi convierte en transporte la comida a domicilio de la misma marca."""
    gasolina = _tarjeta("Carrefour", 1, mcc="5541")
    city = _tarjeta("Carrefour City", 2, raw="CARTE 10/12 CARREFOUR CITY")
    market = _tarjeta("Carrefour Market", 3)
    taxi = _tarjeta("Uber", 4, mcc="4121")
    cena = _tarjeta("Uber Eats", 5)
    zorba = _tarjeta("Chez Zorba", 6, mcc="5812")
    zorba_largo = _tarjeta("Chez Zorba Traiteur Nord", 7)
    r = categorizer.categorize_pending(use_claude=False)
    assert _row(gasolina) == ("transporte", "mcc")
    assert _row(city) == ("comida", "regla") and _row(market) == ("comida", "regla")
    assert _row(taxi) == ("transporte", "mcc") and _row(cena) == ("comida", "regla")
    assert r["mcc"] == 3                                      # solo los pagos con su propio tipo
    assert "carrefour" not in _rules()                        # el diccionario dice otra cosa: no se guarda
    # La regla que enseña un tipo de comercio vale para ese nombre exacto, no como principio de otros.
    assert _rules()["chez zorba"][0] == "comida" and _row(zorba) == ("comida", "mcc")
    assert _row(zorba_largo) == ("comida", "regla")           # este sale por «traiteur», del diccionario
    nuevo = _tarjeta("Carrefour Express", 8)
    categorizer.categorize_pending(use_claude=False)
    assert _row(nuevo) == ("comida", "regla")


def test_los_bares_son_comida_en_todas_partes(empty_db):
    assert categorizer.base_category("bar central") == "comida" == categorizer.mcc_category("5813")
    assert categorizer.base_category("pub irlandes") == "comida"
    assert "bares" in categorizer.SYSTEM_CATEGORIZAR and "bares" in categorizer.SYSTEM_BUSCAR


@pytest.mark.parametrize("estado,frase", [("sin_clave", "no hay clave de Anthropic en Ajustes"),
                                          ("desactivado", "está desactivada en Ajustes"),
                                          ("sin_red", "sin conexión")])
def test_la_tarjeta_dice_por_que_no_se_uso_claude(cliente, monkeypatch, estado, frase):
    """El aviso desaparece a los segundos; la tarjeta que se queda tiene que explicar por qué
    siguen cientos sin categoría, y no con la frase de las transferencias."""
    for i in range(3):
        _tarjeta(f"Local {i} raro", i)
    _gasto("Marie Dupont", raw="VIR SEPA MARIE DUPONT", ext="eb:prueba:9")
    if estado == "desactivado":
        monkeypatch.delenv("HUCHA_OFFLINE", raising=False)
        set_key()
        repo.set_setting("ai_auto_categorize", "0")
    elif estado == "sin_clave":
        monkeypatch.delenv("HUCHA_OFFLINE", raising=False)
    assert "Claude no se ha usado" in _pulsar(cliente)
    card = categorizer.card_state()
    text = " ".join(card["lines"])
    assert "Claude no se ha usado: " in text and frase in text and "Por eso 4 gastos siguen sin categoría." in text
    assert "no se envía" not in text and "no se envían" not in text
    assert card["settings_link"] == (estado != "sin_red")
    page = cliente.get("/movimientos").text
    assert "Claude no se ha usado" in page and ("Ir a Ajustes" in page) == (estado != "sin_red")


def test_frases_de_la_tarjeta_en_singular(empty_db):
    repo.set_setting(categorizer.STATE_SETTING, json.dumps({
        "estado": "hecho", "comercios": 1, "encontrados": 1, "busqueda": 1, "busquedas": 1, "coste_usd": 0.03}))
    text = " ".join(categorizer.card_state()["lines"])
    assert "he encontrado 1 de 1 comercio." in text
    assert "Coste aproximado: 1 búsqueda, alrededor de 0,03 $" in text and "unas 1" not in text


def test_lo_que_el_dueno_categoriza_mientras_se_busca_no_cuenta_como_encontrado(empty_db, fake_claude, cola):
    set_key()
    tx = _tarjeta("Trueno Azul", 1)
    otro = _tarjeta("Bazar Variado", 2)
    fake_claude.replies = [categorize_reply({})]
    assert _buscar()["buscando"] == 2

    def contesta(params):         # el dueño se adelanta con uno mientras la petición está en vuelo
        repo.update_transaction(tx, category="ropa")
        categorizer.learn(tx, "ropa")
        return search_reply({1: "ocio", 2: "ocio"})
    fake_claude.default = contesta
    cola.pop()()
    assert _row(tx) == ("ropa", "manual") and _row(otro) == ("ocio", "busqueda")
    state = categorizer.run_state()
    assert state["encontrados"] == 1 and state["busqueda"] == 1
    # Y el que ya estaba puesto antes de empezar ni se pregunta ni cuenta como comercio.
    a = _tarjeta("Local Alfa", 3)
    fake_claude.replies = [categorize_reply({})]
    assert _buscar()["buscando"] == 1
    repo.update_transaction(a, category="ocio")
    cola.pop()()
    state = categorizer.run_state()
    assert state["comercios"] == 0 and state["busquedas"] == 0
    card = categorizer.card_state()
    assert card is None or "Búsqueda en internet" not in " ".join(card["lines"])


def test_para_buscar_no_se_usa_un_modelo_antiguo_guardado(empty_db):
    repo.set_setting("anthropic_model", "claude-sonnet-4-5")
    assert ai.model_for("buscar") == ai.MODELOS["buscar"] and ai.model_for("chat") == "claude-sonnet-4-5"
    repo.set_setting("anthropic_model", "claude-opus-5-5")
    assert ai.model_for("buscar") == "claude-opus-5-5"


def test_deshacer_conserva_de_donde_salio_la_regla(empty_db):
    from app import assistant_actions as actions
    a = _tarjeta("Chez Zorba", 1, mcc="5812")
    categorizer.categorize_pending(use_claude=False)
    antes = actions._snap_rule("chez zorba")
    assert antes == {"category": "comida", "source": "claude", "origin": "mcc"}
    categorizer.learn(a, "ocio")
    assert actions._snap_rule("chez zorba") == {"category": "ocio", "source": "manual"}
    actions._restore_rule("chez zorba", antes)
    assert _rules()["chez zorba"] == ("comida", "claude", "Por el tipo de comercio que dice el banco")


def test_tarjeta_en_la_vista_de_una_cuenta(cliente):
    """La cifra de la tarjeta es la de la vista y sus enlaces no llevan a una lista vacía."""
    _tarjeta("Local Alfa raro", 1)                             # en Revolut
    revolut = cliente.get("/movimientos?cuenta=revolut").text
    assert "1 gasto sin categoría en Revolut" in revolut
    assert "/movimientos?cuenta=revolut&amp;categoria=sin_categoria&amp;tipo=gasto" in revolut
    swile = cliente.get("/movimientos?cuenta=swile").text
    assert "1 gasto sin categoría en otras cuentas" in swile and 'action="/movimientos/categorizar"' in swile
    assert 'href="/movimientos?categoria=sin_categoria&amp;tipo=gasto"' in swile
    assert "cuenta=swile&amp;categoria=sin_categoria" not in swile
    assert "Nada con estos filtros" not in cliente.get("/movimientos?categoria=sin_categoria&tipo=gasto").text
    repo.add_transaction("swile", 900, "Sitio Beta raro", when="2026-12-11", kind="gasto")
    swile = cliente.get("/movimientos?cuenta=swile").text
    assert "1 gasto sin categoría en Swile" in swile and "Y 1 más en otras cuentas" in swile
    assert "2 gastos sin categoría" in cliente.get("/movimientos").text
    assert categorizer.count_pending(("revolut",)) == 1 and categorizer.count_pending(("lep", "livret_a")) == 0


def test_el_repintado_automatico_respeta_lo_que_se_esta_escribiendo(cliente, fake_claude, cola):
    set_key()
    _tarjeta("Trueno Azul", 1)
    fake_claude.replies = [categorize_reply({})]
    _pulsar(cliente)
    page = cliente.get("/movimientos").text
    script = page.split('data-categorizar="buscando"]')[1]
    assert "document.activeElement" in script and "INPUT|SELECT|TEXTAREA" in script
    assert script.index("activeElement") < script.index("Hucha.refresh()") and "clearInterval" in script
