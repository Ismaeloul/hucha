"""El día de un movimiento del banco: un cargo, el día del apunte; dinero que llega (un
reembolso sobre todo), el día de valor cuando es posterior. Corrección de lo ya importado con
la regla antigua, relectura única de todo el historial y cómo se pinta un reembolso.
Todos los nombres, textos e importes son inventados."""
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from tests.test_banco_fake import account, balance, days_ago, eb, tx  # noqa: F401
from tests.test_banco_sync import B, R, backdate, link, snapshot, table, txs

DUENO = "LUCAS MARTIN FERRER SOTO"
PSU = {"Psu-Ip-Address": "127.0.0.1"}        # el dueño está delante: ha pulsado «Sincronizar ahora»
REV = account("uid-revolut-1", "hashrevolut000001dddd", DUENO, "CACC", "LT121000011101001000")


def btx(ref, amount, booking, value, debit=False, **kw):
    """Un movimiento del banco con día de apunte y día de valor distintos (`None` = el banco no lo da)."""
    row = tx(ref, amount, booking or value, debit=debit, **kw)
    row["booking_date"], row["value_date"] = booking, value
    return row


def link_rev():
    link("revolut", accounts=[REV], mapping={R: "revolut"})


def forget_dates(key):
    """Como una Hucha recién actualizada: nunca ha hecho el repaso de fechas de ese banco."""
    from app import bank_sync, db
    with db.connect() as con:
        con.execute("DELETE FROM settings WHERE key = ?", (bank_sync.DATES_KEY.format(key),))


def as_old_rule(ext, day):
    """Deja una fila como la guardaba la regla antigua: con el día del apunte y sin `bank_date`
    (la columna que apunta qué día puso la importación no existía)."""
    from app import db
    with db.connect() as con:
        assert con.execute("UPDATE transactions SET date = ?, bank_date = NULL WHERE external_id = ?",
                           (day, ext)).rowcount == 1


def by_ref(ref):
    return next(t for t in txs() if str(t["external_id"]).endswith(":" + ref))


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


# ───────────────────────── la regla ─────────────────────────

def test_el_dia_de_un_cargo_es_el_del_apunte_y_el_de_un_abono_el_de_valor():
    from app.bank_sync import parse_row
    cargo, _ = parse_row(btx("a", "12.00", "2026-03-10", "2026-03-12", debit=True, code="CARD_PAYMENT"))
    assert (cargo["date"], cargo["booked"]) == ("2026-03-10", "2026-03-10")
    abono, _ = parse_row(btx("b", "12.00", "2026-03-10", "2026-03-12", code="CARD_REFUND"))
    assert (abono["date"], abono["booked"]) == ("2026-03-12", "2026-03-10")
    # Sin día de valor, con uno ilegible o con uno ANTERIOR al apunte: el del apunte, como siempre.
    for value in (None, "", "ayer", "2026-03-08", "2026-03-10", "9999-01-01"):
        row, _ = parse_row(btx("c", "12.00", "2026-03-10", value))
        assert (row["date"], row["booked"]) == ("2026-03-10", "2026-03-10"), value
    # Un día de valor que aún no ha llegado no se usa: el movimiento no puede quedar en el futuro.
    hoy = date(2026, 3, 11)
    futuro, _ = parse_row(btx("f", "12.00", "2026-03-10", "2026-03-12", code="CARD_REFUND"), hoy)
    assert (futuro["date"], futuro["booked"]) == ("2026-03-10", "2026-03-10")
    justo, _ = parse_row(btx("g", "12.00", "2026-03-10", "2026-03-11", code="CARD_REFUND"), hoy)
    assert justo["date"] == "2026-03-11"
    # Sin día de apunte (un pendiente): el de valor, que es lo que ya hacía Hucha.
    row, _ = parse_row(btx("d", "12.00", None, "2026-03-12", status="PDNG"))
    assert (row["date"], row["booked"], row["pending"]) == ("2026-03-12", "2026-03-12", True)
    assert parse_row(btx("e", "12.00", None, None))[1] == "invalido"


