"""Botón «No contar en mis totales» de la hoja de un movimiento (repo.set_counted). Datos inventados."""
import pytest

from tests.test_banco_fake import eb, web  # noqa: F401


def _saldos():
    from app import db
    with db.connect() as con:
        return con.execute("SELECT key, balance_cents FROM accounts ORDER BY id").fetchall()


def test_no_contar_y_volver_a_contar_no_tocan_saldos(eb, web):
    from app import repo
    ing = repo.add_transaction(account="boursobank", kind="ingreso", amount_cents=200000, description="Fianza de Hugo")
    gas = repo.add_transaction(account="boursobank", kind="gasto", amount_cents=50000, description="Fianza del piso",
                               category="otros")
    antes = [tuple(r) for r in _saldos()]
    base = repo.spend_breakdown() if hasattr(repo, "spend_breakdown") else None

    r = web.get(f"/movimientos/{ing}")
    assert "data-no-contar" in r.text and "No contar en mis totales" in r.text
    r = web.post(f"/movimientos/{ing}/contar", data={"contar": "0"}, follow_redirects=False)
    assert r.status_code in (302, 303)
    web.post(f"/movimientos/{gas}/contar", data={"contar": "0"}, follow_redirects=False)
    t_ing, t_gas = repo.transaction(ing), repo.transaction(gas)
    assert (t_ing["kind"], t_ing["amount_cents"], t_ing["counterpart_key"]) == ("traspaso", 200000, None)
    assert (t_gas["kind"], t_gas["amount_cents"], t_gas["category_key"]) == ("traspaso", -50000, None)
    assert [tuple(r) for r in _saldos()] == antes

    r = web.get(f"/movimientos/{ing}")
    assert "data-contar" in r.text and "Contar como ingreso" in r.text
    web.post(f"/movimientos/{ing}/contar", data={"contar": "1"}, follow_redirects=False)
    web.post(f"/movimientos/{gas}/contar", data={"contar": "1"}, follow_redirects=False)
    assert repo.transaction(ing)["kind"] == "ingreso" and repo.transaction(gas)["kind"] == "gasto"
    assert repo.transaction(gas)["amount_cents"] == -50000
    assert [tuple(r) for r in _saldos()] == antes


def test_un_traspaso_entre_dos_cuentas_no_se_convierte(eb, web):
    from app import repo
    tr = repo.add_transfer("boursobank", "revolut", 4500)
    with pytest.raises(ValueError):
        repo.set_counted(tr, True)
    with pytest.raises(ValueError):
        repo.set_counted(tr, False)
    r = web.get(f"/movimientos/{tr}")
    assert "data-no-contar" not in r.text and "data-contar" not in r.text
    assert web.post(f"/movimientos/{tr}/contar", data={"contar": "1"}, follow_redirects=False).status_code == 422
