"""Reglas de clasificación de lo que llega del banco: reembolsos, movimientos propios, lo que
no se importa, la reclasificación de lo ya importado y los totales con reembolsos.
Todos los nombres, textos e importes son inventados (con la forma de los que da el banco)."""
import json
from datetime import date

import pytest
from fastapi.testclient import TestClient

from tests.test_banco_fake import account, days_ago, eb, tx  # noqa: F401
from tests.test_banco_sync import B, R, backdate, link, snapshot, txs

DUENO = "LUCAS MARTIN FERRER SOTO"
REV = account("uid-revolut-1", "hashrevolut000001dddd", DUENO, "CACC", "LT121000011101001000")
H = [frozenset("lucas martin ferrer soto".split())]
TOPUP = "Recarga con Apple Pay desde tu tarjeta *1234"
POCKET = "Movido a «Vacaciones» (Revolut)"
ATM = "Efectivo en cajero · Banco Uno"


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


def link_rev():
    link("revolut", accounts=[REV], mapping={R: "revolut"})


def cls(debit, party, raw, code="", key="revolut"):
    from app import bank_sync
    c = bank_sync.classify(debit, party, raw, code, key, H)
    return c["kind"], c["description"], c["own"], c["target"], c["category"]


def by_desc(key=None):
    return {t["description"]: t for t in txs(key)}


def one(kind, description):
    return next(t for t in txs() if t["kind"] == kind and t["description"] == description)


# ───────────────────────── quién es el dueño ─────────────────────────

def test_nombre_del_titular_y_variantes(eb):
    from app import bank_sync
    link_rev()
    holders = bank_sync.holder_names()
    assert holders == H
    for own in ("Lucas Martin Ferrer Soto", "MARTIN LUCAS", "M LUCAS MARTIN FERRER", "Lucas Martin Ferrer So",
                "lucas martín"):
        assert bank_sync.is_self(own, holders), own
    # Un familiar comparte apellidos, no el nombre; una sola palabra no basta; un comercio tampoco.
    for other in ("Hugo Martin Ferrer Soto", "MADAME MARTIN FERRER INES", "Martin", "Lucas", "", "Bershka",
                  "Lucas Vidal"):
        assert not bank_sync.is_self(other, holders), other


def test_nombre_de_producto_no_es_un_titular(eb):
    from app import bank_sync
    link()                                            # «Compte bancaire»
    link("revolut")                                   # «Main»
    assert bank_sync.holder_names() == []
    # Sin nombre de titular no hay «de mí para mí»: nada se convierte en traspaso por un nombre.
    c = bank_sync.classify(False, DUENO, "Payment from Lucas Martin Ferrer Soto", "TOPUP", "revolut", [])
    assert (c["kind"], c["own"]) == ("ingreso", None)


# ───────────────────────── clasificación (función pura) ─────────────────────────

@pytest.mark.parametrize("party, raw, code, description", [
    (DUENO, "Refund from Bershka", "CARD_REFUND", "Bershka"),
    ("", "Refund from Bershka", "", "Bershka"),                        # sin tipo de operación: por el texto
    ("", "Refund from Revolut for Tienda Online claim", "CARD_CHARGEBACK", "Tienda Online"),
    ("", "Klar*lmartin Ferrer", "CARD_CREDIT", "Klarna"),
    ("Zalando", "Zalando Payments", "CARD_CREDIT", "Zalando"),
    ("", "Plan termination refund", "CHARGE_REFUND", "Plan termination refund"),
    ("FNAC", "AVOIR CARTE 12/03 FNAC PARIS", "", "FNAC"),
])
def test_devoluciones_son_reembolsos_con_el_nombre_del_comercio(party, raw, code, description):
    assert cls(False, party, raw, code)[:2] == ("reembolso", description)


def test_un_cargo_nunca_es_un_reembolso():
    assert cls(True, "Bershka", "Bershka", "CARD_REFUND")[0] == "gasto"


