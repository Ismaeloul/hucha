from app import repo


def test_categorias_demo(client):
    r = client.get("/categorias")
    assert r.status_code == 200 and 'id="view"' in r.text
    assert client.get("/categorias?mes=basura").status_code == 200
    assert client.get("/categorias?mes=2099-01").status_code == 200
    assert client.get("/categorias?mes=1900-01").status_code == 200


def test_categorias_vacia(empty_db):
    from fastapi.testclient import TestClient
    from app.main import app
    with TestClient(app) as c:
        assert c.get("/categorias").status_code == 200
        assert c.get("/categorias/comida").status_code == 200
        assert c.get("/categorias/sin_categoria").status_code == 200


def test_hoja_y_limite(client):
    assert client.get("/categorias/comida").status_code == 200
    assert client.get("/categorias/noexiste").status_code == 404
    r = client.post("/categorias/comida/limite", data={"limit": "123,45"}, follow_redirects=False)
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    assert repo.category("comida")["monthly_limit_cents"] == 12345
    assert "Quitar límite" in client.get("/categorias/comida").text
    assert client.post("/categorias/comida/limite", data={"limit": "abc"}).status_code == 422
    assert client.post("/categorias/comida/limite", data={"limit": "0"}).status_code == 422
    assert client.post("/categorias/comida/limite", data={"limit": "1" * 400}).status_code == 422
    r = client.post("/categorias/comida/limite", data={"quitar": "1"}, follow_redirects=False)
    assert r.status_code == 303 and repo.category("comida")["monthly_limit_cents"] is None
    assert client.post("/categorias/noexiste/limite", data={"limit": "5"}).status_code == 404


# ───────────────────────── reglas de categorías ─────────────────────────

def test_reglas_pagina_y_borrar(client):
    from app import categorizer
    r = client.get("/ajustes/reglas")
    assert r.status_code == 200 and 'id="view"' in r.text and "Aún no hay reglas" in r.text
    tx = repo.add_transaction("revolut", 500, "Tienda Pepe")
    categorizer.learn(tx, "hogar")
    page = client.get("/ajustes/reglas").text
    assert "tienda pepe" in page and "Hogar" in page and "Aprendida de ti" in page
    rid = categorizer.rules()[0]["id"]
    r = client.post(f"/ajustes/reglas/{rid}/eliminar", follow_redirects=False)
    assert r.status_code == 303 and r.headers["location"].startswith("/ajustes/reglas") and "toast=" in r.headers["location"]
    assert categorizer.rules() == []
    r = client.post(f"/ajustes/reglas/{rid}/eliminar", follow_redirects=False)
    assert r.status_code == 303 and "kind=aviso" in r.headers["location"]
    assert client.post("/ajustes/reglas/0/eliminar").status_code == 422
    assert client.post("/ajustes/reglas/abc/eliminar").status_code == 422
    assert client.post("/ajustes/reglas/99999999999999999999999/eliminar").status_code in (404, 422)
