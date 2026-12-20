"""Importación de movimientos del banco: idempotencia, pendientes, traspasos, saldos, caducidad y límites."""
from datetime import date, datetime, timedelta, timezone

import pytest

from tests.test_banco_fake import (BOURSO, LEP, LIVRET, REVOLUT, balance, days_ago, eb, session_response,  # noqa: F401
                                   tx)

B, R, L = "uid-bourso-1", "uid-revolut-1", "uid-lep-1"


def link(key="boursobank", accounts=None, mapping=None, days=180):
    """Deja un banco conectado y con las cuentas repartidas, sin pasar por las pantallas."""
    from app import bank_sync
    accounts = accounts if accounts is not None else ([BOURSO] if key == "boursobank" else [REVOLUT])
    bank_sync.store_session(key, "Banco", "FR", session_response(f"sesion-{key}", accounts, days), [])
    rows = bank_sync.bank_accounts(key)
    mapping = mapping or bank_sync.suggest_mapping(key, rows)
    bank_sync.save_mapping(key, {a["id"]: mapping.get(a["uid"], mapping.get(a["id"])) for a in rows})


def backdate(key="boursobank", when="2020-01-01 00:00:00"):
    """Como si el banco llevara conectado desde hace años (para que los traspasos muevan saldos a mano)."""
    from app import db
    with db.connect() as con:
        con.execute("UPDATE bank_connections SET created_at = ? WHERE account_key = ?", (when, key))


def txs(key=None):
    from app import repo
    return sorted(repo.transactions(account=key), key=lambda t: (t["date"], t["id"]))


def table(name):
    from app import db
    with db.connect() as con:
        return [dict(r) for r in con.execute(f"SELECT * FROM {name}")]


def snapshot():
    from app import repo
    return ([{k: v for k, v in t.items() if k not in ("created_at",)} for t in table("transactions")],
            {a["key"]: a["balance_cents"] for a in repo.accounts()}, table("bank_ignored"))


# ───────────────────────── parámetros de la consulta ─────────────────────────

def test_primera_descarga_y_siguientes(eb):
    from app import bank_sync
    eb.transactions[B] = [tx("a", "10.00", days_ago(40), name="A"), tx("b", "5.00", days_ago(12), name="B")]
    eb.set_balance(B, "100.00")
    link()
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["new"] == 2 and report["first"]
    assert eb.of("transactions")[-1]["params"] == {
        "date_from": (date.today() - timedelta(days=730)).isoformat(), "strategy": "longest"}
    assert report["earliest"] == days_ago(40) and report["history_from"] == days_ago(40)
    assert bank_sync.connection("boursobank")["history_from"] == days_ago(40)

    report = bank_sync.sync("boursobank")
    assert report["ok"] and report["new"] == 0 and report["known"] == 1          # solo vuelve a ver los últimos días
    assert eb.of("transactions")[-1]["params"] == {
        "date_from": days_ago(22), "date_to": days_ago(0), "strategy": "default"}  # último asentado - 10 días
    assert bank_sync.connection("boursobank")["history_from"] == days_ago(40)      # no se pierde lo más antiguo

    eb.fail["transactions"] = [(422, "WRONG_TRANSACTIONS_PERIOD")]
    report = bank_sync.sync("boursobank")
    assert report["ok"]
    last = eb.of("transactions")[-2:]
    assert last[0]["params"]["date_from"] == days_ago(22)
    assert last[1]["params"] == {"date_from": days_ago(89), "date_to": days_ago(0), "strategy": "default"}


def test_sin_cabeceras_psu_si_no_hay_nadie_delante(eb):
    from app import bank_sync
    link()
    bank_sync.sync("boursobank")
    assert not any(k.startswith("psu-") for c in eb.calls for k in c["headers"])
    bank_sync.sync("boursobank", psu_headers={"Psu-Ip-Address": "203.0.113.7"})
    assert eb.of("transactions")[-1]["headers"]["psu-ip-address"] == "203.0.113.7"


# ───────────────────────── lectura de cada movimiento ─────────────────────────