@pytest.mark.parametrize("debit, party, raw, code, expected", [
    # cambio de moneda: ni gasto ni ingreso, en los dos sentidos
    (True, "", "Exchanged to TRY", "EXCHANGE", ("traspaso", "Cambio a TRY", "sale", None, None)),
    (False, "", "Exchanged to EUR", "EXCHANGE", ("traspaso", "Cambio a EUR", "entra", None, None)),
    # bolsillos de Revolut
    (True, "", "To EUR Vacaciones", "TRANSFER", ("traspaso", POCKET, "sale", None, None)),
    (True, "", "To EUR MB:5949-aa01", "TRANSFER", ("traspaso", "Movido a otro bolsillo de Revolut", "sale", None, None)),
    (False, "", "To EUR Personal", "TRANSFER", ("traspaso", "Traído de otro bolsillo de Revolut", "entra", None, None)),
    # recarga con una tarjeta propia: no se da por hecho de qué banco es
    (False, "", "Apple Pay Top-Up by *1234", "TOPUP", ("traspaso", TOPUP, "entra", None, None)),
    (False, DUENO, "Payment by *9876", "TOPUP", ("traspaso", "Recarga desde tu tarjeta *9876", "entra", None, None)),
    # la otra parte es el propio dueño
    (False, DUENO, "Virement depuis BoursoBank | Payment from Lucas Martin Ferrer Soto", "TOPUP",
     ("traspaso", "Virement depuis BoursoBank", "entra", "boursobank", None)),
    (False, "MARTIN LUCAS", "Payment from Lucas Martin", "TOPUP", ("traspaso", "De otra cuenta tuya", "entra", None, None)),
    (True, "Lucas Martin Ferrer", "Sent from Revolut | To Lucas Martin Ferrer", "TRANSFER",
     ("traspaso", "A otra cuenta tuya", "sale", None, None)),
    (False, "", "VIREMENT DE MARTIN LUCAS", "TRANSFER", ("traspaso", "De otra cuenta tuya", "entra", None, None)),
    # dinero de otras personas: ingreso, con su nombre (también un familiar con los mismos apellidos)
    (False, "", "From Ines Vidal", "TRANSFER", ("ingreso", "Ines Vidal", None, None, None)),
    (False, "Hugo Martin Ferrer Soto", "Payment from Hugo Martin Ferrer Soto", "TOPUP",
     ("ingreso", "Hugo Martin Ferrer Soto", None, None, None)),
    (False, "CAF DE PARIS", "PRESTATION 0625", "TOPUP", ("ingreso", "CAF DE PARIS", None, None, None)),
    # a otras personas: gasto, categoría neutra por defecto
    (True, "Ines Vidal", "To Ines Vidal", "TRANSFER", ("gasto", "Ines Vidal", None, None, "otros")),
    (True, "Hugo Martin Ferrer Soto", "Cena | To Hugo Martin Ferrer Soto", "TRANSFER",
     ("gasto", "Hugo Martin Ferrer Soto", None, None, "otros")),
    # pasarela de pago: el nombre útil va en el texto
    (False, "MANGOPAY", "Ropita 778812 | Payment from Mangopay", "TOPUP", ("ingreso", "Ropita", None, None, None)),
    # suscripciones compartidas: la parte de los demás
    (False, "LEMONWAY", "SPLIIIT-445566 | Payment from Lemonway", "TOPUP",
     ("reembolso", "Spliiit", None, None, "suscripciones")),
    (False, "Stripe", "SHARESUB | Payment from Stripe", "TOPUP", ("reembolso", "Sharesub", None, None, "suscripciones")),
    # efectivo y comisiones: gasto
    (True, "", "Cash at Banco Uno", "ATM", ("gasto", ATM, None, None, "otros")),
    (True, "", "Cash at 000123456", "ATM", ("gasto", "Efectivo en cajero", None, None, "otros")),
    (True, "", "Premium plan fee", "CHARGE", ("gasto", "Premium plan fee", None, None, "suscripciones")),
    (True, "", "Card delivery fee", "FEE", ("gasto", "Card delivery fee", None, None, "otros")),
    # compras normales: intactas (también un comercio que empieza por «To»)
    (True, "To Go Sushi", "To Go Sushi", "CARD_PAYMENT", ("gasto", "To Go Sushi", None, None, None)),
    (True, "Panaderia Sol", "Panaderia Sol", "CARD_PAYMENT", ("gasto", "Panaderia Sol", None, None, None)),
])
def test_reglas_de_clasificacion(debit, party, raw, code, expected):
    assert cls(debit, party, raw, code) == expected


def test_la_descripcion_nunca_es_el_nombre_del_dueno():
    from app import bank_sync
    for debit, party, raw, code in [(False, DUENO, "Refund from Bershka", "CARD_REFUND"), (False, DUENO, "", "TOPUP"),
                                    (True, DUENO, "Lucas Martin Ferrer Soto", "TRANSFER"),
                                    (False, DUENO, "Balance migration to another region", "TRANSFER"),
                                    (False, "M LUCAS MARTIN", "Payment from M Lucas Martin", "TOPUP")]:
        description = cls(debit, party, raw, code)[1]
        assert not bank_sync.is_self(description, H) and "martin" not in description.lower(), description


def test_cuenta_propia_nombrada_solo_por_un_camino_posible():
    # Desde Boursobank, un cargo que nombra a Revolut es un envío a Revolut…
    assert cls(True, "REVOLUT**1234*", "CARTE 12/03", "", key="boursobank")[3] == "revolut"
    # …pero en Revolut, «Revolut» en el texto no es otra cuenta.
    assert cls(True, "Lucas Martin", "Sent from Revolut | To Lucas Martin", "TRANSFER")[3] is None
    # Un tercero que nombra a Boursobank no convierte el ingreso en un movimiento propio.
    kind, _, own, _, _ = cls(False, "Ines Vidal", "Virement depuis BoursoBank | From Ines Vidal", "TRANSFER")
    assert (kind, own) == ("ingreso", None)


# ───────────────────────── importación ─────────────────────────

def revolut_rows():
    return [
        tx("buy", "75.27", days_ago(20), name="Bershka", remit=["Bershka"], code="CARD_PAYMENT"),
        tx("ref", "75.27", days_ago(6), debit=False, name=DUENO, remit=["Refund from Bershka"], code="CARD_REFUND"),
        tx("top", "50.00", days_ago(5), debit=False, remit=["Apple Pay Top-Up by *1234"], code="TOPUP"),
        tx("pock", "30.00", days_ago(5), remit=["To EUR Vacaciones"], code="TRANSFER"),
        tx("exch", "20.00", days_ago(4), remit=["Exchanged to TRY"], code="EXCHANGE"),
        tx("atm", "40.00", days_ago(4), remit=["Cash at Banco Uno"], code="ATM"),
        tx("fee", "7.99", days_ago(3), remit=["Premium plan fee"], code="CHARGE"),
        tx("pers", "12.00", days_ago(3), name="Ines Vidal", remit=["To Ines Vidal"], code="TRANSFER"),
        tx("from", "15.00", days_ago(2), debit=False, name="Ines Vidal", remit=["From Ines Vidal"], code="TRANSFER"),
        tx("spl", "4.50", days_ago(2), debit=False, name="LEMONWAY", remit=["SPLIIIT-445566", "Payment from Lemonway"],
           code="TOPUP"),
    ]


