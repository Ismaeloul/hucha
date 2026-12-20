"""Regresiones de la revisión final: dinero (traspasos, pendientes, saldos a mano), privacidad
(qué sale hacia Claude) y pantallas que decían algo distinto de lo que pasaba."""
import json
from datetime import date, timedelta

import pytest

from tests.claude_fake import categorize_reply, fake_claude, set_key  # noqa: F401
from tests.test_banco_fake import BOURSO, LEP, REVOLUT, balance, days_ago, eb, tx, web  # noqa: F401
from tests.test_banco_sync import B, R, backdate, link, table, txs


def _period():
    return {"start": days_ago(30), "end": days_ago(0)}


# ───────────────────────── traspasos entre dos cuentas del banco ─────────────────────────

@pytest.mark.parametrize("order", [("boursobank", "revolut"), ("revolut", "boursobank")])
def test_una_compra_del_mismo_importe_no_se_casa_como_traspaso(eb, order):
    """45 € a Amazon y 45 € a Revolut el mismo día: el traspaso es el que nombra a Revolut."""
    from app import bank_sync, repo
    eb.transactions[B] = [tx("amz", "45.00", days_ago(2), name="AMAZON"),
                          tx("top", "45.00", days_ago(2), name="REVOLUT**1234*")]
    eb.transactions[R] = [tx("in", "45.00", days_ago(2), debit=False, name="Top-Up by *1234")]
    link("boursobank")
    link("revolut")
    for key in order:
        assert bank_sync.sync(key, first=True)["ok"]
    by = {t["description"]: t for t in txs()}
    assert len(by) == 2
    assert (by["AMAZON"]["kind"], by["AMAZON"]["counterpart_key"]) == ("gasto", None)
    assert (by["REVOLUT**1234*"]["kind"], by["REVOLUT**1234*"]["counterpart_key"]) == ("traspaso", "revolut")
    assert repo.spend_total(**_period()) == 4500 and repo.income_total(**_period()) == 0
    assert repo.reparto()["revolut"]["done_count"] <= 1
    for key in order + order:                                   # y repetir no cambia nada
        bank_sync.sync(key, first=True)
    assert {t["description"]: t["kind"] for t in txs()} == {"AMAZON": "gasto", "REVOLUT**1234*": "traspaso"}


def test_un_gasto_y_un_ingreso_iguales_sin_relacion_no_son_un_traspaso(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx("shop", "20.00", days_ago(2), name="CARREFOUR")]
    eb.transactions[R] = [tx("ana", "20.00", days_ago(1), debit=False, name="Ana Garcia", remit=["Cena"])]
    link("boursobank")
    link("revolut")
    bank_sync.sync("boursobank", first=True)
    assert bank_sync.sync("revolut", first=True)["transfers"] == 0
    assert sorted((t["kind"], t["description"]) for t in txs()) == [("gasto", "CARREFOUR"), ("ingreso", "Ana Garcia")]
    assert repo.spend_total(**_period()) == 2000 and repo.income_total(**_period()) == 2000
    assert table("bank_ignored") == []


# ───────────────────────── saldos llevados a mano ─────────────────────────

def _lep_a_mano(eb, when):
    from app import bank_sync, repo
    repo.set_balance("lep", 500000)
    eb.transactions[B] = [tx("t", "200.00", when, remit=["VIR VERS LEP"])]
    link()
    bank_sync.sync("boursobank", first=True)
    (t,) = txs()
    assert (t["kind"], t["counterpart_key"]) == ("traspaso", "lep")
    return t


def test_borrar_un_traspaso_antiguo_importado_no_toca_el_saldo_a_mano(eb):
    """El saldo puesto a mano ya incluía ese traspaso: al importarlo no se sumó, al borrarlo no se resta."""
    from app import repo
    t = _lep_a_mano(eb, days_ago(300))
    assert balance("lep") == 500000
    assert repo.delete_transaction(t["id"])
    assert balance("lep") == 500000 and balance("boursobank") == 0


