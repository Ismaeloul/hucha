"""Movimientos: lista con filtros, alta, detalle, edición, recategorizar y baja."""
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import repo


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _post(client, url, data):
    return client.post(url, data=data, follow_redirects=False)


LIST_URLS = [
    "/movimientos", "/movimientos?cuenta=revolut", "/movimientos?cuenta=swile",
    "/movimientos?cuenta=boursobank", "/movimientos?cuenta=ahorro",
    "/movimientos?categoria=comida", "/movimientos?categoria=sin_categoria", "/movimientos?tipo=traspaso",
    "/movimientos?q=optica", "/movimientos?q=zzzz", "/movimientos?cuenta=revolut&categoria=comida&tipo=gasto&q=a",
    "/movimientos?cuenta=nada&categoria=nada&tipo=nada", "/movimientos?n=abc", "/movimientos?n=99999999999999999999",
    "/movimientos?q=%25_", "/movimientos/nuevo", "/movimientos/nuevo?cuenta=revolut&tipo=traspaso",
    "/movimientos/nuevo?cuenta=swile&tipo=gasto", "/movimientos/nuevo?cuenta=x&tipo=y",
]


@pytest.mark.parametrize("url", LIST_URLS)
def test_pages_demo(client, url):
    r = client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


@pytest.mark.parametrize("url", LIST_URLS)
def test_pages_empty(empty_client, url):
    r = empty_client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


def test_empty_state(empty_client):
    r = empty_client.get("/movimientos")
    assert "Aún no hay movimientos" in r.text
    r = empty_client.get("/movimientos?cuenta=revolut")
    assert "Tienes en Revolut" in r.text
    assert "Aún no hay movimientos" in r.text
    repo.add_transaction("swile", 500, "Pokawa", category="comida")
    r = empty_client.get("/movimientos?cuenta=revolut")
    assert "Nada en Revolut todavía" in r.text


def test_no_results_state(client):
    r = client.get("/movimientos?q=zzzzqqq")
    assert "Nada con estos filtros" in r.text
    assert "Quitar filtros" in r.text


def test_detail_every_demo_row(client):
    for t in repo.transactions():
        assert client.get(f"/movimientos/{t['id']}").status_code == 200


def test_detail_missing_and_bad_ids(client):
    assert client.get("/movimientos/999999").status_code == 404
    assert client.get("/movimientos/0").status_code == 422
    assert client.get("/movimientos/99999999999999999999999").status_code in (404, 422)


def test_revolut_header(client):
    rev = repo.account("revolut")
    r = client.get("/movimientos?cuenta=revolut")
    assert "Tienes en Revolut" in r.text
    assert "Has gastado este mes" in r.text
    from app.web import eur
    assert eur(rev["balance_cents"]) in r.text
    assert eur(repo.spend_total(account="revolut")) in r.text


def test_transfers_muted_and_not_spend(empty_client):
    repo.add_transfer("boursobank", "revolut", 4500, description="Semana Revolut")
    r = empty_client.get("/movimientos")
    assert "No cuenta como gasto" in r.text
    assert "Gastado en" in r.text
    assert "0,00 €" in r.text
    r = empty_client.get("/movimientos?cuenta=revolut")
    assert "+45,00 €" in r.text
    r = empty_client.get("/movimientos?cuenta=boursobank")
    assert "-45,00 €" in r.text


def test_filters_combine(empty_client):
    repo.add_transaction("revolut", 1200, "Óptica Krys", category="salud")
    repo.add_transaction("revolut", 800, "Mercadona", category="comida")
    repo.add_transaction("swile", 900, "Pokawa", category="comida")
    text = empty_client.get("/movimientos?cuenta=revolut&categoria=comida").text
    assert "Mercadona" in text and "Pokawa" not in text and "Óptica" not in text
    text = empty_client.get("/movimientos?q=optica").text
    assert "Óptica Krys" in text and "Mercadona" not in text
    text = empty_client.get("/movimientos?tipo=ingreso").text
    assert "Nada con estos filtros" in text


def test_ahorro_filter_merges_both_accounts(empty_client):
    repo.add_transfer("boursobank", "lep", 50000, description="Ahorro LEP")
    repo.add_transfer("boursobank", "livret_a", 40000, description="Ahorro Livret")
    repo.add_transfer("lep", "livret_a", 1000, description="Entre ahorros")
    text = empty_client.get("/movimientos?cuenta=ahorro").text
    assert "Ahorro LEP" in text and "Ahorro Livret" in text
    assert text.count("Entre ahorros") == 1