def test_importacion_clasifica_y_no_mueve_saldos(eb):
    from app import bank_sync, repo
    eb.transactions[R] = revolut_rows()
    eb.set_balance(R, "321.00")
    link_rev()
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["new"] == 10 and report["refunds"] == 2 and report["own"] == 3
    rows = by_desc()
    refund = one("reembolso", "Bershka")
    assert refund["amount_cents"] == 7527 and refund["account_key"] == "revolut"
    top = rows[TOPUP]
    assert (top["kind"], top["amount_cents"], top["counterpart_key"], top["transfer_label"]) == \
        ("traspaso", 5000, None, "fuera → " + top["account_name"])
    assert (rows[POCKET]["kind"], rows[POCKET]["amount_cents"], rows[POCKET]["counterpart_key"]) == ("traspaso", -3000, None)
    assert rows[POCKET]["transfer_label"] == rows[POCKET]["account_name"] + " → fuera"
    assert rows["Cambio a TRY"]["kind"] == "traspaso"
    assert (rows[ATM]["kind"], rows["Premium plan fee"]["kind"]) == ("gasto", "gasto")
    assert [(t["kind"], t["amount_cents"]) for t in txs() if t["description"] == "Ines Vidal"] == \
        [("gasto", -1200), ("ingreso", 1500)]
    assert rows["Spliiit"]["kind"] == "reembolso"
    # el saldo es el del banco y ninguna otra cuenta se ha tocado
    balances = {a["key"]: a["balance_cents"] for a in repo.accounts()}
    assert balances["revolut"] == 32100 and balances["boursobank"] == 0
    # nada lleva el nombre del dueño
    assert not [t for t in txs() if bank_sync.is_self(t["description"], H)]
    # gastado del periodo: compras, cajero, cuota y envío a una persona, menos los dos reembolsos
    assert repo.spend_breakdown(days_ago(40), days_ago(0)) == {
        "gross_cents": 7527 + 4000 + 799 + 1200, "refunds_cents": 7527 + 450, "spent_cents": 4000 + 799 + 1200 - 450}
    assert repo.income_total(days_ago(40), days_ago(0)) == 1500


def test_categorias_por_defecto_y_la_del_reembolso(eb):
    from app import bank_sync, repo
    eb.transactions[R] = revolut_rows()
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    rows = by_desc()
    assert rows["Spliiit"]["category_key"] == "suscripciones"
    assert rows[ATM]["category_key"] == "otros"
    assert rows["Premium plan fee"]["category_key"] == "suscripciones"
    person = one("gasto", "Ines Vidal")
    assert person["category_key"] == "otros" and person["category_source"] == "regla"
    # el reembolso toma la categoría que tenga su compra
    buy = one("gasto", "Bershka")
    repo.update_transaction(buy["id"], category="ocio")
    with_cat = one("reembolso", "Bershka")
    if with_cat["category_key"] != "ocio":
        from app import db
        with db.connect() as con:
            con.execute("UPDATE transactions SET category_id = NULL, category_source = NULL WHERE id = ?", (with_cat["id"],))
        assert bank_sync.apply_bank_categories()["reembolsos"] == 1
    refund = one("reembolso", "Bershka")
    assert refund["category_key"] == "ocio" and refund["category_source"] == "regla"
    # repetirlo no cambia nada, y lo que el dueño elige a mano no se pisa
    before = snapshot()
    assert bank_sync.apply_bank_categories() == {"por_defecto": 0, "reembolsos": 0}
    assert snapshot() == before
    from app import categorizer
    repo.update_transaction(person["id"], category="hogar")
    categorizer.mark_manual(person["id"])
    bank_sync.apply_bank_categories()
    assert next(t for t in txs() if t["id"] == person["id"])["category_key"] == "hogar"


def test_reembolso_sigue_a_la_compra_del_mismo_importe(eb):
    from app import bank_sync, db
    eb.transactions[R] = [
        tx("a", "19.99", days_ago(30), name="Tienda Luna", remit=["Tienda Luna"], code="CARD_PAYMENT"),
        tx("b", "60.00", days_ago(12), name="Tienda Luna", remit=["Tienda Luna"], code="CARD_PAYMENT"),
        tx("c", "19.99", days_ago(3), debit=False, remit=["Refund from Tienda Luna"], code="CARD_REFUND"),
        tx("d", "8.00", days_ago(2), debit=False, remit=["Refund from Comercio Desconocido Xyz"], code="CARD_REFUND"),
    ]
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    with db.connect() as con:
        cats = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM categories")}
        con.execute("UPDATE transactions SET category_id = ?, category_source = 'manual' WHERE amount_cents = -1999", (cats["ocio"],))
        con.execute("UPDATE transactions SET category_id = ?, category_source = 'manual' WHERE amount_cents = -6000", (cats["hogar"],))
        con.execute("UPDATE transactions SET category_id = NULL, category_source = NULL WHERE kind = 'reembolso'")
    bank_sync.apply_bank_categories()
    with_cat = {t["amount_cents"]: t["category_key"] for t in txs() if t["kind"] == "reembolso"}
    assert with_cat[1999] == "ocio"                   # la compra del mismo importe, no la más reciente
    assert with_cat[800] is None                      # comercio sin compras ni reglas: sin categoría


def test_pendiente_clasificado_pero_nunca_traspaso(eb):
    from app import bank_sync
    eb.transactions[R] = [
        tx(None, "9.00", days_ago(0), debit=False, name=DUENO, remit=["Refund from Bershka"], status="PDNG", code="CARD_REFUND"),
        tx(None, "25.00", days_ago(0), debit=False, remit=["Apple Pay Top-Up by *1234"], status="PDNG", code="TOPUP"),
    ]
    link_rev()
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["pending"] == 2
    kinds = {t["description"]: (t["kind"], t["pending"]) for t in txs()}
    assert kinds == {"Bershka": ("reembolso", True), TOPUP: ("ingreso", True)}


def test_resincronizar_no_duplica_ni_cambia_nada(eb):
    from app import bank_sync
    eb.transactions[R] = revolut_rows()
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    before = snapshot()
    again = bank_sync.sync("revolut", full=True)
    assert again["ok"] and again["new"] == 0 and again["known"] == 10 and again["full"] and not again["first"]
    assert snapshot() == before
    assert bank_sync.sync("revolut")["new"] == 0 and snapshot() == before