def test_cambiar_un_traspaso_antiguo_importado_no_toca_el_saldo_a_mano(eb):
    from app import repo
    t = _lep_a_mano(eb, days_ago(300))
    repo.update_transaction(t["id"], kind="gasto")
    assert balance("lep") == 500000 and balance("boursobank") == 0
    assert repo.transaction(t["id"])["kind"] == "gasto"


def test_borrar_un_traspaso_que_si_movio_el_saldo_lo_deshace(eb):
    from app import bank_sync, repo
    repo.set_balance("lep", 500000)
    link()
    backdate()
    eb.transactions[B] = [tx("t", "200.00", days_ago(1), remit=["VIR VERS LEP"])]
    assert bank_sync.sync("boursobank", first=True)["manual_adjusted"] == 1
    assert balance("lep") == 520000
    assert repo.delete_transaction(txs()[0]["id"])
    assert balance("lep") == 500000 and balance("boursobank") == 0      # la del banco la fija el banco: ni se toca


def test_traspaso_del_dia_de_la_conexion_se_pregunta(eb, web):
    """Conectas el banco y ese mismo día mueves 200 € al LEP: Hucha no adivina, pregunta."""
    from app import bank_sync
    t = _lep_a_mano(eb, days_ago(0))
    assert balance("lep") == 500000
    page = web.get("/banco").text
    assert "Por revisar" in page and f'action="/banco/revisar/{t["id"]}"' in page and "LEP" in page
    assert web.get("/").status_code == 200
    assert web.post(f"/banco/revisar/{t['id']}", data={"decision": "otra"}, follow_redirects=False).status_code == 303
    assert balance("lep") == 500000 and len(bank_sync.pending_reviews()) == 1
    r = web.post(f"/banco/revisar/{t['id']}", data={"decision": "sumar"}, follow_redirects=False)
    assert r.status_code == 303 and balance("lep") == 520000
    r = web.post(f"/banco/revisar/{t['id']}", data={"decision": "sumar"}, follow_redirects=False)
    assert r.status_code == 303 and "kind=aviso" in r.headers["location"] and balance("lep") == 520000
    assert "Por revisar" not in web.get("/banco").text
    assert web.post("/banco/revisar/999999", data={"decision": "sumar"}, follow_redirects=False).status_code == 303
    assert web.post("/banco/revisar/0", data={"decision": "sumar"}).status_code in (404, 422)
    # y borrar ahora el traspaso deshace justo lo que se aplicó
    from app import repo
    repo.delete_transaction(t["id"])
    assert balance("lep") == 500000


def test_traspaso_por_revisar_que_ya_estaba_contado(eb, web):
    from app import bank_sync, repo
    t = _lep_a_mano(eb, days_ago(0))
    r = web.post(f"/banco/revisar/{t['id']}", data={"decision": "incluido"}, follow_redirects=False)
    assert r.status_code == 303 and balance("lep") == 500000 and bank_sync.pending_reviews() == []
    repo.delete_transaction(t["id"])
    assert balance("lep") == 500000


def test_saldos_no_pisa_las_cuentas_que_fija_el_banco(eb, web):
    from app import bank_sync
    eb.set_balance(B, "1000.00")
    link()
    bank_sync.sync("boursobank", first=True)
    assert balance("boursobank") == 100000
    page = web.get("/ajustes/saldos").text
    assert 'name="boursobank"' not in page and "Lo fija el banco" in page and 'name="revolut"' in page
    r = web.post("/ajustes/saldos", data={"boursobank": "5,00", "revolut": "40,00", "swile": "", "lep": "", "livret_a": ""},
                 follow_redirects=False)
    assert r.status_code == 303
    assert balance("boursobank") == 100000 and balance("revolut") == 4000


def test_cuenta_alimentada_sin_saldo_del_banco_no_se_presenta_como_del_banco(eb, web):
    """El banco manda los movimientos del LEP pero no su saldo: la pantalla no puede decir «del banco»."""
    from app import bank_sync
    eb.set_balance(B, "1000.00")
    link("boursobank", accounts=[BOURSO, LEP])
    bank_sync.sync("boursobank", first=True)
    assert "lep" in bank_sync.fed_keys() and bank_sync.balance_keys() == {"boursobank"}
    page = web.get("/ajustes/conexion/boursobank").text
    assert "LEP · saldo a mano" in page and "LEP · del banco" not in page
    assert "no su saldo" in page and 'name="lep"' in page          # y se puede seguir poniendo a mano
    assert 'name="lep"' in web.get("/ajustes/saldos").text