def test_el_id_de_una_fila_sin_referencia_no_cambia_con_la_regla_nueva():
    """El id sin referencia lleva la fecha dentro: se sigue calculando con el día del apunte, o
    los abonos ya importados entrarían otra vez con otro id."""
    from app.bank_sync import assign_ids, parse_row
    antes, _ = parse_row(btx(None, "20.00", "2026-03-10", "2026-03-10", name="Tienda Uno"))
    ahora, _ = parse_row(btx(None, "20.00", "2026-03-10", "2026-03-13", name="Tienda Uno"))
    assign_ids([antes], "x" * 16)
    assign_ids([ahora], "x" * 16)
    assert antes["ext"] == ahora["ext"] and ahora["date"] == "2026-03-13"


def test_un_reembolso_nuevo_entra_el_dia_en_que_llega_y_resta_en_ese_mes(eb):
    from app import bank_sync, repo
    link_rev()
    today = date.today()
    first = today.replace(day=1)
    last_month = first - timedelta(days=1)
    eb.transactions[R] = [
        tx("compra", "80.00", last_month.isoformat(), name="Tienda Uno", code="CARD_PAYMENT"),
        tx("otra", "50.00", first.isoformat(), name="Tienda Dos", code="CARD_PAYMENT"),
        # Devolución de la compra del mes pasado: el banco la apunta con el día de la compra y el dinero llega hoy.
        btx("dev", "30.00", last_month.isoformat(), first.isoformat(), name=DUENO, remit=["Refund from Tienda Uno"],
            code="CARD_REFUND"),
    ]
    eb.set_balance(R, "400.00")
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["new"] == 3 and report["refunds"] == 1 and report["dates_fixed"] == 0
    dev = by_ref("dev")
    assert (dev["kind"], dev["description"], dev["date"], dev["amount_cents"]) == \
        ("reembolso", "Tienda Uno", first.isoformat(), 3000)
    assert repo.spend_total(first, today) == 2000                    # 50 − 30: resta en el mes en que llega
    assert repo.spend_total(*repo.month_range(last_month)) == 8000   # y no en el de la compra
    assert balance("revolut") == 40000                               # el saldo es el del banco
    before = snapshot()
    assert bank_sync.sync("revolut")["dates_fixed"] == 0
    assert snapshot() == before


# ───────────────────────── lo ya importado ─────────────────────────