@pytest.mark.parametrize("order", [("boursobank", "revolut"), ("revolut", "boursobank")])
def test_envio_entre_mis_bancos_en_los_dos_ordenes(eb, order):
    """Sale de Boursobank nombrando a Revolut; en Revolut llega como «Payment from <yo>»."""
    from app import bank_sync, repo
    eb.transactions[B] = [tx("out", "200.00", days_ago(3), name="REVOLUT**1234*", remit=["VIR INST REVOLUT"])]
    eb.transactions[R] = [tx("in", "200.00", days_ago(2), debit=False, name=DUENO,
                             remit=["Virement depuis BoursoBank", "Payment from Lucas Martin Ferrer Soto"], code="TOPUP")]
    eb.set_balance(B, "1000.00")
    eb.set_balance(R, "300.00")
    link("boursobank")
    link_rev()
    for key in order:
        assert bank_sync.sync(key, first=True)["ok"]
    rows = txs()
    assert len(rows) == 1
    assert (rows[0]["kind"], rows[0]["account_key"], rows[0]["counterpart_key"], rows[0]["amount_cents"]) == \
        ("traspaso", "boursobank", "revolut", -20000)
    assert {a["key"]: a["balance_cents"] for a in repo.accounts() if a["key"] in ("boursobank", "revolut")} == \
        {"boursobank": 100000, "revolut": 30000}
    before = snapshot()
    for key in order:
        assert bank_sync.sync(key)["new"] == 0
    assert bank_sync.reclassify()["changed"] == 0
    assert snapshot() == before
    assert repo.spend_total(days_ago(30), days_ago(0)) == 0 and repo.income_total(days_ago(30), days_ago(0)) == 0


@pytest.mark.parametrize("order", [("boursobank", "revolut"), ("revolut", "boursobank")])
def test_de_mi_para_mi_sin_nombrar_la_cuenta_se_casa_entre_bancos(eb, order):
    """Ninguno de los dos textos nombra el otro banco, pero los dos dicen que la otra parte soy yo."""
    from app import bank_sync
    bourso = account("uid-bourso-1", "hashbourso0000001aaaa", "M LUCAS MARTIN FERRER SOTO", "CACC",
                     "FR7612345678901234567894321")
    eb.transactions[B] = [tx("out", "80.00", days_ago(3), name="Lucas Martin", remit=["VIR SEPA"])]
    eb.transactions[R] = [tx("in", "80.00", days_ago(2), debit=False, name="MARTIN LUCAS",
                             remit=["Payment from Lucas Martin"], code="TOPUP"),
                          tx("pk", "80.00", days_ago(2), debit=False, remit=["To EUR Personal"], code="TRANSFER")]
    link("boursobank", accounts=[bourso], mapping={B: "boursobank"})
    link_rev()
    for key in order:
        assert bank_sync.sync(key, first=True)["ok"]
    rows = [(t["kind"], t["account_key"], t["counterpart_key"], t["amount_cents"]) for t in txs()]
    assert sorted(rows, key=str) == sorted([("traspaso", "boursobank", "revolut", -8000),
                                            ("traspaso", "revolut", None, 8000)], key=str)   # el bolsillo no se casa
    before = snapshot()
    for key in order:
        assert bank_sync.sync(key)["new"] == 0
    assert snapshot() == before


def test_recarga_antigua_desde_boursobank_llevado_a_mano(eb):
    """Boursobank sin conectar: el traspaso se reconoce por el texto; como es anterior al saldo
    que el dueño lleva a mano, ese saldo no se toca."""
    from app import bank_sync, repo
    repo.set_balance("boursobank", 50000)
    eb.transactions[R] = [tx("old", "100.00", days_ago(30), debit=False, name=DUENO,
                             remit=["Virement depuis BoursoBank", "Payment from Lucas Martin Ferrer Soto"], code="TOPUP")]
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    row = txs()[0]
    assert (row["kind"], row["account_key"], row["counterpart_key"]) == ("traspaso", "boursobank", "revolut")
    assert repo.account("boursobank")["balance_cents"] == 50000
    assert bank_sync.pending_reviews() == []


# ───────────────────────── lo que no se importa ─────────────────────────

def test_motivos_de_lo_no_importado(eb):
    from app import bank_sync
    eb.transactions[R] = [
        tx("ok", "10.00", days_ago(5), name="Panaderia Sol"),
        tx("rj", "11.00", days_ago(5), name="Rechazado", status="RJCT"),
        tx("cn", "12.00", days_ago(5), name="Cancelado", status="CNCL"),
        tx("sc", "13.00", days_ago(5), name="Programado", status="SCHD"),
        tx("ho", "14.00", days_ago(5), name="Retenido", status="HOLD"),
        tx("ot", "15.00", days_ago(5), name="Raro", status="OTHR"),
        tx("ze", "0.00", days_ago(5), name="Comprobacion de tarjeta"),
        tx("us", "16.00", days_ago(5), name="En dolares", currency="USD"),
        {"transaction_amount": {"currency": "EUR", "amount": "17.00"}, "status": "BOOK", "booking_date": days_ago(5),
         "value_date": days_ago(5), "remittance_information": []},               # sin sentido de entrada o salida
    ]
    link_rev()
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["new"] == 1
    assert report["skipped"] == {"rechazado": 2, "programado": 2, "estado": 1, "cero": 1, "invalido": 1, "moneda": 1}
    assert report["skipped_statuses"] == {"OTHR": 1}
    assert (report["skipped_other"], report["skipped_currency"]) == (7, 1)
    assert report["pages"] == 1 and report["stop"] is None and not report["incomplete"]