def test_campos_de_cada_movimiento(eb):
    from app import bank_sync
    eb.transactions[B] = [
        tx("g1", "23.40", days_ago(3), name="CARREFOUR CITY", remit=["CARTE 12/12", "PARIS 11"]),
        tx("i1", "1800.00", days_ago(4), debit=False, name="ACME SARL", remit=["SALAIRE DECEMBRE"]),
        tx("g2", "0.10", days_ago(5), remit=["  PRLV   SEPA   NAVIGO  "]),
        tx("g3", "12.345", days_ago(5), name="Redondeo"),
        tx("usd", "9.99", days_ago(2), name="Tienda en dólares", currency="USD"),
        tx("c1", "5.00", days_ago(2), name="Cancelado", status="CNCL"),
        tx("c2", "5.00", days_ago(2), name="Rechazado", status="RJCT"),
        tx("c3", "5.00", days_ago(2), name="Programado", status="SCHD"),
        tx("c4", "5.00", days_ago(2), name="Retenido", status="HOLD"),
        tx("malo", "no-es-un-numero", days_ago(2), name="Roto"),
        tx("cero", "0.00", days_ago(2), name="Cero"),
    ]
    sin_fecha = tx("sf", "1.00", days_ago(1), name="Sin asiento")
    sin_fecha["booking_date"] = None                       # vale value_date
    eb.transactions[B].append(sin_fecha)
    eb.set_balance(B, "0.00")
    link()
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["new"] == 5 and report["skipped_currency"] == 1 and report["skipped_other"] == 6
    by = {t["external_id"].split(":")[-1]: t for t in txs()}
    assert set(by) == {"g1", "i1", "g2", "g3", "sf"}
    g1 = by["g1"]
    assert (g1["kind"], g1["amount_cents"], g1["description"], g1["date"]) == ("gasto", -2340, "CARREFOUR CITY", days_ago(3))
    assert g1["raw_description"] == "CARTE 12/12 | PARIS 11" and g1["pending"] is False and g1["account_key"] == "boursobank"
    assert g1["external_id"] == "eb:hashbourso000000:g1"
    assert (by["i1"]["kind"], by["i1"]["amount_cents"], by["i1"]["description"]) == ("ingreso", 180000, "ACME SARL")
    assert (by["g2"]["amount_cents"], by["g2"]["description"]) == (-10, "PRLV SEPA NAVIGO")
    assert by["g3"]["amount_cents"] == -1235                # Decimal, redondeo al céntimo
    assert by["sf"]["date"] == days_ago(1)


def test_importes_con_decimal_no_con_float():
    from app import bank_sync
    assert bank_sync.to_cents("0.29") == 29 and bank_sync.to_cents("1.15") == 115 and bank_sync.to_cents("4.35") == 435
    assert bank_sync.to_cents("-12.30") == -1230 and bank_sync.to_cents("1234567.89") == 123456789
    for bad in ("", None, "abc", "NaN", "Infinity", "1e400"):
        assert bank_sync.to_cents(bad) is None


def test_sin_referencia_id_estable_con_contador(eb):
    from app import bank_sync
    cafe = lambda: tx(None, "2.50", days_ago(2), name="Café Bar")       # noqa: E731
    eb.transactions[B] = [cafe(), cafe(), tx(None, "2.50", days_ago(3), name="Café Bar"),
                          tx("", "7.00", days_ago(2), name="Otro")]
    link()
    assert bank_sync.sync("boursobank", first=True)["new"] == 4
    ids = sorted(t["external_id"] for t in txs())
    assert len(set(ids)) == 4 and sum(1 for i in ids if i.endswith("#2")) == 1
    assert all(i.startswith("eb:hashbourso000000:h:") for i in ids)
    eb.transactions[B].reverse()                                          # el orden en que conteste el banco da igual
    report = bank_sync.sync("boursobank", first=True)
    assert report["new"] == 0 and report["known"] == 4 and len(txs()) == 4
    eb.transactions[B].append(cafe())                                     # un tercer café idéntico ese día sí es nuevo
    assert bank_sync.sync("boursobank", first=True)["new"] == 1


def test_referencia_repetida_no_se_pierde(eb):
    from app import bank_sync
    eb.transactions[B] = [tx("dup", "3.00", days_ago(2), name="Uno"), tx("dup", "4.00", days_ago(2), name="Dos")]
    link()
    assert bank_sync.sync("boursobank", first=True)["new"] == 2
    assert bank_sync.sync("boursobank", first=True)["new"] == 0


def test_saldo_del_banco_por_preferencia(eb):
    from app import bank_sync

    def saldo(kind, amount, currency="EUR"):
        return {"balance_type": kind, "balance_amount": {"currency": currency, "amount": amount}}

    assert bank_sync.pick_balance([saldo("CLBD", "1.00"), saldo("XPCD", "2.00"), saldo("ITAV", "3.00")]) == (300, "ITAV")
    assert bank_sync.pick_balance([saldo("CLBD", "1.00"), saldo("ITBD", "4.00"), saldo("CLAV", "5.00")]) == (500, "CLAV")
    assert bank_sync.pick_balance([saldo("OTHR", "-7.50"), saldo("VALU", "9.00")]) == (-750, "OTHR")
    assert bank_sync.pick_balance([saldo("ITAV", "3.00", "USD")]) == (None, "")
    assert bank_sync.pick_balance([]) == (None, "")
    link()
    from app import repo
    repo.set_balance("boursobank", 4242)
    eb.balances[B] = [saldo("ITAV", "3.00", "USD")]
    report = bank_sync.sync("boursobank")
    assert report["ok"] and balance("boursobank") == 4242 and report["accounts"][0]["balance_cents"] is None
    eb.balances[B] = [saldo("CLBD", "10.00"), saldo("XPCD", "-12.34")]
    bank_sync.sync("boursobank")
    assert balance("boursobank") == -1234


