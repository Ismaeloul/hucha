from datetime import date, timedelta

from app import db, repo


def _plan(client, **kw):
    data = {"name": "Portátil", "provider": "Klarna", "total": "300", "count": "3",
            "first_date": (date.today() - timedelta(days=40)).isoformat(), "account": "Revolut", "already_paid": "0"}
    r = client.post("/aplazados/nuevo", data=data | kw, follow_redirects=False)
    assert r.status_code == 303
    name = kw.get("name", data["name"])
    return next(p for p in repo.load_plans() if p["name"] == name)


def test_list_demo(client):
    r = client.get("/aplazados")
    assert r.status_code == 200 and 'id="view"' in r.text and "Te queda por pagar" in r.text


def test_list_empty(empty_db):
    from fastapi.testclient import TestClient
    from app.main import app
    r = TestClient(app).get("/aplazados")
    assert r.status_code == 200 and "Sin compras a plazos" in r.text


def test_overdue_flag_and_progress(client):
    plan = _plan(client)
    html = client.get("/aplazados").text
    assert "Vencida, sin marcar" in html and "cuotas vencidas sin marcar" in html
    assert 'role="progressbar"' in html


def test_toggle_and_edit_sheet(client):
    plan = _plan(client)
    assert client.get(f"/aplazados/{plan['id']}/editar").status_code == 200
    bad = client.post(f"/aplazados/{plan['id']}/editar", data={"name": " ", "account": "Revolut"})
    assert bad.status_code == 422 and 'role="alert"' in bad.text
    bad = client.post(f"/aplazados/{plan['id']}/editar", data={"name": "X", "account": "Nada"})
    assert bad.status_code == 422
    ok = client.post(f"/aplazados/{plan['id']}/editar", follow_redirects=False,
                     data={"name": "Móvil", "provider": "Alma", "account": "Boursobank"})
    assert ok.status_code == 303 and "toast=" in ok.headers["location"]
    with db.connect() as con:
        row = con.execute("SELECT * FROM deferred_plans WHERE id = ?", (plan["id"],)).fetchone()
    assert (row["name"], row["provider"], row["account"]) == ("Móvil", "Alma", "Boursobank")


def test_edit_demo_plan_becomes_real(client):
    with db.connect() as con:
        row = con.execute("SELECT id, name FROM deferred_plans WHERE is_demo = 1 LIMIT 1").fetchone()
    assert row is not None
    client.post(f"/aplazados/{row['id']}/editar", data={"name": row["name"], "provider": "Klarna", "account": "Revolut"})
    with db.connect() as con:
        assert con.execute("SELECT is_demo FROM deferred_plans WHERE id = ?", (row["id"],)).fetchone()[0] == 0


def test_edit_missing_is_404(client):
    assert client.get("/aplazados/999999/editar").status_code == 404
    assert client.post("/aplazados/999999/editar", data={"name": "x", "account": "Revolut"}).status_code == 404