def test_pagination(empty_client):
    for i in range(45):
        repo.add_transaction("revolut", 100 + i, f"Compra {i:02d}", when=date.today() - timedelta(days=i % 20))
    r = empty_client.get("/movimientos")
    assert "Ver más movimientos" in r.text
    assert r.text.count('href="/movimientos/') - r.text.count('href="/movimientos/nuevo') <= 41
    r = empty_client.get("/movimientos?n=80")
    assert "Ver más movimientos" not in r.text


def test_create_gasto(empty_client):
    r = _post(empty_client, "/movimientos/nuevo", {
        "tipo": "gasto", "amount": "12,50", "description": "Mercadona", "account": "revolut",
        "category": "comida", "date": date.today().isoformat(), "note": "", "token": "abc123"})
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    t = repo.transactions()[0]
    assert t["amount_cents"] == -1250 and t["category_key"] == "comida" and t["account_key"] == "revolut"
    assert repo.account("revolut")["balance_cents"] == -1250
    # doble envío con el mismo token: no se duplica
    r = _post(empty_client, "/movimientos/nuevo", {
        "tipo": "gasto", "amount": "12,50", "description": "Mercadona", "account": "revolut",
        "category": "comida", "token": "abc123"})
    assert r.status_code == 303
    assert repo.count_transactions() == 1


def test_create_traspaso_and_ingreso(empty_client):
    r = _post(empty_client, "/movimientos/nuevo", {"tipo": "traspaso", "amount": "45", "account": "boursobank",
                                                   "destino": "revolut", "category": "comida"})
    assert r.status_code == 303
    t = repo.transactions()[0]
    assert t["is_transfer"] and t["counterpart_key"] == "revolut" and t["category_key"] is None
    assert repo.spend_total() == 0
    r = _post(empty_client, "/movimientos/nuevo", {"tipo": "ingreso", "amount": "1.800,00", "account": "boursobank",
                                                   "category": "comida"})
    assert r.status_code == 303
    t = repo.transactions(kind="ingreso")[0]
    assert t["amount_cents"] == 180000 and t["category_key"] is None


@pytest.mark.parametrize("data", [
    {"tipo": "gasto", "amount": "", "account": "revolut"},
    {"tipo": "gasto", "amount": "abc", "account": "revolut"},
    {"tipo": "gasto", "amount": "0", "account": "revolut"},
    {"tipo": "gasto", "amount": "1" * 400, "account": "revolut"},
    {"tipo": "gasto", "amount": "5", "account": "nada"},
    {"tipo": "gasto", "amount": "5", "account": "revolut", "category": "inventada"},
    {"tipo": "raro", "amount": "5", "account": "revolut"},
    {"tipo": "traspaso", "amount": "5", "account": "revolut", "destino": "revolut"},
    {"tipo": "traspaso", "amount": "5", "account": "revolut", "destino": ""},
    {"tipo": "gasto", "amount": "5", "account": "revolut", "date": "1900-01-01"},
    {"tipo": "gasto", "amount": "5", "account": "revolut", "date": "mañana"},
    {"tipo": "gasto", "amount": "5", "account": "revolut", "description": "x" * 300},
])
def test_create_invalid(empty_client, data):
    r = _post(empty_client, "/movimientos/nuevo", data)
    assert r.status_code == 422
    assert 'role="alert"' in r.text
    assert repo.count_transactions() == 0


def test_edit_and_recategorise_and_delete(empty_client):
    tx = repo.add_transaction("revolut", 2000, "Zara", category="ropa")
    r = _post(empty_client, f"/movimientos/{tx}", {
        "tipo": "gasto", "amount": "25,00", "description": "Zara rebajas", "account": "swile",
        "category": "comida", "date": date.today().isoformat(), "note": "regalo"})
    assert r.status_code == 303
    t = repo.transaction(tx)
    assert t["amount_cents"] == -2500 and t["account_key"] == "swile" and t["note"] == "regalo"
    assert repo.account("revolut")["balance_cents"] == 0 and repo.account("swile")["balance_cents"] == -2500

    r = _post(empty_client, f"/movimientos/{tx}/categoria", {"category": "ocio"})
    assert r.status_code == 303 and repo.transaction(tx)["category_key"] == "ocio"
    r = _post(empty_client, f"/movimientos/{tx}/categoria", {"category": ""})
    assert r.status_code == 303 and repo.transaction(tx)["category_key"] is None
    assert _post(empty_client, f"/movimientos/{tx}/categoria", {"category": "inventada"}).status_code == 422
    assert empty_client.get(f"/movimientos/{tx}/categoria").status_code == 200

    assert _post(empty_client, f"/movimientos/{tx}", {"tipo": "gasto", "amount": "x", "account": "swile"}).status_code == 422

    r = _post(empty_client, f"/movimientos/{tx}/eliminar", {})
    assert r.status_code == 303 and repo.transaction(tx) is None
    assert repo.account("swile")["balance_cents"] == 0
    r = _post(empty_client, f"/movimientos/{tx}/eliminar", {})
    assert r.status_code == 303
    assert _post(empty_client, f"/movimientos/{tx}", {"tipo": "gasto", "amount": "1", "account": "swile"}).status_code == 404