# ───────────────────────── idempotencia ─────────────────────────

def test_repetir_no_duplica_ni_pisa_lo_del_dueno(eb):
    from app import bank_sync, db, repo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super"), tx("b", "20.00", days_ago(5), name="Bar"),
                          tx("c", "30.00", days_ago(4), debit=False, name="Bizum Ana")]
    eb.set_balance(B, "250.00")
    link()
    bank_sync.sync("boursobank", first=True)
    a, b, c = txs()
    repo.update_transaction(a["id"], category="comida", description="Compra semanal")
    repo.update_transaction(c["id"], kind="reembolso")
    with db.connect() as con:
        con.execute("UPDATE transactions SET category_source = 'manual' WHERE id = ?", (a["id"],))
    eb.set_balance(B, "250.00")
    before = None
    for first in (False, True, False):
        report = bank_sync.sync("boursobank", first=first)
        assert report["ok"] and report["new"] == 0 and report["transfers"] == 0
        now = snapshot()
        assert before is None or now == before
        before = now
    a2, b2, c2 = txs()
    assert (a2["description"], a2["category_key"], a2["category_source"]) == ("Compra semanal", "comida", "manual")
    assert c2["kind"] == "reembolso" and balance("boursobank") == 25000 and len(txs()) == 3


def test_una_sola_importacion_a_la_vez(eb):
    from app import bank_sync
    link()
    assert bank_sync._lock.acquire(blocking=False)
    try:
        report = bank_sync.sync("boursobank", blocking=False)
        assert not report["ok"] and report["error_code"] == "OCUPADO" and eb.of("transactions") == []
    finally:
        bank_sync._lock.release()
    assert bank_sync.sync("boursobank", blocking=False)["ok"]


def test_fallo_a_medias_no_deja_nada(eb, monkeypatch):
    from app import bank_sync
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    eb.set_balance(B, "99.00")
    link()

    def boom(*args, **kwargs):
        raise RuntimeError("fallo provocado")

    real = bank_sync._pair_transfers
    monkeypatch.setattr(bank_sync, "_pair_transfers", boom)
    report = bank_sync.sync("boursobank", first=True)
    assert not report["ok"] and report["error_code"] == "INTERNO"
    assert txs() == [] and balance("boursobank") == 0                    # la transacción se deshizo entera
    monkeypatch.setattr(bank_sync, "_pair_transfers", real)
    assert bank_sync.sync("boursobank", first=True)["new"] == 1 and balance("boursobank") == 9900


# ───────────────────────── pendientes ─────────────────────────

def test_los_pendientes_se_sustituyen(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super"),
                          tx(None, "4.20", days_ago(0), name="Bar", status="PDNG"),
                          tx(None, "9.00", days_ago(0), name="Taxi", status="PDNG")]
    link()
    report = bank_sync.sync("boursobank", first=True)
    assert (report["new"], report["pending"]) == (1, 2)
    pend = [t for t in txs() if t["pending"]]
    assert sorted(t["description"] for t in pend) == ["Bar", "Taxi"] and all(t["kind"] == "gasto" for t in pend)
    assert all(t["external_id"].startswith("ebp:") for t in pend)
    with pytest.raises(ValueError, match="pendiente"):
        repo.update_transaction(pend[0]["id"], description="Editado por el dueño")   # el banco lo va a sustituir
    bank_sync.sync("boursobank")
    assert sorted(t["description"] for t in txs() if t["pending"]) == ["Bar", "Taxi"]     # se vuelven a poner
    # el bar se asienta (con otra fecha e importe final), el taxi desaparece, llega uno nuevo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super"), tx("bar", "4.50", days_ago(0), name="Bar"),
                          tx(None, "1.00", days_ago(0), name="Parking", status="PDNG")]
    report = bank_sync.sync("boursobank")
    assert (report["new"], report["pending"]) == (1, 1)
    assert [(t["description"], t["pending"], t["amount_cents"]) for t in txs()] == [
        ("Super", False, -1000), ("Bar", False, -450), ("Parking", True, -100)]
    eb.transactions[B] = eb.transactions[B][:2]
    bank_sync.sync("boursobank")
    assert not any(t["pending"] for t in txs()) and len(txs()) == 2