def test_un_asentado_valido_nunca_se_pierde():
    """BOOK (o sin estado, o «BOOKED») con fecha, sentido e importe en euros: siempre entra."""
    from app import bank_sync
    for status in ("BOOK", "book", "BOOKED", "", None):
        raw = tx("x", "3.20", days_ago(1), name="Kiosko")
        raw["status"] = status
        raw["booking_date"] = days_ago(1)
        row, why = bank_sync.parse_row(raw)
        assert row is not None and why == "" and row["pending"] is False, status
    raw = tx("x", "3.20", days_ago(1), name="Kiosko")
    raw["booking_date"] = None                        # sin fecha de asiento: vale la de valor
    assert bank_sync.parse_row(raw)[0] is not None
    assert bank_sync.parse_row(tx("x", "3.20", days_ago(1), status="PENDING"))[0]["pending"] is True
    assert bank_sync.parse_row(tx("x", "0.00", days_ago(1)))[1] == "cero"
    assert bank_sync.parse_row(tx("x", "3.20", days_ago(1), status="RJCT"))[1] == "rechazado"


def test_mas_de_sesenta_paginas_ya_no_se_cortan(eb):
    from app import bank_sync, banking
    assert banking.MAX_PAGES >= 600
    eb.transactions[R] = [tx(f"r{i}", "1.00", days_ago(3 + i % 300), name=f"Tienda {i}") for i in range(130)]
    eb.page_size = 2                                  # 65 páginas: con el tope antiguo (60) se perdían 10
    link_rev()
    full = bank_sync.sync("revolut", first=True)
    assert full["ok"] and full["new"] == 130 and full["pages"] == 65 and not full["incomplete"]


def test_tope_de_paginas_y_clave_repetida(eb, monkeypatch):
    from app import bank_sync, banking
    eb.transactions[R] = [tx(f"r{i}", "1.00", days_ago(3 + i), name=f"Tienda {i}") for i in range(12)]
    eb.page_size = 2
    link_rev()
    rows, complete = banking.get_transactions(R, date_from=days_ago(60), max_pages=3)
    assert len(rows) == 6 and not complete
    assert banking.last_fetch() == {"pages": 3, "stop": "tope", "max_pages": 3}
    rows, complete = banking.get_transactions(R, date_from=days_ago(60))
    assert len(rows) == 12 and complete and banking.last_fetch()["stop"] == "fin"
    # la importación cuenta por qué se quedó a medias
    monkeypatch.setattr(banking, "MAX_PAGES", 3)
    report = bank_sync.sync("revolut", first=True)
    if report["incomplete"]:
        assert report["stop"] == "tope" and report["pages"] == 3


def test_pantalla_del_informe_explica_lo_no_importado(eb, empty_client):
    from app import bank_sync, repo
    eb.transactions[R] = [tx("ok", "10.00", days_ago(5), name="Panaderia Sol"),
                          tx("rj", "11.00", days_ago(5), name="Rechazado", status="RJCT"),
                          tx("ze", "0.00", days_ago(5), name="Comprobacion"),
                          tx("ref", "5.00", days_ago(4), debit=False, remit=["Refund from Panaderia Sol"], code="CARD_REFUND")]
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    html = empty_client.get("/banco/informe/revolut").text
    assert "Lo que no se ha importado" in html
    assert "1 pago cancelado o rechazado" in html and "1 apunte de 0,00 €" in html
    assert "1 es un reembolso" in html
    assert "Descargar todo el historial otra vez" not in html
    # Informe antiguo (solo dos cifras juntas) y descarga a medias: se dice lo que se sabe y cómo pedir el resto.
    old = {"account_key": "revolut", "ok": True, "when": "2026-01-05T10:00:00", "new": 5, "pending": 0, "transfers": 0,
           "adopted": 0, "known": 0, "skipped_currency": 0, "skipped_other": 3, "manual_adjusted": 0, "review": 0,
           "earliest": "2025-03-01", "history_from": "2025-03-01", "incomplete": True, "accounts": [], "first": True}
    repo.set_setting(bank_sync.REPORT_KEY.format("revolut"), json.dumps(old))
    html = empty_client.get("/banco/informe/revolut").text
    assert "3 movimientos que el banco daba como cancelado" in html
    assert "La descarga se ha quedado a medias" in html and "Descargar todo el historial otra vez" in html
    assert 'name="todo" value="1"' in html


def test_boton_de_todo_el_historial(eb, empty_client):
    from app import bank_sync
    eb.transactions[R] = [tx("ok", "10.00", days_ago(5), name="Panaderia Sol")]
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    r = empty_client.post("/banco/sincronizar/revolut", data={"todo": "1"}, follow_redirects=False)
    assert r.status_code == 303
    report = bank_sync.last_report("revolut")
    assert report["ok"] and report["full"] and not report["first"] and report["known"] == 1 and report["new"] == 0
    asked = [c for c in eb.calls if "/transactions" in c["path"]][-1]
    assert "longest" in json.dumps(asked)
    r = empty_client.post("/banco/sincronizar/revolut", data={"todo": "x" * 500}, follow_redirects=False)
    assert r.status_code == 303 and not bank_sync.last_report("revolut")["full"]


# ───────────────────────── reclasificar lo ya importado ─────────────────────────

def legacy_import(eb, rows):
    """Deja la base como la dejaba la versión anterior: todo gasto o ingreso, con el nombre de
    la otra parte (o la primera línea del texto) como descripción, sin bank_party ni bank_auto."""
    from app import bank_sync, db, repo
    eb.transactions[R] = rows
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    with db.connect() as con:
        for t in con.execute("SELECT id, bank_party, raw_description, amount_cents, kind, account_id,"
                             " counterpart_account_id FROM transactions").fetchall():
            first_line = (t["raw_description"] or "").split(" | ")[0]
            credit = t["kind"] in ("ingreso", "reembolso") or (t["kind"] == "traspaso" and (
                t["amount_cents"] > 0 or t["counterpart_account_id"] is not None))
            con.execute(
                "UPDATE transactions SET kind = ?, amount_cents = ?, description = ?, counterpart_account_id = NULL,"
                " account_id = (SELECT id FROM accounts WHERE key = 'revolut'), category_id = NULL,"
                " category_source = NULL, balance_applied = 0, bank_party = NULL, bank_auto = NULL WHERE id = ?",
                ("ingreso" if credit else "gasto", abs(t["amount_cents"]) * (1 if credit else -1),
                 (t["bank_party"] or first_line or "Movimiento del banco")[:30].strip(), t["id"]))
    repo.set_setting(bank_sync.RULES_KEY, 0)