def test_recategorise_transfer_rejected(empty_client):
    tx = repo.add_transfer("boursobank", "revolut", 4500)
    assert _post(empty_client, f"/movimientos/{tx}/categoria", {"category": "ocio"}).status_code == 422


def test_withdrawal_rows(empty_client):
    wd = repo.add_withdrawal("lep", 12000, "Dentista", expects_refund=True, refund_expected_cents=12000)
    repo.register_withdrawal_refund(wd, 5000)
    transfer = next(t for t in repo.transactions() if t["withdrawal_link"] == "retirada")
    refund = next(t for t in repo.transactions() if t["withdrawal_link"] == "reembolso")

    r = empty_client.get(f"/movimientos/{transfer['id']}")
    assert r.status_code == 200
    assert f"/ahorro/retirada/{wd}" in r.text and "Dentista" in r.text

    # cambiar el tipo o la cuenta de origen no se puede (los campos bloqueados se ignoran)
    r = _post(empty_client, f"/movimientos/{transfer['id']}", {
        "tipo": "gasto", "amount": "130", "account": "revolut", "destino": "boursobank",
        "date": transfer["date"]})
    assert r.status_code == 303
    t = repo.transaction(transfer["id"])
    assert t["kind"] == "traspaso" and t["account_key"] == "lep" and t["amount_cents"] == -13000
    assert repo.withdrawal(wd)["amount_cents"] == 13000

    # el reembolso: cambiar el importe actualiza lo recibido
    r = _post(empty_client, f"/movimientos/{refund['id']}", {
        "tipo": "reembolso", "amount": "60", "account": refund["account_key"], "date": refund["date"]})
    assert r.status_code == 303
    assert repo.withdrawal(wd)["refund_received_cents"] == 6000

    # borrar el traspaso borra la retirada
    r = _post(empty_client, f"/movimientos/{transfer['id']}/eliminar", {})
    assert r.status_code == 303 and repo.withdrawal(wd) is None


def test_list_html_shape(client):
    text = client.get("/movimientos").text
    assert 'data-sheet="/movimientos/' in text
    assert re.search(r'href="/movimientos\?cuenta=revolut"', text)
    assert 'data-autosubmit' in text


# ───────────────────────── categorización (reglas, aprendizaje y Claude simulado) ─────────────────────────
from urllib.parse import unquote_plus  # noqa: E402

from app import db  # noqa: E402
from tests.claude_fake import KEY, categorize_reply, fake_claude, set_key  # noqa: E402,F401


def _toast(r):
    return unquote_plus(r.headers["location"])


def _source(tx):
    return repo.transaction(tx)["category_source"]


def test_aviso_sin_categoria_y_boton(empty_client, fake_claude):
    assert "sin categoría</span>" not in empty_client.get("/movimientos").text
    a = repo.add_transaction("revolut", 500, "CARTE 01/12 LIDL PARIS")
    b = repo.add_transaction("revolut", 700, "Tienda Pepe")
    page = empty_client.get("/movimientos").text
    assert "2 gastos sin categoría" in page and 'action="/movimientos/categorizar"' in page
    r = _post(empty_client, "/movimientos/categorizar", {})
    assert r.status_code == 303
    msg = _toast(r)
    assert "1 por reglas, 1 sin categoría." in msg and "Claude no se ha usado: no hay clave" in msg
    assert "kind=aviso" in r.headers["location"]
    assert repo.transaction(a)["category_key"] == "comida" and _source(a) == "regla"
    assert repo.transaction(b)["category_key"] is None
    assert fake_claude.calls == []
    assert "1 gasto sin categoría" in empty_client.get("/movimientos").text