# ───────────────────────── traspasos ─────────────────────────

def test_traspaso_entre_dos_cuentas_del_banco(eb):
    """Boursobank y Revolut conectados: 45 € de una a otra = UNA fila de traspaso, nunca gasto + ingreso."""
    from app import bank_sync, repo
    eb.transactions[B] = [tx("b-out", "45.00", days_ago(4), name="M DUPONT", remit=["VIR INST"]),
                          tx("b-super", "45.00", days_ago(9), name="Supermarché")]
    eb.transactions[R] = [tx("r-in", "45.00", days_ago(3), debit=False, name="M DUPONT"),
                          tx("r-cafe", "3.00", days_ago(2), name="Café")]
    eb.set_balance(B, "965.00")
    eb.set_balance(R, "32.00")
    link("boursobank")
    link("revolut")
    assert bank_sync.sync("boursobank", first=True)["transfers"] == 0      # aún no ha llegado la otra mitad
    assert [t["kind"] for t in txs("boursobank")] == ["gasto", "gasto"]
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["transfers"] == 1
    moves = txs()
    assert len(moves) == 3
    transfer = next(t for t in moves if t["kind"] == "traspaso")
    assert (transfer["account_key"], transfer["counterpart_key"], transfer["amount_cents"]) == ("boursobank", "revolut", -4500)
    assert transfer["external_id"] == "eb:hashbourso000000:b-out" and transfer["date"] == days_ago(4)
    assert sorted(t["description"] for t in moves if t["kind"] == "gasto") == ["Café", "Supermarché"]
    assert not any(t["kind"] == "ingreso" for t in moves)
    assert {i["external_id"] for i in table("bank_ignored")} == {"eb:hashrevolut00000:r-in"}
    assert (balance("boursobank"), balance("revolut")) == (96500, 3200)     # los saldos son los del banco, exactos
    assert repo.spend_total(start=days_ago(30), end=days_ago(0)) == 4800    # el traspaso no cuenta como gasto

    before = snapshot()
    for key in ("boursobank", "revolut", "revolut", "boursobank"):
        report = bank_sync.sync(key, first=True)
        assert report["ok"] and report["new"] == 0 and report["transfers"] == 0
    assert snapshot() == before


def test_traspasos_iguales_cada_semana_se_casan_por_cercania(eb):
    from app import bank_sync
    eb.transactions[B] = [tx(f"out{i}", "45.00", days_ago(7 * i + 2), name="M DUPONT") for i in range(4)]
    eb.transactions[R] = [tx(f"in{i}", "45.00", days_ago(7 * i + 1), debit=False, name="M DUPONT") for i in range(4)]
    eb.transactions[R].append(tx("in-suelto", "45.00", days_ago(40), debit=False, name="Reembolso de Ana"))
    link("boursobank")
    link("revolut")
    bank_sync.sync("boursobank", first=True)
    report = bank_sync.sync("revolut", first=True)
    assert report["transfers"] == 4
    moves = txs()
    assert sorted(t["date"] for t in moves if t["kind"] == "traspaso") == sorted(days_ago(7 * i + 2) for i in range(4))
    assert [(t["kind"], t["description"]) for t in moves if t["kind"] != "traspaso"] == [("ingreso", "Reembolso de Ana")]


def test_mismo_importe_lejos_en_el_tiempo_no_es_traspaso(eb):
    from app import bank_sync
    eb.transactions[B] = [tx("out", "50.00", days_ago(10), name="Tienda")]
    eb.transactions[R] = [tx("in", "50.00", days_ago(6), debit=False, name="Ana")]
    link("boursobank")
    link("revolut")
    bank_sync.sync("boursobank", first=True)
    assert bank_sync.sync("revolut", first=True)["transfers"] == 0
    assert sorted(t["kind"] for t in txs()) == ["gasto", "ingreso"] and table("bank_ignored") == []