def test_lo_ya_importado_se_corrige_al_releerlo_y_nada_mas_cambia(eb):
    from app import bank_sync, repo
    link_rev()
    compra, llega = days_ago(6), days_ago(2)
    eb.transactions[R] = [
        tx("compra", "75.00", compra, name="Tienda Uno", code="CARD_PAYMENT"),
        btx("dev", "75.00", compra, llega, name=DUENO, remit=["Refund from Tienda Uno"], code="CARD_REFUND"),
        btx("nomina", "900.00", compra, llega, name="Empresa Inventada SL", code="TRANSFER"),
        btx("cargo", "9.00", compra, llega, debit=True, name="Tienda Dos", code="CARD_PAYMENT"),
    ]
    eb.set_balance(R, "500.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    for ref in ("dev", "nomina"):                       # como quedaron con la regla antigua
        as_old_rule(f"eb:hashrevolut00000:{ref}", compra)
    forget_dates("revolut")                             # una Hucha recién actualizada
    assert repo.spend_total(compra, compra) == 900      # 75 + 9 − 75 del reembolso, todo el mismo día
    before = {t["id"]: t for t in txs()}
    report = bank_sync.sync("revolut")
    assert report["ok"] and report["known"] == 4 and report["new"] == 0 and report["dates_fixed"] == 2
    after = {t["id"]: t for t in txs()}
    for tx_id, old in before.items():
        new = after[tx_id]
        changed = {k for k in old if old[k] != new[k]}
        ref = old["external_id"].rsplit(":", 1)[1]
        assert changed == ({"date", "day", "bank_date"} if ref in ("dev", "nomina") else set()), (ref, changed)
    assert by_ref("dev")["date"] == llega and by_ref("nomina")["date"] == llega
    assert by_ref("cargo")["date"] == compra            # un cargo no se mueve nunca
    assert repo.spend_total(compra, compra) == 8400 and repo.spend_total(llega, llega) == 0
    assert repo.spend_total(compra, llega) == 900       # el total del periodo no cambia: solo el día
    assert balance("revolut") == 50000
    assert bank_sync.dates_state("revolut")["fixed"] == 2
    again = snapshot()
    assert bank_sync.sync("revolut")["dates_fixed"] == 0 and snapshot() == again


def test_no_se_corrige_lo_que_el_dueno_toco(eb):
    from app import bank_sync, db, repo
    link_rev()
    compra, llega, suya = days_ago(6), days_ago(2), days_ago(4)
    eb.transactions[R] = [
        btx(ref, "10.00", compra, llega, name="Tienda Uno", code="CARD_REFUND")
        for ref in ("fecha", "traspaso", "adoptada", "saldo", "intacta")]
    eb.set_balance(R, "500.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    for ref in ("traspaso", "adoptada", "saldo", "intacta"):
        as_old_rule(f"eb:hashrevolut00000:{ref}", compra)
    repo.update_transaction(by_ref("fecha")["id"], when=suya)          # el dueño le puso SU fecha
    with db.connect() as con:
        con.execute("UPDATE transactions SET kind = 'traspaso' WHERE external_id LIKE '%:traspaso'")
        con.execute("UPDATE transactions SET bank_auto = 'manual' WHERE external_id LIKE '%:adoptada'")
        con.execute("UPDATE transactions SET balance_applied = 1 WHERE external_id LIKE '%:saldo'")
    report = bank_sync.sync("revolut")
    assert report["ok"] and report["dates_fixed"] == 1
    assert by_ref("fecha")["date"] == suya
    assert {by_ref(r)["date"] for r in ("traspaso", "adoptada", "saldo")} == {compra}
    assert by_ref("intacta")["date"] == llega


def test_relectura_unica_de_todo_el_historial_tras_actualizar(eb):
    from app import bank_sync, db
    link_rev()
    compra, llega = days_ago(200), days_ago(197)
    eb.transactions[R] = [
        btx("vieja", "40.00", compra, llega, name=DUENO, remit=["Refund from Tienda Uno"], code="CARD_REFUND"),
        tx("reciente", "5.00", days_ago(1), name="Tienda Dos", code="CARD_PAYMENT")]
    eb.set_balance(R, "100.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    as_old_rule("eb:hashrevolut00000:vieja", compra)
    forget_dates("revolut")
    assert not bank_sync.dates_state("revolut")["done"]

    report = bank_sync.sync("revolut")                   # sin el dueño delante, como el planificador:
    assert report["ok"] and not report["full"] and not report["redate"]     # nunca pide todo el historial
    assert eb.of("transactions")[-1]["params"]["strategy"] == "default"
    assert by_ref("vieja")["date"] == compra and bank_sync.dates_state("revolut")["tries"] == 0
    # … pero la copia ya está hecha y apuntada: el informe puede ofrecer el botón.
    assert bank_sync.dates_state("revolut")["backup"] == bank_sync.dates_backup_path().name

    report = bank_sync.sync("revolut", psu_headers=PSU)  # el dueño pulsa «Sincronizar ahora»
    assert report["ok"] and report["full"] and report["redate"] and report["dates_fixed"] == 1
    assert eb.of("transactions")[-1]["params"]["strategy"] == "longest"
    assert by_ref("vieja")["date"] == llega
    state = bank_sync.dates_state("revolut")
    assert state["done"] and state["fixed"] == 1 and state["tries"] == 1
    # Antes de cambiar nada sin que nadie lo pida, una copia entera de la base de datos.
    assert state["backup"] == bank_sync.dates_backup_path().name and bank_sync.dates_backup_path().exists()
    import sqlite3
    copy = sqlite3.connect(bank_sync.dates_backup_path())
    try:
        assert copy.execute("SELECT date FROM transactions WHERE external_id LIKE '%:vieja'").fetchone()[0] == compra
    finally:
        copy.close()

    report = bank_sync.sync("revolut")                   # la siguiente ya es una sincronización normal
    assert report["ok"] and not report["full"] and not report["redate"] and report["dates_fixed"] == 0
    assert eb.of("transactions")[-1]["params"]["strategy"] == "default"
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM transactions").fetchone()[0] == 2


def test_si_el_banco_no_da_todo_el_historial_se_sincroniza_igual_y_se_deja_de_insistir(eb):
    from app import bank_sync
    link_rev()
    compra, llega = days_ago(200), days_ago(197)
    eb.transactions[R] = [
        btx("vieja", "40.00", compra, llega, name="Tienda Uno", code="CARD_REFUND"),
        btx("cerca", "15.00", days_ago(5), days_ago(3), name="Tienda Uno", code="CARD_REFUND")]
    eb.set_balance(R, "100.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    as_old_rule("eb:hashrevolut00000:vieja", compra)
    as_old_rule("eb:hashrevolut00000:cerca", days_ago(5))
    forget_dates("revolut")

    for attempt in (1, 2, 3):
        eb.fail["transactions"] = [(422, "WRONG_TRANSACTIONS_PERIOD")]      # rechaza la petición larga
        n, saldos = len(eb.of("transactions")), len(eb.of("balances"))
        report = bank_sync.sync("revolut", psu_headers=PSU)
        assert report["ok"] and not report["redate"], report
        assert [c["params"]["strategy"] for c in eb.of("transactions")[n:]] == ["longest", "default"]
        assert len(eb.of("balances")) == saldos + 1          # los saldos no se piden dos veces
        state = bank_sync.dates_state("revolut")
        assert not state["done"] and state["tries"] == attempt
    assert by_ref("cerca")["date"] == days_ago(3)            # lo reciente sí se ha corregido
    assert by_ref("vieja")["date"] == compra                 # lo antiguo espera
    assert bank_sync.connection("revolut")["status"] == "conectada"

    n = len(eb.of("transactions"))
    assert bank_sync.sync("revolut", psu_headers=PSU)["ok"]  # cuarto intento: ya no se pide todo por su cuenta
    assert [c["params"]["strategy"] for c in eb.of("transactions")[n:]] == ["default"]
    assert bank_sync.dates_state("revolut")["tries"] == 3

    report = bank_sync.sync("revolut", psu_headers=PSU, full=True)     # el botón del informe lo pide a propósito
    assert report["ok"] and report["redate"] and report["dates_fixed"] == 1
    assert by_ref("vieja")["date"] == llega and bank_sync.dates_state("revolut")["done"]


def test_limite_de_consultas_durante_la_relectura_espera_como_siempre(eb):
    from app import bank_sync
    link_rev()
    eb.transactions[R] = [btx("vieja", "40.00", days_ago(200), days_ago(197), name="Tienda Uno", code="CARD_REFUND")]
    assert bank_sync.sync("revolut", first=True)["ok"]
    forget_dates("revolut")
    eb.fail["transactions"] = [(429, "ASPSP_RATE_LIMIT_EXCEEDED")]
    n = len(eb.of("transactions"))
    report = bank_sync.sync("revolut", psu_headers=PSU)
    assert not report["ok"] and report["error_code"] == "ASPSP_RATE_LIMIT_EXCEEDED"
    assert len(eb.of("transactions")) == n + 1               # no se insiste con otra petición
    conn = bank_sync.connection("revolut")
    assert conn["status"] == "conectada" and conn["next_sync_after"] and bank_sync.due() == []
    assert bank_sync.dates_state("revolut")["tries"] == 1 and not bank_sync.dates_state("revolut")["done"]


def test_sin_copia_de_seguridad_no_se_corrige_ninguna_fecha(eb):
    from app import bank_sync
    link_rev()
    compra, llega = days_ago(6), days_ago(2)
    eb.transactions[R] = [btx("dev", "75.00", compra, llega, name="Tienda Uno", code="CARD_REFUND")]
    assert bank_sync.sync("revolut", first=True)["ok"]
    as_old_rule("eb:hashrevolut00000:dev", compra)
    forget_dates("revolut")

    def broken(target=None):
        raise OSError("disco lleno")
    real, bank_sync._backup = bank_sync._backup, broken
    try:
        report = bank_sync.sync("revolut")
    finally:
        bank_sync._backup = real
    assert report["ok"] and report["dates_fixed"] == 0 and not report["full"]
    assert by_ref("dev")["date"] == compra and bank_sync.dates_state("revolut")["backup"] is None
    report = bank_sync.sync("revolut")                       # a la siguiente, con copia, sí
    assert report["ok"] and report["dates_fixed"] == 1 and by_ref("dev")["date"] == llega


# ───────────────────────── traspasos, apuntes a mano y pendientes ─────────────────────────

def test_el_dinero_propio_que_llega_sigue_con_el_dia_del_apunte(eb):
    """Recargas y traspasos entre cuentas del dueño no cambian de día: sus dos mitades se casan por fechas."""
    from app import bank_sync
    link("boursobank")
    link_rev()
    eb.transactions[B] = [tx("b-out", "45.00", days_ago(8), name="REVOLUT", remit=["VIR VERS REVOLUT"])]
    eb.transactions[R] = [
        btx("r-in", "45.00", days_ago(6), days_ago(2), name=DUENO, code="TRANSFER"),          # la otra mitad
        btx("recarga", "20.00", days_ago(7), days_ago(3), remit=["Top-Up by *1234"], code="TOPUP")]
    eb.set_balance(B, "100.00")
    eb.set_balance(R, "100.00")
    assert bank_sync.sync("boursobank", first=True)["ok"]
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"]
    moves = txs()
    assert [(t["kind"], t["date"]) for t in moves] == [("traspaso", days_ago(8)), ("traspaso", days_ago(7))]
    pair = moves[0]
    assert (pair["account_key"], pair["counterpart_key"], pair["amount_cents"]) == ("boursobank", "revolut", -4500)
    assert {i["external_id"] for i in table("bank_ignored")} == {"eb:hashrevolut00000:r-in"}
    before = snapshot()
    for key in ("revolut", "boursobank"):
        report = bank_sync.sync(key)
        assert report["ok"] and report["new"] == 0 and report["dates_fixed"] == 0
    assert snapshot() == before


def test_un_reembolso_apuntado_a_mano_se_enlaza_con_cualquiera_de_los_dos_dias(eb):
    from app import bank_sync, repo
    link_rev()
    repo.set_balance("revolut", 0)
    compra, llega = days_ago(12), days_ago(4)
    cerca_del_apunte = repo.add_transaction("revolut", 1500, "Devolución uno", when=days_ago(14), kind="reembolso")
    cerca_del_valor = repo.add_transaction("revolut", 2500, "Devolución dos", when=days_ago(2), kind="reembolso")
    eb.transactions[R] = [btx("uno", "15.00", compra, llega, name="Tienda Uno", code="CARD_REFUND"),
                          btx("dos", "25.00", compra, llega, name="Tienda Dos", code="CARD_REFUND")]
    eb.set_balance(R, "40.00")
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["adopted"] == 2 and report["new"] == 0
    assert len(txs()) == 2
    assert repo.transaction(cerca_del_apunte)["external_id"] == "eb:hashrevolut00000:uno"
    assert repo.transaction(cerca_del_valor)["external_id"] == "eb:hashrevolut00000:dos"
    # Son filas del dueño: su fecha no se toca al releerlas.
    assert bank_sync.sync("revolut")["dates_fixed"] == 0
    assert repo.transaction(cerca_del_apunte)["date"] == days_ago(14)


def test_un_abono_pendiente_se_sustituye_por_el_asentado_con_su_dia_de_valor(eb):
    from app import bank_sync
    link_rev()
    eb.transactions[R] = [btx(None, "30.00", days_ago(3), days_ago(3), name="Tienda Uno", status="PDNG", code="CARD_REFUND")]
    eb.set_balance(R, "10.00")
    assert bank_sync.sync("revolut", first=True)["pending"] == 1
    pend = txs()
    assert len(pend) == 1 and pend[0]["pending"] and pend[0]["date"] == days_ago(3)
    eb.transactions[R] = [btx("dev", "30.00", days_ago(3), days_ago(0), name="Tienda Uno", code="CARD_REFUND")]
    report = bank_sync.sync("revolut")
    assert report["ok"] and report["new"] == 1 and report["pending"] == 0
    rows = txs()
    assert len(rows) == 1 and not rows[0]["pending"] and rows[0]["date"] == days_ago(0)


# ───────────────────────── tipo de comercio ─────────────────────────

def test_se_guarda_el_tipo_de_comercio_y_se_completa_en_lo_ya_importado(eb):
    from app import bank_sync, db
    link_rev()
    compra = tx("c", "12.00", days_ago(3), name="Tienda Uno", code="CARD_PAYMENT")
    raro = tx("r", "5.00", days_ago(3), name="Tienda Dos", code="CARD_PAYMENT")
    raro["merchant_category_code"] = "<b>54</b>"
    eb.transactions[R] = [compra, raro]
    assert bank_sync.sync("revolut", first=True)["ok"]

    def mcc():
        with db.connect() as con:
            return {r["external_id"].rsplit(":", 1)[1]: r["bank_mcc"]
                    for r in con.execute("SELECT external_id, bank_mcc FROM transactions")}
    assert mcc() == {"c": None, "r": None}
    compra["merchant_category_code"] = "5411"
    # La importación no cambia nada más de la fila. La categoría sí puede llegar ahora: con el
    # tipo de comercio, la categorización que va tras importar ya sabe que es comida.
    aparte = ("bank_mcc", "category_id", "category_source")
    before = [{k: v for k, v in t.items() if k not in aparte} for t in snapshot()[0]]
    assert bank_sync.sync("revolut")["known"] == 2
    assert mcc() == {"c": "5411", "r": None}
    assert [{k: v for k, v in t.items() if k not in aparte} for t in snapshot()[0]] == before
    with db.connect() as con:
        assert [tuple(r) for r in con.execute(
            "SELECT c.key, t.category_source FROM transactions t LEFT JOIN categories c ON c.id = t.category_id"
            " WHERE t.external_id LIKE '%:c'")] == [("comida", "mcc")]
    nueva = tx("n", "7.00", days_ago(1), name="Tienda Tres", code="CARD_PAYMENT")
    nueva["merchant_category_code"] = 5812
    eb.transactions[R].append(nueva)
    assert bank_sync.sync("revolut")["new"] == 1 and mcc()["n"] == "5812"


# ───────────────────────── pantallas ─────────────────────────

def test_el_informe_dice_cuantas_fechas_se_han_corregido(eb):
    from app import bank_sync
    from app.main import app
    link_rev()
    compra, llega = days_ago(6), days_ago(2)
    eb.transactions[R] = [btx("dev", "75.00", compra, llega, name="Tienda Uno", code="CARD_REFUND")]
    assert bank_sync.sync("revolut", first=True)["ok"]
    as_old_rule("eb:hashrevolut00000:dev", compra)
    forget_dates("revolut")
    with TestClient(app) as web:
        # Sin el dueño delante solo se corrige lo reciente; el informe ofrece leer todo el historial.
        assert bank_sync.sync("revolut")["dates_fixed"] == 1
        page = web.get("/banco/informe/revolut").text
        assert "1 movimiento de dinero que te llegó ha cambiado de día" in page
        assert "solo lo hace contigo delante" in page and "Leer todo el historial ahora" in page
        assert "(de momento se ha corregido 1)" in page and "todavía no ha podido" not in page
        eb.fail["transactions"] = [(422, "WRONG_TRANSACTIONS_PERIOD")]
        assert bank_sync.sync("revolut", psu_headers=PSU)["ok"]          # lo intenta y el banco no lo da
        page = web.get("/banco/informe/revolut").text
        assert "todavía no ha podido" in page and "Leer todo el historial ahora" in page
        r = web.post("/banco/sincronizar/revolut", data={"todo": "1"}, follow_redirects=False)
        assert r.status_code == 303
        page = web.get("/banco/informe/revolut").text
        assert "se volvió a leer todo el historial de Revolut" in page and "1 movimiento ha cambiado de día" in page
        assert "antes-de-fechas-v1" in page and "todavía no ha podido" not in page
        assert 'id="view"' in page


def test_un_reembolso_se_lee_entero_en_la_lista_y_en_inicio(empty_client):
    from app import repo
    today = date.today()
    repo.add_transaction("revolut", 9000, "Zapatos", today, "gasto", category="ropa")
    repo.add_transaction("revolut", 6410, "Tienda Con Un Nombre Largo", today, "reembolso", category="ropa")
    repo.add_transaction("revolut", 500, "Devolución suelta", today, "reembolso")
    lista = empty_client.get("/movimientos").text
    assert "Reembolso de ropa · Revolut" in lista and "+64,10 €" in lista and "+5,00 €" in lista
    assert "Reembolso · Revolut" in lista                       # sin categoría también se dice
    # Sin etiqueta junto al nombre: en un móvil le quitaba el sitio al comercio.
    assert "whitespace-nowrap text-on-surface-variant bg-surface-container-high\">Reembolso<" not in lista
    assert "-20,90 €" in lista                                  # cabecera del día: 90 − 64,10 − 5, una sola vez
    solo = empty_client.get("/movimientos?tipo=reembolso").text
    assert "Tienda Con Un Nombre Largo" in solo and "Zapatos" not in solo
    inicio = empty_client.get("/").text
    # En Inicio el día va lo primero: la línea se corta por el final en un móvil y lo que se
    # pierde es la cuenta (o el final de la categoría), nunca el día.
    assert "Hoy · Reembolso de ropa · Revolut" in inicio and "Hoy · Reembolso · Revolut" in inicio
    assert "Revolut · Hoy" not in inicio.split("Tienda Con Un Nombre Largo")[1][:600]


# ───────────────────────── tras la revisión ─────────────────────────

def test_la_copia_previa_no_se_pisa_cuando_llega_el_segundo_banco(eb):
    """La copia es una para los dos bancos: la hace el primero que va a corregir algo y el
    segundo la respeta, o guardaría fechas ya corregidas como si fueran «las de antes»."""
    import sqlite3
    from app import bank_sync
    link("boursobank")
    link_rev()
    compra, llega = days_ago(6), days_ago(2)
    eb.transactions[B] = [btx("b-dev", "20.00", compra, llega, name="Tienda Uno", code="CARD_REFUND")]
    eb.transactions[R] = [btx("r-dev", "30.00", compra, llega, name="Tienda Dos", code="CARD_REFUND")]
    eb.set_balance(B, "100.00")
    eb.set_balance(R, "100.00")
    assert bank_sync.sync("boursobank", first=True)["ok"] and bank_sync.sync("revolut", first=True)["ok"]
    with __import__("app.db", fromlist=["db"]).connect() as con:
        con.execute("UPDATE transactions SET date = ?, bank_date = NULL", (compra,))     # como antes de actualizar
    forget_dates("boursobank")
    forget_dates("revolut")
    if bank_sync.dates_backup_path().exists():
        bank_sync.dates_backup_path().unlink()

    assert bank_sync.sync("boursobank")["dates_fixed"] == 1
    assert bank_sync.sync("revolut")["dates_fixed"] == 1
    assert bank_sync.dates_state("boursobank")["backup"] == bank_sync.dates_state("revolut")["backup"] \
        == bank_sync.dates_backup_path().name
    copy = sqlite3.connect(bank_sync.dates_backup_path())
    try:
        assert {r[0] for r in copy.execute("SELECT date FROM transactions")} == {compra}
    finally:
        copy.close()
    assert {t["date"] for t in txs()} == {llega}


def test_si_el_dueno_devuelve_la_fecha_al_dia_del_apunte_se_respeta(eb):
    from app import bank_sync, repo
    link_rev()
    compra, llega = days_ago(6), days_ago(2)
    eb.transactions[R] = [
        btx("nueva", "10.00", compra, llega, name="Tienda Uno", code="CARD_REFUND"),
        btx("vieja", "12.00", compra, llega, name="Tienda Dos", code="CARD_REFUND")]
    eb.set_balance(R, "50.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    with __import__("app.db", fromlist=["db"]).connect() as con:      # «vieja»: importada antes de la columna
        con.execute("UPDATE transactions SET date = ?, bank_date = NULL WHERE external_id LIKE '%:vieja'", (compra,))
    assert bank_sync.sync("revolut")["dates_fixed"] == 1 and by_ref("vieja")["date"] == llega
    # El dueño prefiere verlas el día de la compra y las cambia a mano, como cualquier movimiento.
    for ref in ("nueva", "vieja"):
        assert repo.update_transaction(by_ref(ref)["id"], when=compra)
    for _ in range(2):
        report = bank_sync.sync("revolut")
        assert report["ok"] and report["dates_fixed"] == 0
    report = bank_sync.sync("revolut", psu_headers=PSU, full=True)    # ni releyendo todo el historial
    assert report["ok"] and report["dates_fixed"] == 0
    assert by_ref("nueva")["date"] == compra and by_ref("vieja")["date"] == compra


def test_un_abono_con_dia_de_valor_futuro_espera_en_el_dia_del_apunte(eb, monkeypatch):
    from datetime import datetime, timezone
    from app import bank_sync, repo
    link_rev()
    hoy = date.today()
    llega = (hoy + timedelta(days=3)).isoformat()
    eb.transactions[R] = [btx("dev", "30.00", days_ago(1), llega, name="Tienda Uno", code="CARD_REFUND")]
    eb.set_balance(R, "50.00")
    report = bank_sync.sync("revolut", first=True)
    assert report["ok"] and report["new"] == 1
    assert by_ref("dev")["date"] == days_ago(1)                       # nada en el futuro
    assert repo.refunds_total(hoy - timedelta(days=5), hoy) == 3000   # y cuenta en lo que va de mes
    assert bank_sync.sync("revolut")["dates_fixed"] == 0              # mientras no llegue el día, se queda
    # Cuatro días después el día de valor ya ha pasado: al releerla pasa a ese día.
    real = bank_sync._now
    monkeypatch.setattr(bank_sync, "_now", lambda: real() + timedelta(days=4))
    report = bank_sync.sync("revolut")
    assert report["ok"] and report["dates_fixed"] == 1 and by_ref("dev")["date"] == llega
    assert bank_sync.sync("revolut")["dates_fixed"] == 0


def test_tras_el_boton_de_leer_todo_el_informe_da_una_sola_cifra(eb):
    from app import bank_sync
    from app.main import app
    link_rev()
    eb.transactions[R] = [
        btx("vieja", "40.00", days_ago(200), days_ago(197), name="Tienda Uno", code="CARD_REFUND"),
        btx("nomina", "900.00", days_ago(150), days_ago(149), name="Empresa Inventada SL", code="TRANSFER"),
        btx("cerca", "15.00", days_ago(5), days_ago(3), name="Tienda Uno", code="CARD_REFUND")]
    eb.set_balance(R, "100.00")
    assert bank_sync.sync("revolut", first=True)["ok"]
    for ref, day in (("vieja", days_ago(200)), ("nomina", days_ago(150)), ("cerca", days_ago(5))):
        as_old_rule(f"eb:hashrevolut00000:{ref}", day)
    forget_dates("revolut")
    assert bank_sync.sync("revolut")["dates_fixed"] == 1              # el planificador: solo lo reciente
    with TestClient(app) as web:
        r = web.post("/banco/sincronizar/revolut", data={"todo": "1"}, follow_redirects=False)
        assert r.status_code == 303
        report = bank_sync.last_report("revolut")
        assert report["redate"] and report["dates_fixed"] == 2
        page = web.get("/banco/informe/revolut").text
        assert "3 movimientos han cambiado de día" in page            # el total, una vez
        assert "de dinero que te llegó ha" not in page                # sin la otra frase con otra cifra
        assert "cada reembolso o ingreso" in page
    # Después, las sincronizaciones normales no engordan esa cifra.
    assert bank_sync.dates_state("revolut")["fixed"] == 3 and bank_sync.dates_state("revolut")["done"]


def test_una_cuenta_sin_moneda_declarada_se_puede_usar():
    """Boursobank manda «XXX» como moneda de la cuenta: no es «otra moneda», es «no lo digo»."""
    from app import bank_sync

    assert bank_sync.euro_account("XXX") and bank_sync.euro_account("") and bank_sync.euro_account(None)
    assert bank_sync.euro_account("eur")
    assert not bank_sync.euro_account("USD")
