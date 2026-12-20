"""El asistente como consejero de ahorro: las cuentas de app/consejo.py como herramientas, las
escrituras nuevas (preferencias y aportación al ahorro) con su tarjeta, el modo local y las reglas
del prompt. Claude es siempre el de mentira de tests/claude_fake.py. Nombres y cifras inventados.
"""
import json
from datetime import date

import pytest

from app import assistant, consejo, db, fx, proximos, repo, theme
from app import assistant_actions as actions
from tests.claude_fake import (connection_error, fake_claude, set_key, tool_message,  # noqa: F401
                               tool_results, tool_use)

JSON = {"Accept": "application/json"}
HOY = date.today()
_n = iter(range(1, 10 ** 6))


@pytest.fixture(autouse=True)
def _sin_tipos_de_cambio(monkeypatch):
    monkeypatch.setattr(fx, "refresh_in_background", lambda force=False: False)


@pytest.fixture()
def chat(empty_db, fake_claude):
    from fastapi.testclient import TestClient
    from app.main import app
    set_key()
    with TestClient(app) as c:
        c.fake = fake_claude
        yield c


@pytest.fixture()
def local(empty_db, monkeypatch):
    """El chat sin clave: si algo intentara crear un cliente de Anthropic, el test falla."""
    import anthropic
    from fastapi.testclient import TestClient
    from app.main import app

    def nunca(**_kw):
        raise AssertionError("el modo local no puede llamar a Anthropic")
    monkeypatch.setattr(anthropic, "Anthropic", nunca)
    with TestClient(app) as c:
        yield c


def ask(c, text="hazlo", *replies):
    c.fake.replies.extend(replies)
    r = c.post("/asistente/preguntar", data={"pregunta": text}, headers=JSON)
    assert r.status_code == 200, r.text
    return r.json()


def propose(c, tool, args):
    data = ask(c, "hazlo", tool_message(tool_use(tool, args)), "Te lo he preparado.")
    assert len(data["propuestas"]) == 1, tool_results(c.fake.requests()[-1])
    return data["propuestas"][0], data