def test_traspaso_a_una_cuenta_que_se_lleva_a_mano(eb):
    """Solo Boursobank conectado. Un envío que nombra a Revolut es un traspaso y mueve SOLO el saldo de Revolut."""
    from app import bank_sync, repo
    repo.set_balance("revolut", 2000)
    repo.set_balance("lep", 500000)
    eb.transactions[B] = [tx("viejo", "45.00", days_ago(400), name="Revolut**1234*")]
    eb.set_balance(B, "800.00")
    link()
    report = bank_sync.sync("boursobank", first=True)
    assert report["transfers"] == 1 and report["manual_adjusted"] == 0
    backdate()                                   # a partir de aquí, como si llevara tiempo conectado
    assert (balance("boursobank"), balance("revolut"), balance("lep")) == (80000, 2000, 500000)   # histórico: ya estaba en el saldo

    eb.transactions[B] += [
        tx("rev", "45.00", days_ago(3), name="Revolut**1234*", remit=["CARTE 15/12"]),
        tx("lep", "200.00", days_ago(2), name="", remit=["VIR Livret d'Épargne Populaire"]),
        tx("ret", "120.00", days_ago(1), debit=False, remit=["VIREMENT DEPUIS LEP"]),
        tx("amb", "10.00", days_ago(1), remit=["VIR LEP ET LIVRET A"]),
        tx("gas", "8.00", days_ago(1), name="Boulangerie"),
        tx("ing", "15.00", days_ago(1), debit=False, name="Revolut Bank UAB", remit=["De Ana"]),
    ]
    eb.set_balance(B, "692.00")
    report = bank_sync.sync("boursobank")
    assert report["ok"] and report["new"] == 6 and report["transfers"] == 3 and report["manual_adjusted"] == 3
    by = {t["external_id"].split(":")[-1]: t for t in txs()}
    assert (by["rev"]["kind"], by["rev"]["account_key"], by["rev"]["counterpart_key"], by["rev"]["amount_cents"]) == (
        "traspaso", "boursobank", "revolut", -4500)
    assert (by["lep"]["kind"], by["lep"]["account_key"], by["lep"]["counterpart_key"]) == ("traspaso", "boursobank", "lep")
    assert (by["ret"]["kind"], by["ret"]["account_key"], by["ret"]["counterpart_key"], by["ret"]["amount_cents"]) == (
        "traspaso", "lep", "boursobank", -12000)                           # retirada del ahorro: sale del LEP
    assert by["amb"]["kind"] == "gasto"                                    # nombra dos cuentas: no se adivina
    assert by["gas"]["kind"] == "gasto" and by["ing"]["kind"] == "ingreso"  # «de Revolut» puede ser cualquiera
    # Boursobank: el del banco. Revolut: 20 + 45. LEP: 5000 + 200 - 120. Nada más se mueve.
    assert (balance("boursobank"), balance("revolut"), balance("lep"), balance("livret_a")) == (69200, 6500, 508000, 0)
    assert table("savings_withdrawals") == []                              # no se inventan retiradas

    before = snapshot()
    for first in (False, True, False):
        report = bank_sync.sync("boursobank", first=first)
        assert report["ok"] and report["new"] == 0 and report["transfers"] == 0 and report["manual_adjusted"] == 0
    assert snapshot() == before                                            # ni un céntimo de más al repetir


def test_traspaso_a_mano_no_mueve_saldo_anterior_a_ponerlo(eb):
    """Lo anterior al día en que el dueño puso el saldo a mano ya está dentro de ese saldo."""
    from app import bank_sync, repo
    repo.set_balance("revolut", 9000)
    repo.set_setting("ajustes_saldo_revolut", (datetime.now() - timedelta(days=2)).replace(microsecond=0).isoformat())
    eb.transactions[B] = [tx("antes", "45.00", days_ago(5), name="REVOLUT"),
                          tx("mismo-dia", "45.00", days_ago(2), name="REVOLUT"),
                          tx("despues", "45.00", days_ago(1), name="REVOLUT")]
    link()
    backdate()
    report = bank_sync.sync("boursobank", first=True)
    assert report["transfers"] == 3 and report["manual_adjusted"] == 1 and balance("revolut") == 13500
    # el del mismo día no se puede saber: no se suma, pero tampoco se calla; queda por revisar
    assert report["review"] == 1
    reviews = bank_sync.pending_reviews()
    assert [(r["date"], r["target_key"], r["delta_cents"]) for r in reviews] == [(days_ago(2), "revolut", 4500)]
    assert "Revolut" in bank_sync.home_warning()["text"]
    bank_sync.sync("boursobank", first=True)
    assert balance("revolut") == 13500 and len(bank_sync.pending_reviews()) == 1
    assert bank_sync.resolve_review(reviews[0]["id"], apply=True) and balance("revolut") == 18000
    assert not bank_sync.resolve_review(reviews[0]["id"], apply=True) and balance("revolut") == 18000   # una sola vez
    assert bank_sync.pending_reviews() == [] and bank_sync.home_warning() is None
    bank_sync.sync("boursobank", first=True)
    assert balance("revolut") == 18000