def test_reclasificar_lo_antiguo(eb):
    from app import bank_sync, repo
    legacy_import(eb, revolut_rows())
    assert {t["kind"] for t in txs()} == {"gasto", "ingreso"}
    assert [t for t in txs() if bank_sync.is_self(t["description"], H)]          # el reembolso llevaba mi nombre
    balances = {a["key"]: a["balance_cents"] for a in repo.accounts()}
    n = len(txs())

    dry = bank_sync.reclassify(dry_run=True)
    assert dry["changed"] > 0 and {t["kind"] for t in txs()} == {"gasto", "ingreso"}   # el ensayo no deja nada

    stats = bank_sync.reclassify_if_needed()
    assert stats["rows"] == 10 and stats["kept"] == 0 and stats["changed"] == dry["changed"]
    assert stats["before"] == {"gasto": 6, "ingreso": 4}
    assert stats["after"] == {"gasto": 4, "ingreso": 1, "reembolso": 2, "traspaso": 3}
    rows = by_desc()
    assert one("reembolso", "Bershka")["amount_cents"] == 7527
    assert one("reembolso", "Bershka")["category_key"] == one("gasto", "Bershka")["category_key"]
    assert (rows[TOPUP]["amount_cents"], rows[TOPUP]["counterpart_key"]) == (5000, None)
    assert rows[POCKET]["amount_cents"] == -3000
    assert rows[ATM]["category_key"] == "otros"
    assert rows["Spliiit"]["category_key"] == "suscripciones"
    assert not [t for t in txs() if bank_sync.is_self(t["description"], H)]
    assert len(txs()) == n and {a["key"]: a["balance_cents"] for a in repo.accounts()} == balances
    # una sola vez por versión; repetirla a mano tampoco cambia nada
    assert repo.get_int(bank_sync.RULES_KEY, 0) == bank_sync.RULES_VERSION
    before = snapshot()
    assert bank_sync.reclassify_if_needed() is None
    assert bank_sync.reclassify()["changed"] == 0 and snapshot() == before
    assert bank_sync.last_reclass()["changed"] == stats["changed"]
    # y la siguiente sincronización no duplica nada
    assert bank_sync.sync("revolut")["new"] == 0 and len(txs()) == n


def test_reclasificar_respeta_lo_que_toco_el_dueno(eb):
    from app import bank_sync, categorizer, repo
    legacy_import(eb, revolut_rows())
    rows = {t["raw_description"]: t for t in txs()}
    fee = rows["Premium plan fee"]                    # 1) categoría puesta a mano
    repo.update_transaction(fee["id"], category="ocio")
    categorizer.mark_manual(fee["id"])
    atm = rows["Cash at Banco Uno"]                   # 2) nombre cambiado
    repo.update_transaction(atm["id"], description="Efectivo para la fiesta")
    ines = rows["From Ines Vidal"]                    # 3) tipo cambiado
    repo.update_transaction(ines["id"], kind="reembolso")
    top = rows["Apple Pay Top-Up by *1234"]           # 4) recarga con categoría a mano: se queda como ingreso
    categorizer.mark_manual(top["id"])
    stats = bank_sync.reclassify()
    assert stats["kept"] == 4
    after = {t["id"]: t for t in txs()}
    assert (after[fee["id"]]["category_key"], after[fee["id"]]["description"]) == ("ocio", "Premium plan fee")
    assert after[atm["id"]]["description"] == "Efectivo para la fiesta" and after[atm["id"]]["kind"] == "gasto"
    assert (after[ines["id"]]["kind"], after[ines["id"]]["description"]) == ("reembolso", ines["description"])
    assert after[top["id"]]["kind"] == "ingreso"
    # lo demás sí se ha corregido, y una segunda pasada no toca nada
    assert one("reembolso", "Bershka") and by_desc()[POCKET]["kind"] == "traspaso"
    before = snapshot()
    assert bank_sync.reclassify()["changed"] == 0 and snapshot() == before


def test_reclasificar_respeta_ediciones_posteriores(eb):
    """Filas importadas ya con las reglas nuevas (con bank_auto): si el dueño cambia tipo o
    descripción, una pasada posterior no lo deshace."""
    from app import bank_sync, repo
    eb.transactions[R] = revolut_rows()
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    rows = by_desc()
    repo.update_transaction(rows[TOPUP]["id"], kind="ingreso", description="Regalo de la abuela")
    repo.update_transaction(rows[POCKET]["id"], description="Hucha del viaje")
    before = snapshot()
    stats = bank_sync.reclassify()
    assert stats["changed"] == 0 and stats["kept"] == 2 and snapshot() == before
    moved = next(t for t in txs() if t["id"] == rows[POCKET]["id"])
    assert (moved["kind"], moved["amount_cents"], moved["description"]) == ("traspaso", -3000, "Hucha del viaje")


