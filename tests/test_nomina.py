"""La nómina: qué ingreso de Boursobank lo es (ajuste `salary_match`, regla en repo.is_salary),
el reparto, la hoja de Ajustes con sus sugerencias, la insignia de Movimientos y el asistente.

Todos los datos son inventados: la empresa se llama «Talleres Ñandú SARL».
"""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import assistant, db, fx, repo
from app import assistant_actions as actions
from tests.claude_fake import fake_claude, set_key, tool_message, tool_results, tool_use  # noqa: F401

JSON = {"Accept": "application/json"}
EMPRESA = "VIR SEPA TALLERES ÑANDÚ SARL"
HOY = date(2026, 12, 20)            # día de cobro 28: periodo del 28 nov al 27 dic


def banco(texto, euros, dia, n=[0]):
    """Un ingreso de Boursobank tal como lo deja la importación del banco (external_id eb:…)."""
    n[0] += 1
    tx = repo.add_transaction("boursobank", round(euros * 100), texto, when=dia, kind="ingreso",
                              external_id=f"eb:prueba-{n[0]}", adjust_balance=False)
    with db.connect() as con:
        con.execute("UPDATE transactions SET raw_description = ? WHERE id = ?", (texto, tx))
    return tx


def historia(hasta=HOY, meses=5):
    """Cinco nóminas (días 27-30), un bizum cada semana y una devolución suelta. Devuelve los ids de las nóminas."""
    nominas = []
    for i in range(meses):
        mes = repo.add_months(hasta.replace(day=1), -i - 1)
        nominas.append(banco(f"{EMPRESA} {mes.month:02d}/{mes.year}", 1790 + i, mes.replace(day=27 + i % 3)))
    for i in range(12):
        banco("VIR INST Marta Ejemplo", 10 + i * 7, hasta - timedelta(days=7 * i + 1))
    banco("VIR SEPA Mutua Inventada", 61.20, hasta - timedelta(days=9))
    return nominas