def test_traspaso_nombrado_y_luego_llega_la_otra_mitad(eb):
    """Boursobank primero (Revolut a mano); después se conecta Revolut y trae la entrada: no se duplica."""
    from app import bank_sync, repo
    repo.set_balance("revolut", 1000)
    eb.transactions[B] = [tx("out", "45.00", days_ago(2), name="REVOLUT")]
    eb.transactions[R] = [tx("in", "45.00", days_ago(2), debit=False, name="M DUPONT")]
    eb.set_balance(R, "45.00")
    link("boursobank")
    backdate()
    bank_sync.sync("boursobank", first=True)
    assert balance("revolut") == 5500 and [t["kind"] for t in txs()] == ["traspaso"]
    link("revolut")
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["new"] == 0 and report["adopted"] == 1
    assert [(t["kind"], t["account_key"], t["counterpart_key"]) for t in txs()] == [("traspaso", "boursobank", "revolut")]
    assert balance("revolut") == 4500
    before = snapshot()
    bank_sync.sync("revolut", first=True)
    bank_sync.sync("boursobank", first=True)
    assert snapshot() == before


def test_ahorro_conectado_tambien(eb):
    from app import bank_sync
    eb.transactions[B] = [tx("b1", "300.00", days_ago(3), remit=["VIR VERS LEP"]),
                          tx("b2", "50.00", days_ago(1), debit=False, remit=["VIR DEPUIS LIVRET A"])]
    eb.transactions[L] = [tx("l1", "300.00", days_ago(3), debit=False, remit=["VIR DE COMPTE BANCAIRE"])]
    eb.transactions["uid-livret-1"] = []                      # el débito del Livret A aún no ha llegado
    for uid, amount in ((B, "100.00"), (L, "5300.00"), ("uid-livret-1", "950.00")):
        eb.set_balance(uid, amount)
    link(accounts=[BOURSO, LEP, LIVRET])
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["transfers"] == 2
    moves = {t["external_id"].split(":")[-1]: t for t in txs()}
    assert set(moves) == {"b1", "b2"}
    assert (moves["b1"]["account_key"], moves["b1"]["counterpart_key"], moves["b1"]["kind"]) == ("boursobank", "lep", "traspaso")
    assert (moves["b2"]["account_key"], moves["b2"]["counterpart_key"], moves["b2"]["kind"]) == ("livret_a", "boursobank", "traspaso")
    assert (balance("boursobank"), balance("lep"), balance("livret_a")) == (10000, 530000, 95000)
    eb.transactions["uid-livret-1"] = [tx("la1", "50.00", days_ago(1), remit=["VIR VERS COMPTE"])]
    report = bank_sync.sync("boursobank")
    assert report["new"] == 0 and report["adopted"] == 1 and len(txs()) == 2
    before = snapshot()
    bank_sync.sync("boursobank", first=True)
    assert snapshot() == before


# ───────────────────────── lo que el dueño ya había apuntado, o borra ─────────────────────────

def test_lo_apuntado_a_mano_no_se_duplica(eb):
    from app import bank_sync, repo
    link()
    repo.set_balance("revolut", 0)
    gasto = repo.add_transaction("boursobank", 2340, "Compra", when=days_ago(3), category="comida")
    traspaso = repo.add_transfer("boursobank", "revolut", 4500, when=days_ago(2))
    wd = repo.add_withdrawal("lep", 12000, "Dentista", when=days_ago(4))
    assert balance("revolut") == 4500
    eb.transactions[B] = [tx("g", "23.40", days_ago(2), name="CARREFOUR"),
                          tx("t", "45.00", days_ago(2), name="REVOLUT"),
                          tx("w", "120.00", days_ago(4), debit=False, remit=["VIR DEPUIS LEP"]),
                          tx("g-otro", "23.40", days_ago(20), name="CARREFOUR")]
    eb.set_balance(B, "500.00")
    backdate()
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["adopted"] == 3 and report["new"] == 1 and report["transfers"] == 0
    moves = txs()
    assert len(moves) == 4
    assert repo.transaction(gasto)["external_id"] == "eb:hashbourso000000:g"
    assert repo.transaction(gasto)["description"] == "Compra" and repo.transaction(gasto)["category_key"] == "comida"
    assert repo.transaction(traspaso)["external_id"] == "eb:hashbourso000000:t"
    assert repo.withdrawal(wd)["amount_cents"] == 12000 and len(repo.withdrawals()) == 1
    assert balance("revolut") == 4500 and balance("boursobank") == 50000
    before = snapshot()
    report = bank_sync.sync("boursobank", first=True)
    assert report["adopted"] == 0 and report["new"] == 0 and snapshot() == before