# ───────────────────────── pendientes del banco ─────────────────────────

def test_los_pendientes_no_cuentan_ni_se_editan(eb, web):
    from app import bank_sync, repo
    repo.set_balance("revolut", 1000)
    eb.transactions[B] = [tx("a", "10.00", days_ago(1), name="Super"),
                          tx(None, "45.00", days_ago(0), name="REVOLUT**1234*", status="PDNG"),
                          tx(None, "50.00", days_ago(0), debit=False, name="Devolución", status="PDNG")]
    link()
    backdate()
    bank_sync.sync("boursobank", first=True)
    assert repo.spend_total(**_period()) == 1000 and repo.income_total(**_period()) == 0
    assert sum(c["spent_cents"] for c in repo.spend_by_category(**_period())) == 1000
    pend = next(t for t in txs() if t["pending"] and t["kind"] == "gasto")
    # cambiarlo a traspaso movía el saldo de Revolut y, al asentarse, se volvía a mover
    with pytest.raises(ValueError):
        repo.update_transaction(pend["id"], kind="traspaso", counterpart="revolut")
    r = web.post(f"/movimientos/{pend['id']}", data={"description": "Otra cosa", "amount": "45,00", "date": days_ago(0),
                                                    "account": "boursobank", "kind": "traspaso", "counterpart": "revolut"},
                 follow_redirects=False)
    assert r.status_code == 422 and "pendiente" in r.text
    assert balance("revolut") == 1000 and repo.transaction(pend["id"])["kind"] == "gasto"
    page = web.get(f"/movimientos/{pend['id']}").text
    assert "no cuenta en los totales" in page and "movimiento-editar bg-" not in page
    assert web.get("/movimientos").status_code == 200 and web.get("/").status_code == 200
    repo.update_transaction(pend["id"], category="otros")              # la categoría sí
    # al asentarse es un traspaso y mueve Revolut una sola vez
    eb.transactions[B] = [tx("a", "10.00", days_ago(1), name="Super"), tx("top", "45.00", days_ago(0), name="REVOLUT**1234*")]
    bank_sync.sync("boursobank")
    assert [t["kind"] for t in txs() if t["description"].startswith("REVOLUT")] == ["traspaso"]
    assert not any(t["pending"] for t in txs()) and repo.spend_total(**_period()) == 1000


def test_borrar_un_pendiente_no_mueve_saldos(eb):
    from app import bank_sync, repo
    eb.set_balance(B, "100.00")
    eb.transactions[B] = [tx(None, "4.20", days_ago(0), name="Bar", status="PDNG")]
    link()
    bank_sync.sync("boursobank", first=True)
    assert repo.delete_transaction(txs()[0]["id"]) and balance("boursobank") == 10000


def test_pendiente_y_su_entrada_asentada_no_cuentan_doble(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx(None, "45.00", days_ago(0), name="REVOLUT**1234*", status="PDNG")]
    eb.transactions[R] = [tx("in", "45.00", days_ago(0), debit=False, name="Top-Up by *1234")]
    link("boursobank")
    link("revolut")
    bank_sync.sync("revolut", first=True)
    bank_sync.sync("boursobank", first=True)
    assert repo.spend_total(**_period()) == 0                          # el pendiente no es un gasto


# ───────────────────────── lo que sale hacia Claude ─────────────────────────

def _coded(row, code):
    row["bank_transaction_code"] = {"description": code}
    return row