@pytest.fixture()
def web(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


# ───────────────────────── la regla ─────────────────────────

def test_comparacion_sin_mayusculas_acentos_espacios_ni_prefijo():
    assert repo.salary_norm("  VIR   SEPA  Talleres Ñandú  SARL ") == "talleres nandu sarl"
    assert repo.salary_norm("VIREMENT INSTANTANE talleres") == "talleres"
    assert repo.salary_norm("Virginie Ejemplo") == "virginie ejemplo"            # «vir» solo como palabra
    for frase in ("talleres ñandú", "TALLERES NANDU", "vir sepa Talleres   Ñandú", "VIR INST talleres nandu sarl"):
        assert repo.salary_phrase_in(["VIR SEPA TALLERES ÑANDÚ SARL 11/2026"], [frase]) == frase
    assert repo.salary_phrase_in(["VIR SEPA Otra Empresa"], ["talleres ñandú"]) is None
    assert repo.salary_phrase_in([None, "", "x"], ["talleres"]) is None
    # Frases que se quedarían en nada coincidirían con todo: no valen
    assert repo.parse_salary_phrases("VIR SEPA\nvirement\n  \nab\nTalleres Ñandú\ntalleres nandu\nOtra SA") == \
        ["Talleres Ñandú", "Otra SA"]
    assert repo.salary_phrase_in(["VIR SEPA lo que sea"], ["VIR SEPA"]) is None


def test_es_nomina_solo_un_ingreso_asentado_de_boursobank(empty_db):
    fila = {"kind": "ingreso", "amount_cents": 150000, "pending": 0, "account_key": "boursobank",
            "description": "Ingreso", "raw_description": EMPRESA, "bank_party": None}
    assert repo.is_salary(fila, ["talleres ñandú"]) == "talleres ñandú"
    assert repo.is_salary(fila | {"raw_description": None, "bank_party": "Talleres Nandu SARL"}, ["talleres ñandú"])
    for cambio in ({"kind": "reembolso"}, {"kind": "traspaso"}, {"pending": 1}, {"account_key": "revolut"},
                   {"amount_cents": -150000}, {"raw_description": "VIR SEPA Marta Ejemplo"}):
        assert repo.is_salary(fila | cambio, ["talleres ñandú"]) is None
    assert repo.is_salary(fila) is None                                    # sin frase guardada
    assert repo.get_setting("salary_match", "x") == ""                     # el ajuste existe y nace vacío


def test_cuenta_a_mano_sigue_como_siempre(empty_db):
    """Boursobank sin banco y sin frase: cuentan todos los ingresos apuntados (nada cambia)."""
    repo.add_transaction("boursobank", 180000, "Nómina", when="2026-11-28", kind="ingreso")
    repo.add_transaction("boursobank", 2000, "Regalo", when="2026-12-02", kind="ingreso")
    sal = repo.reparto(HOY)["salary"]
    assert (sal["mode"], sal["needs_match"], sal["done_cents"], sal["done"], sal["count"]) == \
        ("manual", False, 182000, True, 2)
    assert set(repo.reparto(HOY)) == {"start", "end", "salary", "mom", "savings", "revolut"}


def test_con_banco_y_sin_frase_no_se_adivina(empty_db):
    historia()
    banco("VIR INST Marta Ejemplo", 400, "2026-12-05")
    assert repo.salary_mode() == "falta" and repo.salary_rows() == []
    sal = repo.reparto(HOY)["salary"]
    assert (sal["done_cents"], sal["done"], sal["needs_match"], sal["date"]) == (0, False, True, None)
    assert sal["expected_cents"] == repo.get_cents("salary_cents")       # lo que se sabe: lo previsto


def test_con_frase_solo_cuenta_la_nomina_y_una_vez(empty_db):
    nominas = historia()
    repo.set_salary_phrases("talleres ñandú")
    assert sorted(r["id"] for r in repo.salary_rows()) == sorted(nominas)
    rep = repo.reparto(HOY)
    sal = rep["salary"]
    # La de noviembre llegó el 27, un día antes del día de cobro: es la del periodo que empieza el 28
    assert (rep["start"], sal["count"], sal["done_cents"], sal["done"], sal["mode"]) == \
        (date(2026, 11, 28), 1, 179000, True, "concepto")
    assert sal["date"] == date(2026, 11, 27)
    # …y no la cuenta también el periodo anterior, que tiene la suya
    anterior = repo.reparto(date(2026, 11, 20))["salary"]
    assert (anterior["count"], anterior["date"]) == (1, date(2026, 10, 28))
    # Sigue siendo un ingreso normal en los totales, una sola vez
    total = sum(r["amount_cents"] for r in repo._salary_incomes())
    assert repo.income_total("2026-01-01", "2026-12-31") == total
    marcadas = [t for t in repo.transactions() if t["salary_phrase"]]
    assert sorted(t["id"] for t in marcadas) == sorted(nominas) and len(repo.transactions()) == 5 + 12 + 1
    assert repo.transaction(nominas[0])["salary_phrase"] == "talleres ñandú"


def test_sugerencias_locales(empty_db):
    historia()
    cands = repo.salary_candidates(HOY)
    primero = cands[0]
    assert (primero["n"], primero["phrase"], primero["count"], primero["months"]) == (1, "TALLERES ÑANDÚ SARL", 5, 5)
    assert primero["typical_cents"] == 179200 and primero["matched"] is False and primero["typical_day"] in (27, 28, 29)
    assert all("Marta" not in c["phrase"] and "Mutua" not in c["phrase"] for c in cands)   # semanal y suelta: no
    repo.set_salary_phrases(primero["phrase"])
    assert repo.salary_candidates(HOY)[0]["matched"] is True and len(repo.salary_rows()) == 5


# ───────────────────────── pantallas ─────────────────────────

def _este_periodo():
    """Historia de ingresos del banco que acaba hoy; la última nómina cae en el periodo en curso."""
    hoy = date.today()
    inicio, _fin = repo.pay_period(hoy)
    nominas = historia(hoy)
    nominas.append(banco(EMPRESA, 1800, inicio))
    return nominas


def test_hoja_del_reparto_campo_y_sugerencias(web):
    _este_periodo()
    html = web.get("/ajustes/reparto").text
    assert "Concepto de tu nómina" in html and 'name="salary_match"' in html
    assert "Todavía no sé cuál es tu nómina" in html and "ya no cuento como nómina cualquier ingreso" in html
    assert "TALLERES ÑANDÚ SARL" in html and "Esta es mi nómina" in html and "6 veces" in html
    assert "Marta Ejemplo" not in html
    # Un toque: se guarda la frase de la sugerencia
    r = web.post("/ajustes/reparto/nomina", data={"phrase": "TALLERES ÑANDÚ SARL"}, follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    assert repo.salary_phrases() == ["TALLERES ÑANDÚ SARL"]
    html = web.get("/ajustes/reparto").text
    assert "Es tu nómina" in html and "Cuento como nómina solo los ingresos de Boursobank" in html
    assert ">TALLERES ÑANDÚ SARL</textarea>" in html
    for malo in ("", "VIR SEPA", "x" * 300):
        assert web.post("/ajustes/reparto/nomina", data={"phrase": malo}).status_code == 422
    assert repo.salary_phrases() == ["TALLERES ÑANDÚ SARL"]


def test_guardar_el_reparto_con_el_concepto(web):
    datos = {"salary": "1800", "payday": "28", "mom": "150", "savings": "600", "revolut_weekly": "40",
             "swile_monthly": "210"}
    r = web.post("/ajustes/reparto", data=datos | {"salary_match": " talleres  ñandú \r\nOtra Empresa SA\n"},
                 follow_redirects=False)
    assert r.status_code == 303 and repo.salary_phrases() == ["talleres ñandú", "Otra Empresa SA"]
    assert web.post("/ajustes/reparto", data=datos, follow_redirects=False).status_code == 303
    assert repo.salary_phrases() == ["talleres ñandú", "Otra Empresa SA"]        # sin el campo no se toca
    r = web.post("/ajustes/reparto", data=datos | {"salary_match": "VIR SEPA"})
    assert r.status_code == 422 and "no sirve como concepto" in r.text
    assert web.post("/ajustes/reparto", data=datos | {"salary_match": "a\n" * 900}).status_code == 422
    assert repo.salary_phrases() == ["talleres ñandú", "Otra Empresa SA"]
    assert web.post("/ajustes/reparto", data=datos | {"salary_match": "", "salary_match_sent": "1"},
                    follow_redirects=False).status_code == 303
    assert repo.salary_phrases() == []
    assert "Boursobank la llevas a mano" in web.get("/ajustes/reparto").text


def test_inicio_pide_la_nomina_y_luego_la_da_por_llegada(web):
    _este_periodo()
    html = web.get("/").text
    reparto = html.split('id="inicio-reparto-titulo"')[1]
    assert "Dime cuál es tu nómina" in reparto and 'href="/ajustes/reparto"' in reparto
    assert "Recibida" not in reparto
    repo.set_salary_phrases("talleres ñandú")
    reparto = web.get("/").text.split('id="inicio-reparto-titulo"')[1]
    assert "Dime cuál es tu nómina" not in reparto and "Recibida el " in reparto


def test_insignia_y_ficha_del_movimiento(web):
    nominas = _este_periodo()
    assert "Nómina</span>" not in web.get("/movimientos?cuenta=boursobank").text
    repo.set_salary_phrases("Talleres Ñandú")
    lista = web.get("/movimientos?cuenta=boursobank&tipo=ingreso").text
    assert lista.count(">Nómina</span>") >= 1
    ficha = web.get(f"/movimientos/{nominas[-1]}").text
    assert "Es tu nómina (coincide con «Talleres Ñandú»)" in ficha
    otro = next(t for t in repo.transactions() if not t["salary_phrase"])
    assert "Es tu nómina" not in web.get(f"/movimientos/{otro['id']}").text


# ───────────────────────── asistente ─────────────────────────

@pytest.fixture()
def chat(empty_db, fake_claude, monkeypatch):
    from app.main import app
    monkeypatch.setattr(fx, "refresh_in_background", lambda force=False: False)
    set_key()
    with TestClient(app) as c:
        c.fake = fake_claude
        yield c


def _ask(c, text, *replies):
    c.fake.replies.extend(replies)
    r = c.post("/asistente/preguntar", data={"pregunta": text}, headers=JSON)
    assert r.status_code == 200, r.text
    return r.json()


def test_asistente_candidatos_sin_nombres_y_tarjeta(chat):
    _este_periodo()
    data = _ask(chat, "¿cuál de mis ingresos es la nómina?", tool_message(tool_use("candidatos_nomina", {})),
                tool_message(tool_use("proponer_nomina", {"candidato": 1})), "Te lo he preparado.")
    peticiones = chat.fake.requests()
    leido = tool_results(peticiones[1])[0]["data"]["datos"]
    assert leido["candidatos"][0]["candidato"] == 1 and leido["candidatos"][0]["veces"] == 6
    assert "todavía no se sabe" in leido["como_se_reconoce_la_nomina"]
    # Nada de lo enviado a Claude lleva el nombre de quien paga (es una transferencia)
    enviado = "\n".join(str(p["messages"]) + str(p.get("system", "")) for p in peticiones).casefold()
    assert "talleres" not in enviado and "ñandú" not in enviado and "marta" not in enviado
    assert "la app todavía no sabe cuál" in str(peticiones[0]["messages"])
    tarjeta_modelo = tool_results(peticiones[2])[0]["data"]["tarjeta"]
    assert any("Candidato n.º 1" in linea for linea in tarjeta_modelo)
    # El dueño sí lo ve, y nada se guarda hasta que pulsa
    pid = data["propuestas"][0]
    assert "TALLERES ÑANDÚ SARL" in data["tarjetas"] and "Coincide con 6 ingresos" in data["tarjetas"]
    assert repo.salary_phrases() == []
    r = chat.post(f"/asistente/propuesta/{pid}/guardar", follow_redirects=False)
    assert "toast=Guardado" in r.headers["location"] and repo.salary_phrases() == ["TALLERES ÑANDÚ SARL"]
    assert repo.reparto()["salary"]["done"] is True
    r = chat.post(f"/asistente/propuesta/{pid}/deshacer", follow_redirects=False)
    assert "toast=Deshecho" in r.headers["location"] and repo.get_setting("salary_match") == ""


def test_asistente_frase_del_dueno_anadir_y_errores(chat):
    _este_periodo()
    repo.set_salary_phrases("Empresa Vieja SL")
    card = actions.propose("proponer_nomina", {"frase": "talleres ñandú"})
    assert card["title"] == "Concepto de tu nómina" and "«Empresa Vieja SL» → «talleres ñandú»" in card["lines"][0]
    assert actions.confirm(card["id"]) == (True, "Guardado") and repo.salary_phrases() == ["talleres ñandú"]
    assert actions.undo(card["id"])[0] and repo.salary_phrases() == ["Empresa Vieja SL"]
    card = actions.propose("proponer_nomina", {"frase": "talleres ñandú", "anadir": True})
    assert actions.confirm(card["id"])[0] and repo.salary_phrases() == ["Empresa Vieja SL", "talleres ñandú"]
    # Si el ajuste cambia entre la propuesta y el botón, no se pisa
    card = actions.propose("proponer_nomina", {"frase": "Otra Cosa SA"})
    repo.set_salary_phrases("cambiado a mano")
    assert actions.confirm(card["id"])[0] is False and repo.salary_phrases() == ["cambiado a mano"]
    for args, error in [({}, "una de las dos"), ({"frase": "x", "candidato": 1}, "una de las dos"),
                        ({"frase": "VIR SEPA"}, "no sirve"), ({"candidato": 9}, "no existe"),
                        ({"frase": "cambiado a mano"}, "nada que cambiar"), ({"frase": "a", "otro": 1}, "desconocidos")]:
        with pytest.raises(actions.ToolError, match=error):
            actions.propose("proponer_nomina", args)
    plan = actions.TOOLS["estado_del_plan"]["read"]({}, date.today())
    assert "concepto guardado" in plan["nomina"]["como_se_reconoce"]


def test_sin_claude_enlaza_al_ajuste(web):
    r = web.post("/asistente/preguntar", data={"pregunta": "Mi nómina es la transferencia de Talleres Ñandú"},
                 headers=JSON).json()
    assert r["fuente"] == "local" and 'href="/ajustes/reparto"' in r["html"] and "Concepto de tu nómina" in r["respuesta"]
    assert repo.get_setting("salary_match") == ""
    assert assistant.salary_setup_answer("¿Cuánto es mi nómina?") is None
    assert assistant.salary_setup_answer("cambia mi nómina a 1700") is None
    assert assistant.salary_setup_answer("¿Ha llegado la nómina?") is None


# ───────────────────────── revisión final ─────────────────────────

def test_la_frase_son_palabras_enteras_y_la_puntuacion_da_igual():
    # Un trozo de palabra no vale: una empresa de tres letras no es el apellido de alguien.
    assert repo.salary_phrase_in(["VIR INST OCEANE EJEMPLO"], ["CEA"]) is None
    assert repo.salary_phrase_in(["VIR SEPA M REDFERN"], ["EDF"]) is None
    assert repo.salary_phrase_in(["VIR SEPA CEA SACLAY 11/2026"], ["CEA"]) == "CEA"
    assert repo.salary_phrase_in(["VIR SEPA TALLERES NANDU"], ["talleres nan"]) is None
    # Guiones, comas, puntos y dos puntos no cambian nada, tampoco tras el «VIR SEPA».
    for texto in ("VIR SEPA ACME-SARL", "ACME, S.A.R.L.", "VIR SEPA: ACME SARL 12/2026", "acme   sarl"):
        assert repo.salary_phrase_in([texto], ["ACME SARL"]) == "ACME SARL", texto
    for frase in ("VIR SEPA: ACME SARL", "VIR. SEPA ACME SARL", "acme-sarl", "Acme S.A.R.L."):
        assert repo.salary_phrase_in(["VIR SEPA ACME SARL"], [frase]) == frase, frase
    assert repo.salary_norm("ACME, S.A.R.L. (Lyon)") == "acme sarl lyon"
    assert repo.salary_norm("M Redfern") == "m redfern"


def test_un_concepto_que_no_coincide_avisa_al_guardar_y_en_inicio(web):
    _este_periodo()
    datos = {"salary": "1800", "payday": "28", "mom": "150", "savings": "600", "revolut_weekly": "40",
             "swile_monthly": "210"}
    from urllib.parse import unquote_plus
    # Una letra de menos: se guarda (puede ser para una nómina que aún no ha llegado), pero se dice.
    r = web.post("/ajustes/reparto", data=datos | {"salary_match": "Talleres Ñand"}, follow_redirects=False)
    lugar = unquote_plus(r.headers["location"])
    assert r.status_code == 303 and "no coincide con ningún ingreso de Boursobank" in lugar and "kind=aviso" in lugar
    assert repo.salary_phrases() == ["Talleres Ñand"]
    sal = repo.reparto()["salary"]
    assert sal["mode"] == "concepto" and sal["done_cents"] == 0 and sal["no_match"] is True
    reparto = web.get("/").text.split('id="inicio-reparto-titulo"')[1]
    assert "Revisa el concepto de tu nómina" in reparto and 'href="/ajustes/reparto"' in reparto
    # La línea entera del banco, con el mes: coincide hoy y avisa de que el mes que viene no.
    r = web.post("/ajustes/reparto", data=datos | {"salary_match": "TALLERES ÑANDÚ SARL 13/2026"},
                 follow_redirects=False)
    assert "Quítale los números" in unquote_plus(r.headers["location"])
    # Bien escrito: sin aviso, y Inicio la da por llegada.
    r = web.post("/ajustes/reparto", data=datos | {"salary_match": "Talleres Ñandú"}, follow_redirects=False)
    lugar = unquote_plus(r.headers["location"])
    assert "toast=Reparto guardado" in lugar and "Ojo" not in lugar and "aviso" not in lugar
    assert repo.reparto()["salary"]["no_match"] is False
    assert "Revisa el concepto" not in web.get("/").text


def test_sin_ingresos_con_que_comparar_no_se_avisa(web):
    datos = {"salary": "1800", "payday": "28", "mom": "150", "savings": "600", "revolut_weekly": "40",
             "swile_monthly": "210", "salary_match": "Empresa Futura SA"}
    r = web.post("/ajustes/reparto", data=datos, follow_redirects=False)
    assert r.status_code == 303 and "Ojo" not in r.headers["location"]


def test_una_nomina_adelantada_es_la_del_periodo_que_empieza(empty_db):
    """Día de cobro 28; la de diciembre se adelanta al 22 por Navidad. No es un segundo pago del
    periodo que acaba, y el de enero no se queda sin nómina."""
    repo.set_salary_phrases("talleres ñandú")
    banco(EMPRESA, 1800, date(2026, 11, 27))
    banco(EMPRESA, 1810, date(2026, 12, 22))
    diciembre = repo.reparto(date(2026, 12, 24))["salary"]
    assert (diciembre["count"], diciembre["done_cents"], diciembre["date"]) == (1, 180000, date(2026, 11, 27))
    enero = repo.reparto(date(2027, 1, 5))["salary"]
    assert (enero["count"], enero["done_cents"], enero["date"], enero["done"]) == (1, 181000, date(2026, 12, 22), True)
    # Cada día pertenece a un solo periodo: ninguna nómina cuenta dos veces.
    veces = {}
    dia = date(2026, 10, 1)
    while dia < date(2027, 3, 1):
        inicio, fin = repo.pay_period(dia)
        veces.setdefault(inicio, repo.salary_received(inicio, fin)["count"])
        dia += timedelta(days=1)
    assert sum(veces.values()) == 2


def test_el_modelo_no_puede_sondear_nombres_con_proponer_nomina(empty_db):
    _este_periodo()
    hay = actions._p_nomina({"frase": "Marta"}, HOY)
    no_hay = actions._p_nomina({"frase": "Zzyzx Inexistente"}, HOY)
    # El dueño ve con cuántos ingresos coincide; al modelo le llega lo mismo en los dos casos.
    assert "Coincide con" in " ".join(hay["lines"]) and "no coincide" in " ".join(no_hay["lines"])
    assert hay["data"]["model_card"] == no_hay["data"]["model_card"]
    assert "Coincide" not in " ".join(hay["data"]["model_card"])
    # Los candidatos salen numerados, sin texto del movimiento, aunque el ingreso se apuntara a mano.
    for i in range(4):
        mes = repo.add_months(HOY.replace(day=1), -i - 1)
        repo.add_transaction("boursobank", 30000, "Paga extra de la abuela", when=mes.replace(day=5), kind="ingreso")
    leido = actions.TOOLS["candidatos_nomina"]["read"]({}, HOY)
    assert len(leido["candidatos"]) >= 2
    assert {c["etiqueta"] for c in leido["candidatos"]} == {f"Candidato n.º {c['candidato']}" for c in leido["candidatos"]}
    assert "abuela" not in str(leido).casefold() and "talleres" not in str(leido).casefold()


def test_preguntas_sobre_la_nomina_no_son_decir_cual_es():
    for pregunta in ("¿Ha llegado la transferencia de la nómina?",
                     "pasa 100 de la nómina con una transferencia al ahorro",
                     "¿ha llegado la nómina?", "mi nómina es de 1800", "¿de cuánto es mi nómina?"):
        assert assistant.salary_setup_answer(pregunta) is None, pregunta
    for frase in ("Mi nómina es la transferencia de Talleres Ñandú", "mi nómina viene de Talleres Ñandú",
                  "el concepto de mi nómina es Talleres"):
        assert assistant.salary_setup_answer(frase), frase


def test_las_tres_piezas_en_la_vista_de_una_cuenta(web):
    """Movimientos abierto desde Inicio con una cuenta: lleva la tarjeta de categorizar, la
    insignia de la nómina y la vuelta a esa misma vista al abrir un movimiento."""
    _este_periodo()
    repo.set_salary_phrases("Talleres Ñandú")
    repo.add_transaction("boursobank", 1890, "Sitio Inventado Raro", when=date.today(), kind="gasto")
    html = web.get("/movimientos?cuenta=boursobank").text
    assert "1 gasto sin categoría en Boursobank" in html and 'action="/movimientos/categorizar"' in html
    assert ">Nómina</span>" in html and "volver=" in html and 'href="/"' in html
    inicio = web.get("/").text
    assert 'href="/movimientos?cuenta=boursobank"' in inicio and "Recibida el " in inicio