def test_lo_que_borra_el_dueno_no_vuelve(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super"), tx("out", "45.00", days_ago(4), name="M DUPONT"),
                          tx(None, "4.20", days_ago(0), name="Bar", status="PDNG")]
    eb.transactions[R] = [tx("in", "45.00", days_ago(4), debit=False, name="M DUPONT")]
    link("boursobank")
    link("revolut")
    bank_sync.sync("boursobank", first=True)
    bank_sync.sync("revolut", first=True)
    by = {t["description"]: t for t in txs()}
    assert by["M DUPONT"]["kind"] == "traspaso" and len(by) == 3
    for t in by.values():
        assert repo.delete_transaction(t["id"])
    reasons = {i["external_id"]: i["reason"] for i in table("bank_ignored")}
    assert reasons["eb:hashbourso000000:a"] == "borrado" and reasons["eb:hashbourso000000:out"] == "borrado"
    assert "eb:hashrevolut00000:in" in reasons and any(k.startswith("ebp:") for k in reasons)
    for key in ("boursobank", "revolut", "boursobank"):
        report = bank_sync.sync(key, first=True)
        assert report["ok"] and report["new"] == 0 and report["pending"] == 0
    assert txs() == []
    repo.delete_transaction(repo.add_transaction("swile", 500, "A mano"))      # lo que no es del banco no se apunta
    assert len(table("bank_ignored")) == 4


# ───────────────────────── caducidad, límites y fallos ─────────────────────────

def _conn():
    from app import bank_sync
    return bank_sync.connection("boursobank")


def test_sesion_caducada(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    link()
    assert bank_sync.sync("boursobank", first=True)["ok"]
    for code in ("EXPIRED_SESSION", "REVOKED_SESSION", "CLOSED_SESSION"):
        from app import db
        with db.connect() as con:
            con.execute("UPDATE bank_connections SET status = 'conectada'")
        eb.fail["balances"] = [(401, code)]
        report = bank_sync.sync("boursobank")
        assert not report["ok"] and report["error_code"] == code
        assert _conn()["status"] == "caducada" and _conn()["last_error"]
        assert repo.account("boursobank")["connection_status"] == "caducada"
    assert bank_sync.due() == []                               # ya no se intenta sola
    assert len(txs()) == 1                                     # lo importado se queda
    assert bank_sync.status_view("boursobank")["state"] == "caducada"


def test_permiso_vencido_no_sale_a_la_red(eb, monkeypatch):
    from app import bank_sync
    link(days=10)
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(days=11))
    assert bank_sync.status_view("boursobank")["state"] == "caducada"
    eb.calls.clear()
    report = bank_sync.sync("boursobank")
    assert not report["ok"] and report["error_code"] == "EXPIRED_SESSION" and eb.calls == []
    assert _conn()["status"] == "caducada"
    link(days=10)                                              # vuelve a 'conectada' con la fecha vieja
    assert bank_sync.mark_expired() == 1 and _conn()["status"] == "caducada"


def test_limite_de_consultas_espera_seis_horas(eb, monkeypatch):
    from app import bank_sync
    link()
    eb.fail["transactions"] = [(429, "ASPSP_RATE_LIMIT_EXCEEDED")]
    report = bank_sync.sync("boursobank")
    assert not report["ok"] and report["error_code"] == "ASPSP_RATE_LIMIT_EXCEEDED"
    conn = _conn()
    assert conn["status"] == "conectada" and "consultas" in conn["last_error"]
    wait = bank_sync.parse_dt(conn["next_sync_after"]) - bank_sync._now()
    assert timedelta(hours=5, minutes=59) < wait <= timedelta(hours=6)
    assert bank_sync.due() == []
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(hours=6, minutes=1))
    assert bank_sync.due() == ["boursobank"]
    reports = bank_sync.run_due()
    assert len(reports) == 1 and reports[0]["ok"]
    conn = _conn()
    assert conn["last_error"] is None and conn["next_sync_after"] is None


def test_fallo_del_banco_conserva_el_estado(eb):
    from app import bank_sync, repo
    link()
    for status, code in ((500, "ASPSP_ERROR"), (408, "ASPSP_TIMEOUT")):
        eb.fail["balances"] = [(status, code)]
        report = bank_sync.sync("boursobank")
        assert not report["ok"] and _conn()["status"] == "conectada" and _conn()["last_error"]
    eb.raise_timeout = True
    assert bank_sync.sync("boursobank")["error_code"] == "TIMEOUT" and _conn()["status"] == "conectada"
    assert bank_sync.status_view("boursobank")["state"] == "error"         # en pantalla se ve que falló
    eb.raise_timeout = False
    assert bank_sync.sync("boursobank")["ok"] and bank_sync.status_view("boursobank")["state"] == "conectada"
    eb.fail["balances"] = [(401, "UNAUTHORIZED_ACCESS")]
    assert not bank_sync.sync("boursobank")["ok"]
    assert _conn()["status"] == "error" and bank_sync.due() == []
    assert repo.account("boursobank")["connection"] == "enable_banking"