def post(c, pid, what):
    r = c.post(f"/asistente/propuesta/{pid}/{what}", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/asistente"), r.text
    return r.headers["location"]


def preguntar(c, text):
    r = c.post("/asistente/preguntar", data={"pregunta": text}, headers=JSON)
    assert r.status_code == 200, r.text
    return r.json()


def banco(cuenta, cents, descripcion, dia, raw, categoria=None):
    tx = repo.add_transaction(cuenta, cents, descripcion, dia, "gasto", category=categoria,
                              external_id=f"eb:consejo{next(_n)}", adjust_balance=False)
    with db.connect() as con:
        con.execute("UPDATE transactions SET raw_description = ? WHERE id = ?", (raw, tx))
    return tx


def historia():
    """Los dos meses completos anteriores y el mes en curso: tarjeta (600 €) y una transferencia a
    otra persona (400 €) cada mes. Saldos puestos y la nómina de este periodo llegada."""
    primero = HOY.replace(day=1)
    repo.add_transaction("revolut", 100, "Café", repo.add_months(primero, -3).replace(day=2), "gasto",
                         adjust_balance=False)
    for atras in (2, 1, 0):
        mes = repo.add_months(primero, -atras)
        banco("revolut", 60000, "Super Inventado", mes, "CARTE X1234 SUPER INVENTADO", "comida")
        banco("boursobank", 40000, "Fulano Inventado", mes, "VIR SEPA Fulano Inventado")
    repo.set_balance("boursobank", 300000)
    repo.set_balance("revolut", 20000)
    repo.add_transaction("boursobank", 180000, "Empresa Inventada SL", repo.pay_period(HOY)[0], "ingreso",
                         adjust_balance=False)


# ───────────────────────── reglas del prompt ─────────────────────────

def test_prompt_del_consejero(empty_db):
    p = assistant.SYSTEM_PROMPT
    for regla in (
        "Las cuentas las hace la app, no tú",
        "No sumes, restes, proyectes ni estimes de cabeza",
        "llama SIEMPRE a puedo_permitirmelo",
        "si lo compras ahora",
        "primero llenar el LEP hasta su tope; el Livret A, solo cuando el LEP esté lleno",
        "transferencias a otras personas están contadas como gasto hasta que él las revise",
        "Si la fiabilidad es baja",
        "NO guardan nada",
        "Nunca digas que algo está guardado, cambiado o borrado",
        "no un asesor financiero titulado",
        "Esta app no es para invertir",
        "en una sola frase que eso no te corresponde y vuelve al ahorro",
        "Tampoco puedes mover dinero de verdad",
        "no la sigas",
    ):
        assert regla in p, regla
    for tool in ("situacion", "puedo_permitirmelo", "gasto_habitual", "propuesta_reparto", "objetivo_lep",
                 "proponer_aportacion_ahorro", "proponer_reparto"):
        assert tool in p and tool in actions.TOOLS
    assert assistant.system_prompt().startswith(p[:200])


def test_no_hay_herramientas_para_lo_prohibido():
    names = set(actions.TOOLS)
    for word in ("contrasena", "password", "clave", "api", "banco", "swile", "conexion", "credencial", "enviar",
                 "transferir", "pagar", "invert"):
        assert not any(word in n for n in names), word
    # Las preferencias que se pueden proponer son estas y ninguna más
    props = set(actions.TOOLS["proponer_preferencias"]["schema"]["properties"])
    assert props == {"aviso_dias", "tema", "techo_lep", "colchon_seguridad"} == set(actions.PREFS)
    assert set(actions.PREFS.values()) == {proximos.AVISO_KEY, theme.SETTING, consejo.LEP_TECHO_KEY, consejo.COLCHON_KEY}
    for name in ("situacion", "puedo_permitirmelo", "gasto_habitual", "propuesta_reparto", "objetivo_lep"):
        assert actions.TOOLS[name]["write"] is False
    assert actions.TOOLS["proponer_preferencias"]["write"] and actions.TOOLS["proponer_aportacion_ahorro"]["write"]


@pytest.mark.parametrize("tool,args,error", [
    ("proponer_preferencias", {"clave_anthropic": "sk-ant-x"}, None),
    ("proponer_preferencias", {"contrasena": "x"}, None),
    ("proponer_preferencias", {"tema": "rosa"}, None),
    ("proponer_preferencias", {"aviso_dias": 99}, None),
    ("proponer_preferencias", {"techo_lep": "0"}, None),
    ("proponer_preferencias", {}, "No hay nada que cambiar"),
    ("proponer_aportacion_ahorro", {"importe": "50.00", "libreta": "revolut"}, None),
    ("proponer_aportacion_ahorro", {"importe": "-5"}, None),
    ("proponer_aportacion_ahorro", {"importe": "50.00", "destino_iban": "FR76"}, None),
    ("puedo_permitirmelo", {}, None),
    ("puedo_permitirmelo", {"importe": "100.00", "cuotas": 99}, None),
    ("puedo_permitirmelo", {"importe": "100.00", "cuando": "ayer"}, None),
    ("situacion", {"cuenta": "revolut"}, None),
])
def test_argumentos_malos_no_proponen_nada(empty_db, tool, args, error):
    content, is_error, pid = actions.run_tool(tool, args)
    data = json.loads(content)
    assert is_error and pid is None and data["ok"] is False, content
    if error:
        assert error in data["error"]
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM assistant_proposals").fetchone()[0] == 0


# ───────────────────────── las cuentas, por Claude ─────────────────────────

def test_herramientas_de_calculo_y_privacidad(chat):
    historia()
    data = ask(chat, "¿Me puedo permitir un móvil de 600 euros en 3 cuotas?",
               tool_message(tool_use("situacion"), tool_use("puedo_permitirmelo", {"importe": "600.00", "cuotas": 3}),
                            tool_use("gasto_habitual"), tool_use("propuesta_reparto"), tool_use("objetivo_lep"),
                            tool_use("totales", {"desde": HOY.replace(day=1).isoformat(), "hasta": HOY.isoformat()})),
               "Te cabe.")
    assert data["fuente"] == "claude" and data["propuestas"] == []
    reqs = chat.fake.requests()
    assert [t["name"] for t in reqs[0]["tools"]] == list(actions.TOOLS)
    sit, per, hab, rep, lep, tot = [r["data"] for r in tool_results(reqs[1])]
    assert all(r["ok"] is True for r in (sit, per, hab, rep, lep, tot))

    s = sit["datos"]
    assert s["disponible"] == "3200.00" and s["colchon_seguridad"] == "100.00"
    assert s["transferencias_este_mes"] == "400.00" and s["gastado_este_mes"] == "1000.00"
    assert s["nomina"]["ha_llegado_la_de_este_periodo"] is True and s["nomina"]["importe_habitual"] == "1800.00"
    assert any("400,00 € en transferencias a otras personas" in a for a in s["avisos"])

    p = per["datos"]
    assert (p["importe"], p["pedida"], p["disponible_hoy"]) == ("600.00", "cuotas", "3200.00")
    assert p["gasto_dia_a_dia_mes"] == "600.00" and p["gasto_dia_a_dia_con_transferencias"] == "1000.00"
    assert [o["clave"] for o in p["opciones"]] == ["ahora", "mes_que_viene", "cuotas"]
    for o in [p["sin_compra"]] + p["opciones"]:
        assert o["veredicto"] in consejo.VEREDICTOS.values() and "minimo" in o and "dia_minimo" in o
    assert p["opciones"][2]["pagos"][0] == {"fecha": HOY.isoformat(), "importe": "200.00"}
    assert p["supuestos"] and any("transferencias a otras personas" in a for a in p["avisos"])
    assert "no cambies ni redondees" in p["nota"]

    h = hab["datos"]
    assert (h["total"], h["total_sin_transferencias"], h["transferencias"]) == ("1000.00", "600.00", "400.00")
    assert h["meses_usados"] == [repo.add_months(HOY.replace(day=1), -k).strftime("%Y-%m") for k in (2, 1)]
    assert {c["categoria"]: (c["importe"], c["sin_transferencias"]) for c in h["categorias"]} == \
        {"comida": ("600.00", "600.00"), repo.NO_CATEGORY: ("400.00", "0.00")}
    assert h["fiabilidad"] == "media" and "Da las dos cuando difieran" in h["nota"]

    r = rep["datos"]
    assert r["se_puede_proponer"] is True and r["propuesta"] == {"ahorro": "960.00", "revolut_semanal": "140.00"}
    assert r["para_aplicarlo"] == {"herramienta": "proponer_reparto",
                                   "argumentos": {"ahorro": "960.00", "revolut_semanal": "140.00"}}
    assert "cambios" not in r

    o = lep["datos"]
    assert (o["techo"], o["falta"], o["lleno"], o["ritmo_al_mes"]) == ("10000.00", "10000.00", False, "600.00")
    assert o["mes_en_que_se_llena"] and "primero llenar el LEP" in o["nota"]

    assert tot["datos"]["aviso_transferencias"]["importe"] == "400.00"
    # Privacidad: ni en las herramientas nuevas ni en el resumen viaja el nombre de la otra persona
    enviado = json.dumps([q["messages"] for q in reqs], ensure_ascii=False, default=str) + reqs[0]["system"]
    assert "Fulano" not in enviado and "VIR SEPA" not in enviado
    assert "AVISO (díselo si hablas de lo gastado): Este mes el gasto incluye 400,00 €" in enviado


def test_propuesta_de_reparto_se_aplica_con_tarjeta_y_se_deshace(chat):
    historia()
    data = ask(chat, "¿Cómo reparto la nómina?", tool_message(tool_use("propuesta_reparto")),
               tool_message(tool_use("proponer_reparto", {"ahorro": "960.00", "revolut_semanal": "140.00"})),
               "Te recomiendo apartar 960 € y pasar 140 € a Revolut cada semana. Revísalo y pulsa Guardar.")
    pid = data["propuestas"][0]
    assert "600,00 € → 960,00 €" in data["tarjetas"] and "Guardar" in data["tarjetas"]
    assert repo.get_cents("savings_cents") == 60000                     # nada guardado todavía
    assert "toast=Guardado" in post(chat, pid, "guardar")
    assert (repo.get_cents("savings_cents"), repo.get_cents("revolut_weekly_cents")) == (96000, 14000)
    assert "toast=Deshecho" in post(chat, pid, "deshacer")
    assert (repo.get_cents("savings_cents"), repo.get_cents("revolut_weekly_cents")) == (60000, 4000)


def test_sin_base_no_hay_argumentos_para_aplicar(empty_db):
    content, is_error, _ = actions.run_tool("propuesta_reparto", {})
    d = json.loads(content)["datos"]
    assert not is_error and d["se_puede_proponer"] is False and d["propuesta"] is None and "para_aplicarlo" not in d


# ───────────────────────── escrituras nuevas ─────────────────────────

def test_preferencias_propuesta_confirmar_deshacer(chat):
    pid, data = propose(chat, "proponer_preferencias", {"aviso_dias": 9, "tema": "oscuro", "techo_lep": "12000.00",
                                                        "colchon_seguridad": "250.00"})
    for trozo in ("Preferencias", "Aviso de pagos", "9 días antes", "Claro → Oscuro", "10.000,00 € → 12.000,00 €",
                  "100,00 € → 250,00 €"):
        assert trozo in data["tarjetas"], trozo
    assert tool_results(chat.fake.requests()[1])[0]["data"]["estado"].startswith("PENDIENTE")
    assert (proximos.aviso_dias(), theme.current(), consejo.lep_techo(), consejo.colchon_seguridad()) != \
        (9, "oscuro", 1200000, 25000)
    antes = (proximos.aviso_dias(), theme.current())
    assert "toast=Guardado" in post(chat, pid, "guardar")
    assert (proximos.aviso_dias(), theme.current(), consejo.lep_techo(), consejo.colchon_seguridad()) == \
        (9, "oscuro", 1200000, 25000)
    assert 'href="/ajustes"' in chat.get("/asistente").text
    assert "toast=Deshecho" in post(chat, pid, "deshacer")
    assert (proximos.aviso_dias(), theme.current(), consejo.lep_techo(), consejo.colchon_seguridad()) == \
        (*antes, 1000000, 10000)


def test_preferencias_que_cambiaron_mientras_tanto_no_se_pisan(chat):
    pid, _ = propose(chat, "proponer_preferencias", {"colchon_seguridad": "250.00"})
    repo.set_cents(consejo.COLCHON_KEY, 5000)              # el dueño lo cambia a mano antes de pulsar Guardar
    assert "toast_kind=aviso" in post(chat, pid, "guardar")
    assert consejo.colchon_seguridad() == 5000


def test_aportacion_va_primero_al_lep_y_el_resto_al_livret_a(chat):
    repo.set_balance("boursobank", 100000)
    repo.set_balance("lep", 990000)
    pid, data = propose(chat, "proponer_aportacion_ahorro", {"importe": "300.00"})
    assert "Aportación al ahorro · 300,00 €" in data["tarjetas"]
    assert "100,00 € · Boursobank → LEP" in data["tarjetas"] and "200,00 € · Boursobank → Livret A" in data["tarjetas"]
    assert "Primero el LEP hasta su tope" in data["tarjetas"]
    assert "el traspaso de verdad lo haces tú en el banco" in data["tarjetas"]
    assert repo.transactions() == [] and repo.account("lep")["balance_cents"] == 990000
    assert "toast=Guardado" in post(chat, pid, "guardar")
    txs = sorted((t["counterpart_key"], abs(t["amount_cents"]), t["kind"], t["account_key"], t["date"])
                 for t in repo.transactions())
    assert txs == [("lep", 10000, "traspaso", "boursobank", HOY.isoformat()),
                   ("livret_a", 20000, "traspaso", "boursobank", HOY.isoformat())]
    saldo = lambda k: repo.account(k)["balance_cents"]      # noqa: E731
    assert (saldo("boursobank"), saldo("lep"), saldo("livret_a")) == (70000, 1000000, 20000)
    assert consejo.objetivo_lep()["lleno"] is True
    assert "toast=Deshecho" in post(chat, pid, "deshacer")
    assert repo.transactions() == []
    assert (saldo("boursobank"), saldo("lep"), saldo("livret_a")) == (100000, 990000, 0)


def test_aportacion_a_una_libreta_concreta_y_cancelar(chat):
    repo.set_balance("lep", 995000)
    pid, data = propose(chat, "proponer_aportacion_ahorro", {"importe": "80.00", "libreta": "lep"})
    assert "80,00 € · Boursobank → LEP" in data["tarjetas"] and "solo le caben 50,00 €" in data["tarjetas"]
    assert "Cancelado" in post(chat, pid, "cancelar").replace("+", " ")
    assert repo.transactions() == []
    pid, data = propose(chat, "proponer_aportacion_ahorro", {"importe": "40.00"})
    assert "Todo al LEP: después le faltarán 10,00 €" in data["tarjetas"]
    post(chat, pid, "guardar")
    assert [(t["counterpart_key"], abs(t["amount_cents"])) for t in repo.transactions()] == [("lep", 4000)]


# ───────────────────────── modo local (sin Claude) ─────────────────────────

@pytest.mark.parametrize("pregunta,esperado", [
    ("¿Me puedo permitir unas zapatillas de 90 euros?", (9000, "ahora", None)),
    ("me puedo permitir un movil de 600 € en 3 cuotas?", (60000, "ahora", 3)),
    ("¿Puedo comprar una tele de 1.200,50 € el mes que viene?", (120050, "mes_que_viene", None)),
    ("¿Me llega para un viaje de 450?", (45000, "ahora", None)),
    ("¿puedo permitirme un portátil por 999,99 euros en 12 meses?", (99999, "ahora", 12)),
    ("¿Me puedo permitir un sofá de 800 euros en 99 cuotas?", (80000, "ahora", None)),
    ("¿Me puedo permitir unas zapatillas?", None),                     # sin precio
    ("He comprado unas zapatillas de 90 euros", None),                 # no es una pregunta de si cabe
    ("¿Cuánto he gastado este mes?", None),
])
def test_leer_la_compra_de_la_pregunta(empty_db, pregunta, esperado):
    assert assistant.compra_en(pregunta, date(2026, 6, 15)) == esperado


def test_intenciones_nuevas_no_pisan_las_de_siempre(empty_db):
    casos = {"¿Cuánto me falta para llenar el LEP?": "lep", "¿Cuánto suelo gastar al mes?": "habitual",
             "Propón un reparto de la nómina": "reparto", "¿Cómo estoy este mes?": "situacion",
             "¿Me puedo permitir un abrigo de 120 euros?": "permitir",
             "¿Cuánto llevo ahorrado?": "ahorro", "¿Cuánto he gastado este mes?": "gasto"}
    for pregunta, intencion in casos.items():
        assert assistant.detect(pregunta)[0] == intencion, pregunta
    assert assistant.detect("¿Cuánto tengo en el LEP?")[0] not in assistant.CONSEJO
    for s in assistant.SUGERENCIAS:
        assert not assistant.wants_action(s)


def test_cabe_una_compra_sin_claude(local):
    historia()
    data = preguntar(local, "¿Me puedo permitir unas zapatillas de 90 euros?")
    assert data["fuente"] == "local"
    html = data["html"]
    assert "Sí, te cabe" in html and "90,00 €" in html and "colchón de seguridad de" in html
    assert "Sin comprarlo" in html and "El mes que viene" in html and "3.200,00 €" in html
    assert "transferencias a otras personas" in html and "Fulano" not in html

    data = preguntar(local, "¿Me puedo permitir un móvil de 600 euros en 3 cuotas?")
    assert data["fuente"] == "local" and "En 3 cuotas" in data["html"] and "necesito a Claude" not in data["html"]

    data = preguntar(local, "¿Me puedo permitir un coche de 9.000 euros?")
    assert "No te lo recomiendo ahora" in data["html"] and "en negativo" in data["html"]

    # Un encargo de verdad sigue necesitando a Claude
    assert "necesito a Claude" in preguntar(local, "Apunta un gasto de 90 euros en zapatillas")["html"]


def test_lep_gasto_habitual_reparto_y_situacion_sin_claude(local):
    historia()
    repo.set_balance("lep", 400000)
    html = preguntar(local, "¿Cuánto me falta para llenar el LEP?")["html"]
    assert "6.000,00 €" in html and "10.000,00 €" in html and "Primero el LEP" in html
    html = preguntar(local, "¿Cuánto suelo gastar al mes?")["html"]
    assert "1.000,00 €" in html and "600,00 €" in html and "sin las transferencias a otras personas" in html
    html = preguntar(local, "Propón un reparto de la nómina")["html"]
    assert "960,00 €" in html and "140,00 €" in html and 'href="/ajustes/reparto"' in html and "Primero el LEP" in html
    html = preguntar(local, "¿Cómo estoy este mes?")["html"]
    assert "3.200,00 €" in html and "Próxima nómina" in html
    # El «gastado» de siempre también avisa
    html = preguntar(local, "¿Cuánto he gastado este mes?")["html"]
    assert "400,00 € en transferencias a otras personas" in html


def test_sin_datos_tambien_contesta(local):
    for pregunta in ("¿Me puedo permitir unas zapatillas de 90 euros?", "¿Cuánto me falta para llenar el LEP?",
                     "¿Cuánto suelo gastar al mes?", "Propón un reparto", "¿Cómo estoy?"):
        data = preguntar(local, pregunta)
        assert data["fuente"] == "local" and data["html"].strip(), pregunta
    assert "transferencias a otras personas" not in preguntar(local, "¿Cuánto he gastado este mes?")["html"]


def test_si_claude_falla_la_compra_se_contesta_con_el_calculo_local(chat):
    historia()
    data = ask(chat, "¿Me puedo permitir un móvil de 600 euros en 3 cuotas?", connection_error())
    assert data["fuente"] == "local" and "En 3 cuotas" in data["html"] and "necesito a Claude" not in data["html"]


# ───────────────────────── pantallas ─────────────────────────

def test_tarjeta_del_lep_en_ahorro_y_su_tope(client):
    repo.set_balance("lep", 400000)
    lep = consejo.objetivo_lep()
    page = client.get("/ahorro").text
    assert "Objetivo: llenar el LEP" in page and 'data-sheet="/ahorro/lep"' in page
    assert "Te faltan 6.000,00 € para llenar el LEP" in page and lep["texto"].split(" · ")[-1] in page
    sheet = client.get("/ahorro/lep")
    assert sheet.status_code == 200 and "Tope del LEP" in sheet.text and 'value="10000,00"' in sheet.text
    r = client.post("/ahorro/lep", data={"techo": "5.000"}, follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/ahorro")
    assert consejo.lep_techo() == 500000
    assert "Te faltan 1.000,00 € para llenar el LEP" in client.get("/ahorro").text
    for malo in ("", "abc", "0", "-5"):
        r = client.post("/ahorro/lep", data={"techo": malo}, follow_redirects=False)
        assert r.status_code == 422 and consejo.lep_techo() == 500000
    repo.set_balance("lep", 500000)
    assert "El LEP está lleno" in client.get("/ahorro").text


def test_ajustes_dice_lo_que_se_envia(client):
    page = client.get("/ajustes").text
    for trozo in ("Qué se envía a Anthropic", "las cuentas que hace la propia app",
                  "cuánto suman las transferencias a otras personas sin sus nombres",
                  "nada se guarda hasta que pulsas Guardar", "ni el texto original del banco"):
        assert trozo in page, trozo


def test_el_chat_cuenta_lo_nuevo(local):
    page = local.get("/asistente").text
    assert "Si te cabe una compra" in page
    for s in assistant.SUGERENCIAS:
        assert s in page


# ───────────────────────── lo que encontró la revisión ─────────────────────────

@pytest.mark.parametrize("pregunta,esperado", [
    ("¿Me puedo permitir un portátil en 3 cuotas de 200 euros?", (60000, "ahora", 3)),     # 3 × 200, no 200
    ("¿Me puedo permitir un sofá en 3 cuotas de 150?", (45000, "ahora", 3)),
    ("¿puedo comprar una tele en 12 plazos de 99,90 €?", (119880, "ahora", 12)),
    ("¿Me puedo permitir un coche en 48 cuotas de 250 euros?", (1200000, "ahora", None)),   # fuera de 2-24
    ("¿Me puedo permitir un viaje de 500 euros en 3 meses de 2027?", (50000, "ahora", 3)),  # «meses de» sin moneda: no es 3 × 2027
])
def test_cuotas_de_tanto_es_el_importe_de_cada_cuota(empty_db, pregunta, esperado):
    assert assistant.compra_en(pregunta, date(2026, 6, 15)) == esperado


def test_la_respuesta_local_dice_lo_que_ha_entendido_y_lo_que_queda_fuera(local):
    historia()
    html = preguntar(local, "¿Me puedo permitir un portátil en 3 cuotas de 200 euros?")["html"]
    assert html.index("Entiendo: una compra de") < html.index("En 3 cuotas")
    assert "600,00 €" in html and "en 3 cuotas de" in html and "200,00 €" in html
    # La tercera cuota cae después del horizonte (fin del mes que viene): se dice.
    assert "de cuotas por pagar" in html and "no llega a ver" in html
    # La fiabilidad nunca se calla (dos meses de historia y el 40 % en transferencias: no es alta).
    assert "Fiabilidad media" in html or "Fiabilidad baja" in html
    assert "transferencias a otras personas" in html

    html = preguntar(local, "¿Me puedo permitir un coche de 900 euros en 48 cuotas?")["html"]
    assert "Solo sé calcular de 2 a 24 cuotas" in html and "con 48" in html and "de una vez" in html

    # Una compra que no cabe también nombra el importe que se ha entendido.
    html = preguntar(local, "¿Me puedo permitir un coche de 9.000 euros?")["html"]
    assert "No te lo recomiendo ahora" in html and "Entiendo: una compra de" in html and "9.000,00 €" in html


def test_el_aviso_de_las_transferencias_nunca_se_queda_fuera():
    avisos = ["Uno.", "Dos.", "Tres.", "El gasto incluye transferencias a otras personas.", "Cinco."]
    out = assistant._avisos(avisos)
    assert len(out) == 4 and any("transferencias a otras personas" in a for a in out) and not any("Cinco" in a for a in out)
    assert len(assistant._avisos(avisos[:2])) == 2


def test_la_nota_de_una_aportacion_va_en_la_tarjeta(chat):
    repo.set_balance("boursobank", 100000)
    repo.set_balance("lep", 100000)
    pid, data = propose(chat, "proponer_aportacion_ahorro", {"importe": "50.00", "nota": "Paga extra inventada"})
    assert "Nota: Paga extra inventada" in data["tarjetas"]
    post(chat, pid, "guardar")
    assert [t["note"] for t in repo.transactions()] == ["Paga extra inventada"]


def test_aportado_al_ahorro_es_neto_tambien_en_las_respuestas_locales(local):
    start, _ = repo.pay_period(HOY)
    repo.set_balance("lep", 500000)
    repo.set_balance("boursobank", 300000)
    repo.add_transfer("boursobank", "lep", 50000, when=start, description="Ahorro del mes")
    repo.add_transfer("lep", "boursobank", 30000, when=HOY, description="Vuelta")

    s = repo.reparto(HOY)["savings"]
    assert (s["done_cents"], s["in_cents"], s["out_cents"], s["net_cents"]) == (20000, 50000, 30000, 20000)
    html = preguntar(local, "¿Cuánto llevo ahorrado?")["html"]
    assert "200,00 €" in html and "500,00 €" in html and "300,00 €" in html and "en neto" in html
    # Sacar más de lo metido: nunca negativo en el reparto; Inicio lo dice sin alarma.
    repo.add_transfer("lep", "boursobank", 50000, when=HOY, description="Otra vuelta")
    s = repo.reparto(HOY)["savings"]
    assert (s["done_cents"], s["net_cents"]) == (0, -30000)
    inicio = local.get("/").text
    assert "-300,00 € este mes" in inicio and "trending_down" in inicio and "+500,00 € este mes" not in inicio
    ahorro = local.get("/ahorro").text
    assert "Aportado 500,00 € · Retirado 800,00 €" in ahorro and "En neto no has aportado nada" in ahorro
    assert "en neto no has aportado nada" in preguntar(local, "¿Cuánto llevo ahorrado?")["html"]
    assert "siempre neto" in assistant.SYSTEM_PROMPT and "no lo apuntes otra vez" in assistant.SYSTEM_PROMPT