def test_editar_un_traspaso_que_entra_no_le_cambia_el_sentido(eb, empty_client):
    from app import bank_sync, repo
    eb.transactions[R] = revolut_rows()
    eb.set_balance(R, "321.00")
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    top = by_desc()[TOPUP]
    repo.update_transaction(top["id"], description="Recarga del lunes")
    again = next(t for t in txs() if t["id"] == top["id"])
    assert (again["kind"], again["amount_cents"], again["counterpart_key"]) == ("traspaso", 5000, None)
    # desde la pantalla: la otra punta sigue siendo «fuera» y no se mueve ningún saldo
    page = empty_client.get(f"/movimientos/{top['id']}")
    assert page.status_code == 200 and "Otra cuenta o bolsillo tuyo que Hucha no lleva" in page.text
    balances = {a["key"]: a["balance_cents"] for a in repo.accounts()}
    r = empty_client.post(f"/movimientos/{top['id']}", data={
        "tipo": "traspaso", "amount": "50,00", "description": "Recarga del martes", "account": "revolut",
        "destino": "boursobank", "date": top["date"]}, follow_redirects=False)
    assert r.status_code == 303
    again = next(t for t in txs() if t["id"] == top["id"])
    assert (again["kind"], again["amount_cents"], again["counterpart_key"], again["description"]) == \
        ("traspaso", 5000, None, "Recarga del martes")
    assert {a["key"]: a["balance_cents"] for a in repo.accounts()} == balances
    # y el dueño sí puede decir que en realidad era un ingreso
    r = empty_client.post(f"/movimientos/{top['id']}", data={
        "tipo": "ingreso", "amount": "50,00", "description": "Regalo", "account": "revolut", "date": top["date"]},
        follow_redirects=False)
    assert r.status_code == 303
    again = next(t for t in txs() if t["id"] == top["id"])
    assert (again["kind"], again["amount_cents"]) == ("ingreso", 5000)
    assert {a["key"]: a["balance_cents"] for a in repo.accounts()} == balances


def test_reclasificar_hacia_cuenta_a_mano_no_toca_su_saldo(eb):
    """Recargas antiguas desde Boursobank (llevado a mano): pasan a traspaso Boursobank → Revolut
    sin mover el saldo; las del día en que se conectó el banco (o después) quedan por revisar."""
    from app import bank_sync, repo
    text = ["Virement depuis BoursoBank", "Payment from Lucas Martin Ferrer Soto"]
    legacy_import(eb, [tx("old", "100.00", days_ago(40), debit=False, name=DUENO, remit=text, code="TOPUP"),
                       tx("new", "60.00", days_ago(0), debit=False, name=DUENO, remit=text, code="TOPUP")])
    backdate("revolut", f"{days_ago(0)} 00:00:00")
    repo.set_balance("boursobank", 90000)
    backdate("revolut", f"{days_ago(0)} 00:00:00")
    stats = bank_sync.reclassify()
    assert stats["changed"] == 2 and stats["review"] == 1
    rows = {t["amount_cents"]: t for t in txs()}
    assert all((t["kind"], t["account_key"], t["counterpart_key"]) == ("traspaso", "boursobank", "revolut")
               for t in rows.values())
    assert repo.account("boursobank")["balance_cents"] == 90000
    reviews = bank_sync.pending_reviews()
    assert len(reviews) == 1 and reviews[0]["id"] == rows[-6000]["id"]
    assert bank_sync.reclassify()["changed"] == 0
    # el dueño decide: ahora sí se mueve, una sola vez
    assert bank_sync.resolve_review(rows[-6000]["id"], apply=True)
    assert repo.account("boursobank")["balance_cents"] == 90000 - 6000


def test_reclasificacion_automatica_en_la_siguiente_sincronizacion(eb):
    from app import bank_sync, repo
    legacy_import(eb, revolut_rows())
    report = bank_sync.sync("revolut")
    assert report["ok"] and report["new"] == 0 and report["reclass"]["changed"] > 0
    assert repo.get_int(bank_sync.RULES_KEY, 0) == bank_sync.RULES_VERSION
    assert one("reembolso", "Bershka")
    assert bank_sync.sync("revolut")["reclass"] is None


def test_reclasificacion_automatica_al_arrancar(eb):
    from app import bank_sync, repo
    legacy_import(eb, revolut_rows())
    bank_sync.start_scheduler()                       # en tests no arranca ningún hilo, pero sí repasa
    bank_sync.stop_scheduler()
    assert repo.get_int(bank_sync.RULES_KEY, 0) == bank_sync.RULES_VERSION
    assert one("reembolso", "Bershka")


def test_reclasificar_no_corre_con_datos_de_ejemplo(demo_db):
    from app import bank_sync, repo
    before = snapshot()
    assert bank_sync.reclassify_if_needed() is None and snapshot() == before
    assert repo.get_int(bank_sync.RULES_KEY, 0) == 0


# ───────────────────────── totales con reembolsos ─────────────────────────

def month(offset=0):
    from app import repo
    return repo.month_range(repo.add_months(date.today().replace(day=1), offset))


def test_el_reembolso_resta_del_gasto_en_todas_partes(empty_db):
    from app import repo
    start, end = month()
    repo.add_transaction("revolut", 10000, "Zapatos", start, "gasto", category="ocio")
    repo.add_transaction("revolut", 4000, "Cena", start, "gasto", category="comida")
    repo.add_transaction("swile", 1500, "Menu", start, "gasto", category="comida")
    repo.add_transaction("revolut", 7527, "Zapatos", start, "reembolso", category="ocio")
    assert repo.spend_breakdown(start, end) == {"gross_cents": 15500, "refunds_cents": 7527, "spent_cents": 7973}
    assert repo.spend_total(start, end) == 7973
    assert repo.spend_total(start, end, account="revolut") == 6473
    assert repo.spend_total(start, end, account="swile") == 1500
    assert repo.spend_total(start, end, category="ocio") == 2473
    by_account = repo.spend_by_account(start, end)
    assert (by_account["revolut"], by_account["swile"]) == (6473, 1500)
    cats = {c["key"]: c for c in repo.spend_by_category(start, end)}
    assert (cats["ocio"]["spent_cents"], cats["ocio"]["gross_cents"], cats["ocio"]["refunds_cents"]) == (2473, 10000, 7527)
    assert cats["comida"]["spent_cents"] == 5500 and sum(c["spent_cents"] for c in cats.values()) == 7973
    assert cats["ocio"]["share_pct"] + cats["comida"]["share_pct"] == 100
    summary = repo.month_summary(start.year, start.month)
    assert (summary["spent_cents"], summary["gross_cents"], summary["refunds_cents"]) == (7973, 15500, 7527)
    days = {d["day"]: d for d in repo.daily_spend(start, end)}
    assert (days[start]["spent_cents"], days[start]["gross_cents"], days[start]["refunds_cents"]) == (7973, 15500, 7527)
    months = repo.monthly_spend(1)
    assert (months[-1]["spent_cents"], months[-1]["refunds_cents"]) == (7973, 7527)