def test_una_cuenta_inaccesible_no_tumba_las_demas(eb):
    from app import bank_sync
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    eb.set_balance(B, "10.00")
    eb.set_balance(L, "77.00")
    link(accounts=[BOURSO, LEP])
    eb.fail["balances"] = [(403, "ASPSP_ACCOUNT_NOT_ACCESSIBLE")]          # la primera cuenta (la corriente)
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and report["partial"]
    assert [bool(a["error"]) for a in report["accounts"]] == [True, False]
    assert balance("lep") == 7700 and txs() == []
    assert bank_sync.sync("boursobank", first=True)["new"] == 1


def test_cada_seis_horas_como_mucho(eb, monkeypatch):
    from app import bank_sync
    link("boursobank")
    link("revolut")
    assert bank_sync.due() == ["boursobank", "revolut"]                    # nunca sincronizados
    assert [r["ok"] for r in bank_sync.run_due()] == [True, True]
    assert not any(k.startswith("psu-") for c in eb.calls for k in c["headers"])   # sola: sin cabeceras PSU
    assert bank_sync.due() == [] and bank_sync.run_due() == []
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(hours=5, minutes=50))
    assert bank_sync.due() == []
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(hours=6, minutes=1))
    assert bank_sync.due() == ["boursobank", "revolut"]
    calls = len(eb.calls)
    monkeypatch.setattr(bank_sync, "sync", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("roto")))
    assert bank_sync.run_due() == [] and len(eb.calls) == calls            # un fallo no tumba el hilo


def test_con_datos_de_ejemplo_no_se_importa(eb):
    from app import bank_sync, seed
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    link()
    seed.load_demo()
    eb.calls.clear()
    report = bank_sync.sync("boursobank", first=True)
    assert not report["ok"] and report["error_code"] == "DEMO" and eb.calls == []
    assert bank_sync.run_due() == []
    seed.clear_demo()
    assert bank_sync.sync("boursobank", first=True)["new"] == 1


def test_categorizador_roto_no_tumba_la_importacion(eb, monkeypatch):
    import app
    from app import bank_sync
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    link()
    calls = []

    class Bien:
        @staticmethod
        def categorize_pending(*args, **kwargs):
            calls.append(1)
            return {"reglas": 1, "claude": 0, "sin_categoria": 0, "error": False, "detalle": "no se copia"}

    class Roto:
        @staticmethod
        def categorize_pending(*args, **kwargs):
            raise RuntimeError("no debería tumbar la importación")

    monkeypatch.setattr(app, "categorizer", Bien, raising=False)
    report = bank_sync.sync("boursobank", first=True)
    assert report["ok"] and calls == [1]
    assert report["categorizer"] == {"reglas": 1, "claude": 0, "sin_categoria": 0, "error": False,
                                     "por_defecto": 0, "reembolsos": 0}
    monkeypatch.setattr(app, "categorizer", Roto, raising=False)
    report = bank_sync.sync("boursobank")
    assert report["ok"] and report["categorizer"] is None
    eb.fail["balances"] = [(401, "EXPIRED_SESSION")]
    monkeypatch.setattr(app, "categorizer", Bien, raising=False)
    assert not bank_sync.sync("boursobank")["ok"] and calls == [1]        # si falla, no se llama


def test_estados_de_autorizacion(eb, monkeypatch):
    from app import bank_sync
    state = bank_sync.new_state("revolut", "Revolut", "LT", "http://testserver/banco/callback")
    row, why = bank_sync.consume_state(state)
    assert why == "" and (row["account_key"], row["aspsp_name"], row["aspsp_country"]) == ("revolut", "Revolut", "LT")
    assert bank_sync.consume_state(state) == (None, "desconocido")         # un solo uso
    assert bank_sync.consume_state("") == (None, "desconocido")
    assert bank_sync.consume_state("x" * 500) == (None, "desconocido")
    state = bank_sync.new_state("revolut", "Revolut", "LT", "http://testserver/banco/callback")
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(minutes=30, seconds=1))
    assert bank_sync.consume_state(state) == (None, "caducado")
    assert table("bank_auth_states") == []
    assert len({bank_sync.new_state("revolut", "R", "LT", "u") for _ in range(20)}) == 20


def test_informe_guardado_sin_datos_delicados(eb):
    from app import bank_sync, repo
    eb.transactions[B] = [tx("a", "10.00", days_ago(6), name="Super")]
    link()
    bank_sync.sync("boursobank", first=True)
    saved = repo.get_setting("eb_informe_boursobank")
    assert saved and "sesion-" not in saved and "uid-" not in saved and "hashbourso" not in saved
    assert bank_sync.last_report("boursobank")["new"] == 1
    assert datetime.now(timezone.utc) - bank_sync.parse_dt(_conn()["last_sync"]) < timedelta(minutes=1)
