"""Dentro de un día, lo del banco sale en el orden del banco (lo más reciente arriba)."""
from app import db, repo


def _add(con, day, name, ext=None, order=None, pending=0):
    acc = con.execute("SELECT id FROM accounts WHERE key = 'revolut'").fetchone()["id"]
    return con.execute(
        "INSERT INTO transactions (account_id, date, description, amount_cents, kind, external_id, is_demo,"
        " pending, day_order) VALUES (?,?,?,?,?,?,0,?,?)", (acc, day, name, -100, "gasto", ext, pending, order)).lastrowid


def test_lo_mas_reciente_del_banco_va_arriba_y_lo_apuntado_a_mano_primero(client):
    with db.connect() as con:
        con.execute("DELETE FROM transactions")
        # El banco da la lista de nuevo a viejo y así se guardó: el más nuevo tiene el id más bajo.
        _add(con, "2026-03-10", "tercero", "eb:a:3", 3)
        _add(con, "2026-03-10", "segundo", "eb:a:2", 2)
        _add(con, "2026-03-10", "primero", "eb:a:1", 1)
        _add(con, "2026-03-10", "a mano")
        _add(con, "2026-03-11", "otro dia", "eb:a:9", 1)
    names = [t["description"] for t in repo.transactions()]
    assert names == ["otro dia", "a mano", "tercero", "segundo", "primero"]


def test_las_filas_antiguas_reciben_un_orden_al_crear_la_columna(client):
    with db.connect() as con:
        con.execute("DELETE FROM transactions")
        new = _add(con, "2026-03-10", "nuevo", "eb:a:1")
        old = _add(con, "2026-03-10", "viejo", "eb:a:2")
        pend = _add(con, "2026-03-10", "pendiente", "ebp:a:3", pending=1)
        hand = _add(con, "2026-03-10", "a mano")
        con.execute("ALTER TABLE transactions DROP COLUMN day_order")
        db._migrate(con)
        got = {r["id"]: r["day_order"] for r in con.execute("SELECT id, day_order FROM transactions")}
    assert got == {new: -new, old: -old, pend: pend, hand: None}
    assert [t["description"] for t in repo.transactions()] == ["a mano", "pendiente", "nuevo", "viejo"]