def test_limite_de_categoria_cuenta_el_neto(empty_db):
    from app import repo
    start, end = month()
    repo.set_category_limit("ocio", 5000)
    repo.add_transaction("revolut", 9000, "Abrigo", start, "gasto", category="ocio")
    assert next(c for c in repo.spend_by_category(start, end) if c["key"] == "ocio")["over"] is True
    repo.add_transaction("revolut", 6000, "Abrigo", start, "reembolso", category="ocio")
    c = next(c for c in repo.spend_by_category(start, end) if c["key"] == "ocio")
    assert (c["spent_cents"], c["over"], c["remaining_cents"], c["limit_pct"]) == (3000, False, 2000, 60)


def test_reembolso_en_un_mes_posterior_a_la_compra(empty_db):
    from app import repo
    prev_start, prev_end = month(-1)
    start, end = month()
    repo.add_transaction("revolut", 8000, "Chaqueta", prev_end, "gasto", category="ocio")
    repo.add_transaction("revolut", 3000, "Libros", start, "gasto", category="hogar")
    repo.add_transaction("revolut", 2000, "Chaqueta", start, "reembolso", category="ocio")
    assert repo.spend_total(prev_start, prev_end) == 8000         # el mes de la compra no se reescribe
    assert repo.spend_total(start, end) == 1000                   # el reembolso resta donde llega
    cats = {c["key"]: c for c in repo.spend_by_category(start, end)}
    assert (cats["ocio"]["spent_cents"], cats["ocio"]["refunds_cents"], cats["hogar"]["spent_cents"]) == (0, 2000, 3000)
    months = repo.monthly_spend(2)
    assert [m["spent_cents"] for m in months] == [8000, 1000]


def test_reembolso_mayor_que_el_gasto_del_periodo_no_baja_de_cero(empty_db):
    from app import repo
    start, end = month()
    repo.add_transaction("revolut", 1000, "Cafe", start, "gasto", category="comida")
    repo.add_transaction("revolut", 9000, "Vuelo anulado", start, "reembolso", category="ocio")
    assert repo.spend_breakdown(start, end) == {"gross_cents": 1000, "refunds_cents": 9000, "spent_cents": 0}
    assert repo.spend_total(start, end) == 0 and repo.spend_total(start, end, account="revolut") == 0
    assert repo.spend_by_account(start, end)["revolut"] == 0
    cats = {c["key"]: c for c in repo.spend_by_category(start, end)}
    assert cats["ocio"]["spent_cents"] == 0 and cats["comida"]["spent_cents"] == 1000
    assert all(d["spent_cents"] >= 0 for d in repo.daily_spend(start, end))
    assert repo.month_summary(start.year, start.month)["spent_cents"] == 0


def test_pendientes_y_traspasos_no_entran_en_el_neto(empty_db):
    from app import db, repo
    start, end = month()
    repo.add_transaction("revolut", 5000, "Compra", start, "gasto")
    refund = repo.add_transaction("revolut", 2000, "Devolucion", start, "reembolso")
    repo.add_transaction("boursobank", 30000, "Envio", start, "traspaso", counterpart="revolut")
    with db.connect() as con:
        con.execute("UPDATE transactions SET pending = 1 WHERE id = ?", (refund,))
    assert repo.spend_total(start, end) == 5000
    with db.connect() as con:
        con.execute("UPDATE transactions SET pending = 0 WHERE id = ?", (refund,))
    assert repo.spend_total(start, end) == 3000
    # sin categoría: el reembolso resta de «Sin categoría» y del total
    none = next(c for c in repo.spend_by_category(start, end) if c["key"] == repo.NO_CATEGORY)
    assert (none["spent_cents"], none["refunds_cents"]) == (3000, 2000)
    assert repo.spend_total(start, end, category=repo.NO_CATEGORY) == 3000


def test_pantallas_dicen_que_incluyen_reembolsos(empty_client):
    from app import repo
    today = date.today()
    repo.add_transaction("revolut", 10000, "Zapatos", today, "gasto", category="ocio")
    repo.add_transaction("revolut", 7527, "Bershka", today, "reembolso", category="ocio")
    lista = empty_client.get("/movimientos").text
    assert "Incluye −75,27 € de reembolsos" in lista and "24,73 €" in lista
    assert "Reembolso" in lista and "+75,27 €" in lista
    solo = empty_client.get("/movimientos?tipo=reembolso").text
    assert "Bershka" in solo and "Zapatos" not in solo
    assert "Incluye −75,27 € de reembolsos" in empty_client.get("/movimientos?cuenta=revolut").text
    assert "Incluye −75,27 € de reembolsos" in empty_client.get("/resumen").text
    cats = empty_client.get("/categorias").text
    assert "Incluye −75,27 € de reembolsos" in cats and "24,73 €" in cats
    assert "Incluye −75,27 € de reembolsos" in empty_client.get("/categorias/ocio").text
    assert "24,73 €" in empty_client.get("/").text


def test_traspaso_que_entra_de_fuera_en_la_lista(eb, empty_client):
    from app import bank_sync
    eb.transactions[R] = revolut_rows()
    link_rev()
    assert bank_sync.sync("revolut", first=True)["ok"]
    html = empty_client.get("/movimientos?tipo=traspaso").text
    assert TOPUP in html and "+50,00 €" in html
    assert "-30,00 €" in html and "No cuenta como gasto" in html