def test_boton_con_claude(empty_client, fake_claude):
    set_key()
    tx = repo.add_transaction("revolut", 700, "Tienda Pepe")
    fake_claude.replies = [categorize_reply({"tienda pepe": "hogar"})]
    r = _post(empty_client, "/movimientos/categorizar", {})
    assert "1 con Claude, ninguno sin categoría." in _toast(r)
    assert repo.transaction(tx)["category_key"] == "hogar" and _source(tx) == "claude"
    detail = empty_client.get(f"/movimientos/{tx}").text
    assert "Sugerida por Claude" in detail and KEY not in detail


def test_boton_claude_falla(empty_client, fake_claude):
    from tests.claude_fake import status_error
    set_key()
    repo.add_transaction("revolut", 700, "Tienda Pepe")
    fake_claude.replies = [status_error("AuthenticationError", 401)]
    r = _post(empty_client, "/movimientos/categorizar", {})
    assert r.status_code == 303
    msg = _toast(r)
    assert "Claude no ha funcionado" in msg and "clave no es válida" in msg and "detalle interno" not in msg


def test_aprender_desde_la_hoja(empty_client):
    a = repo.add_transaction("revolut", 500, "CARTE 01/12 TIENDA PEPE")
    b = repo.add_transaction("revolut", 600, "CARTE 03/12 TIENDA PEPE PARIS")
    c = repo.add_transaction("revolut", 800, "Tienda Pepe", category="ocio")
    _post(empty_client, f"/movimientos/{c}", {"tipo": "gasto", "amount": "8,00", "description": "Tienda Pepe",
                                               "account": "revolut", "category": "salud",
                                               "date": date.today().isoformat()})
    assert _source(c) == "manual"                           # cambiada en el formulario de edición
    with db.connect() as con:
        con.execute("DELETE FROM category_rules")
    r = _post(empty_client, f"/movimientos/{a}/categoria", {"category": "hogar"})
    assert "Ahora en Hogar. También 1 gasto más del mismo comercio" in _toast(r)
    assert _source(a) == "manual" and repo.transaction(b)["category_key"] == "hogar" and _source(b) == "regla"
    assert repo.transaction(c)["category_key"] == "salud"   # la manual no se toca
    detail = empty_client.get(f"/movimientos/{a}").text
    assert "Puesta por ti" in detail
    assert "Por una regla" in empty_client.get(f"/movimientos/{b}").text
    # «Sin categoría» a mano: se respeta y no vuelve a categorizarse
    _post(empty_client, f"/movimientos/{b}/categoria", {"category": ""})
    assert repo.transaction(b)["category_key"] is None and _source(b) == "manual"
    _post(empty_client, "/movimientos/categorizar", {})
    assert repo.transaction(b)["category_key"] is None


def test_alta_con_categoria_es_manual(empty_client):
    _post(empty_client, "/movimientos/nuevo", {"tipo": "gasto", "amount": "3,00", "description": "Lidl",
                                               "account": "revolut", "category": "ocio", "token": "abc123"})
    _post(empty_client, "/movimientos/nuevo", {"tipo": "gasto", "amount": "4,00", "description": "Lidl",
                                               "account": "revolut", "category": "", "token": "def456"})
    rows = {t["amount_cents"]: t for t in repo.transactions()}
    assert rows[-300]["category_source"] == "manual"
    assert rows[-400]["category_source"] is None
    _post(empty_client, "/movimientos/categorizar", {})
    rows = {t["amount_cents"]: t for t in repo.transactions()}
    assert rows[-300]["category_key"] == "ocio" and rows[-400]["category_key"] == "comida"


def test_detalle_banco_pendiente(empty_client):
    tx = repo.add_transaction("revolut", 500, "Lidl")
    with db.connect() as con:
        con.execute("UPDATE transactions SET raw_description = 'CARTE 01/12 LIDL 1234 PARIS', pending = 1"
                    " WHERE id = ?", (tx,))
    page = empty_client.get(f"/movimientos/{tx}").text
    assert "Texto del banco" in page and "CARTE 01/12 LIDL 1234 PARIS" in page and "Pendiente" in page
    plain = repo.add_transaction("revolut", 500, "Otra")
    page = empty_client.get(f"/movimientos/{plain}").text
    assert "Texto del banco" not in page and ">Pendiente<" not in page