def test_nombres_de_personas_del_banco_no_salen_hacia_claude(eb, fake_claude):
    """En una transferencia la «descripción» es el nombre de la persona y el VIR va en el texto del banco."""
    from app import bank_sync, categorizer, db
    eb.transactions[B] = [
        tx("mama", "200.00", days_ago(3), name="MME MARIA LOPEZ GARCIA", remit=["VIR SEPA MENSUEL"]),
        tx("amigo", "30.00", days_ago(3), name="JEAN MARTIN"),                           # sin marca: no se sabe qué es
        tx("casero", "600.00", days_ago(3), name="PIERRE DURAND", remit=["LOYER DECEMBRE"]),
        tx("zap", "45.00", days_ago(2), name="ZAPATERIA LOLA", remit=["CARTE 15/12", "PARIS"]),
        tx("gym", "29.00", days_ago(2), name="SALLE ARENA", remit=["PRLV SEPA SALLE ARENA"]),
    ]
    eb.transactions[R] = [
        _coded(tx("r1", "12.00", days_ago(2), name="To Laura Gomez"), "TRANSFER"),
        _coded(tx("r2", "15.00", days_ago(2), name="Laura Gomez"), "TRANSFER"),
        _coded(tx("r3", "9.00", days_ago(2), name="Librairie Ombres"), "CARD_PAYMENT"),
    ]
    link("boursobank")
    link("revolut")
    bank_sync.sync("boursobank", first=True)
    bank_sync.sync("revolut", first=True)
    with db.connect() as con:
        codes = dict(con.execute("SELECT description, bank_code FROM transactions"))
    assert codes["Librairie Ombres"] == "CARD_PAYMENT" and codes["Laura Gomez"] == "TRANSFER" and codes["JEAN MARTIN"] is None
    set_key()
    fake_claude.replies = [categorize_reply({"zapateria lola": "ropa", "salle arena": "ocio", "librairie ombres": "ocio"})]
    categorizer.categorize_pending()
    sent = json.dumps(fake_claude.requests(), ensure_ascii=False).lower()
    assert "zapateria lola" in sent and "salle arena" in sent and "librairie ombres" in sent
    for name in ("maria", "lopez", "garcia", "jean", "martin", "pierre", "durand", "laura", "gomez"):
        assert name not in sent, name


def test_el_gasto_mas_grande_del_resumen_tampoco_lleva_el_nombre(eb):
    from app import bank_sync
    from app.routes import resumen
    monday = date.today() - timedelta(days=date.today().weekday())
    eb.transactions[B] = [tx("mama", "200.00", monday.isoformat(), name="MME MARIA LOPEZ GARCIA", remit=["VIR SEPA MENSUEL"]),
                          tx(None, "999.00", monday.isoformat(), name="HOTEL PENDIENTE", status="PDNG")]
    link()
    bank_sync.sync("boursobank", first=True)
    figures = resumen.figures(resumen._week(monday))
    text = json.dumps(figures, ensure_ascii=False, default=str).lower()
    assert "maria" not in text and "lopez" not in text and "hotel" not in text      # ni el pendiente ni la persona
    assert "200" in json.dumps(figures["gasto_mas_grande"])                         # el importe sí


# ───────────────────────── colchón ─────────────────────────

def test_suscripcion_cobrada_un_dia_antes_no_se_resta_dos_veces(eb):
    """Netflix se cobra el día antes de su día: ya está en el saldo, el colchón no lo vuelve a restar."""
    from app import bank_sync, db, repo
    today = date.today()
    if today.day >= 28:
        pytest.skip("a final de mes el día siguiente cae en otro mes")
    with db.connect() as con:
        con.execute("INSERT INTO subscriptions (name, price_cents, currency, billing_day, account)"
                    " VALUES ('Netflix', 1399, 'EUR', ?, 'Boursobank')", (today.day + 1,))
    assert repo.subscription_charges_due("Boursobank", today)[0] == 1399
    eb.transactions[B] = [tx("nf", "13.99", today.isoformat(), name="NETFLIX.COM", remit=["CARTE NETFLIX.COM"])]
    eb.set_balance(B, "1000.00")
    link()
    bank_sync.sync("boursobank", first=True)
    assert repo.subscription_charges_due("Boursobank", today) == (0, [])
    assert repo.colchon_real(today)["colchon_cents"] == 100000
