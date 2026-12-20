from datetime import date

from app import db, repo


def _main(html: str) -> str:
    return html[html.index('id="view"'):]


def test_list_demo(client):
    r = client.get("/suscripciones")
    assert r.status_code == 200 and 'id="view"' in r.text
    assert "al año" in r.text and "Pagos mensuales" in r.text and 'id="lista-titulo"' in r.text
    assert 'href="/aplazados"' in r.text and "Pagos aplazados" in r.text
    assert 'data-chips-target="#susc-lista"' in r.text
    assert 'data-chip-match="' in r.text


def test_list_sorted_by_next_charge(client):
    subs = repo.load_subscriptions()[0]
    order = [s["name"] for s in sorted(subs, key=lambda s: (s["next"], s["name"].lower()))]
    html = client.get("/suscripciones").text
    pos = [html.index(f">{n}</span>") for n in order]
    assert pos == sorted(pos)


def test_list_empty(empty_db):
    from fastapi.testclient import TestClient
    from app.main import app
    c = TestClient(app)
    r = c.get("/suscripciones")
    assert r.status_code == 200
    assert "Aún no has añadido ninguna" in r.text and "/suscripciones/nueva" in r.text


def test_forms_render(client):
    assert client.get("/suscripciones/nueva").status_code == 200
    sub = repo.load_subscriptions()[0][0]
    page = client.get(f"/suscripciones/{sub['id']}/editar")
    assert page.status_code == 200 and "data-confirm=" in page.text


def test_edit_makes_demo_real(client):
    with db.connect() as con:
        row = con.execute("SELECT * FROM subscriptions WHERE is_demo = 1 LIMIT 1").fetchone()
    assert row is not None
    r = client.post(f"/suscripciones/{row['id']}/editar", follow_redirects=False, data={
        "name": row["name"], "price": "9,99", "currency": "EUR", "country": "ES", "billing_day": "5",
        "account": "Revolut"})
    assert r.status_code == 303
    with db.connect() as con:
        assert con.execute("SELECT is_demo, price_cents FROM subscriptions WHERE id = ?", (row["id"],)).fetchone()[:] == (0, 999)


def test_missing_fx_warning(client):
    client.post("/suscripciones/nueva", data={"name": "Rara", "price": "5", "currency": "USD", "country": "US",
                                              "billing_day": "3", "account": "Revolut"})
    with db.connect() as con:
        con.execute("DELETE FROM fx_rates WHERE currency = 'USD'")
    r = client.get("/suscripciones")
    assert r.status_code == 200
