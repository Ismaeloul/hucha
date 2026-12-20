"""Ahorro: pantalla, retiradas (alta, reembolso, edición, baja) y aportaciones."""
from datetime import date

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


GET_PAGES = ["/ahorro", "/ahorro/retirada/nueva", "/ahorro/aportacion/nueva"]


@pytest.mark.parametrize("url", GET_PAGES)
def test_pages_with_demo(client, url):
    r = client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


@pytest.mark.parametrize("url", GET_PAGES)
def test_pages_empty(empty_client, url):
    r = empty_client.get(url)
    assert r.status_code == 200
    assert 'id="view"' in r.text


def test_main_screen_demo(client):
    html = client.get("/ahorro").text
    assert "Total ahorrado" in html
    assert "LEP" in html and "Livret A" in html
    assert "ahorro-line" in html                    # gráfico de evolución
    assert "Gafas nuevas" in html and "Dentista" in html
    assert "Te deben" in html
    assert repo.withdrawals()[0]["id"]
    for w in repo.withdrawals():
        r = client.get(f"/ahorro/retirada/{w['id']}")
        assert r.status_code == 200
        assert client.get(f"/ahorro/retirada/{w['id']}/editar").status_code == 200


def test_main_screen_empty(empty_client):
    html = empty_client.get("/ahorro").text
    assert "Tu hucha está esperando" in html
    assert "Ninguna retirada" in html
    assert "Te deben" not in html


def test_withdrawal_flow(empty_client):
    c = empty_client
    repo.set_balance("lep", 500000)
    r = _post(c, "/ahorro/retirada/nueva", {"amount": "120,00", "reason": "Dentista", "account": "lep",
                                             "date": date.today().isoformat(), "expects": "1",
                                             "expected": "", "token": "t1"})
    assert r.status_code == 303 and "toast=" in r.headers["location"]
    wds = repo.withdrawals()
    assert len(wds) == 1
    w = wds[0]
    assert w["amount_cents"] == 12000 and w["refund_expected_cents"] == 12000 and w["status"] == "pendiente"
    assert repo.account("lep")["balance_cents"] == 500000 - 12000
    assert repo.pending_refunds_cents() == 12000

    # el mismo envío repetido no duplica
    r = _post(c, "/ahorro/retirada/nueva", {"amount": "120,00", "reason": "Dentista", "account": "lep",
                                             "expects": "1", "token": "t1"})
    assert r.status_code == 303
    assert len(repo.withdrawals()) == 1

    html = c.get("/ahorro").text
    assert "Te deben" in html and "120,00" in html

    # reembolso parcial y luego el resto (acumulativo)
    assert _post(c, f"/ahorro/retirada/{w['id']}/reembolso", {"amount": "80", "date": ""}).status_code == 303
    assert repo.withdrawal(w["id"])["status"] == "parcial"
    assert _post(c, f"/ahorro/retirada/{w['id']}/reembolso", {"amount": "40,00"}).status_code == 303
    w2 = repo.withdrawal(w["id"])
    assert w2["status"] == "reembolsado" and w2["refund_received_cents"] == 12000
    assert repo.pending_refunds_cents() == 0

    # edición
    r = _post(c, f"/ahorro/retirada/{w['id']}/editar", {"amount": "150", "reason": "Dentista y revisión",
                                                         "date": date.today().isoformat(), "expects": "1",
                                                         "expected": "150"})
    assert r.status_code == 303
    w3 = repo.withdrawal(w["id"])
    assert w3["amount_cents"] == 15000 and w3["reason"] == "Dentista y revisión"
    assert w3["status"] == "parcial"
    # no se puede quitar el reembolso si ya te han devuelto algo
    r = _post(c, f"/ahorro/retirada/{w['id']}/editar", {"amount": "150", "reason": "X", "expects": ""})
    assert r.status_code == 422

    # baja
    assert _post(c, f"/ahorro/retirada/{w['id']}/eliminar", {}).status_code == 303
    assert repo.withdrawals() == []
    assert repo.account("lep")["balance_cents"] == 500000
    assert c.get(f"/ahorro/retirada/{w['id']}").status_code == 404


def test_withdrawal_without_refund(empty_client):
    r = _post(empty_client, "/ahorro/retirada/nueva", {"amount": "30", "reason": "Médico",
                                                       "account": "livret_a", "expected": "99"})
    assert r.status_code == 303
    w = repo.withdrawals()[0]
    assert w["status"] == "sin_reembolso" and w["refund_expected_cents"] == 0
    assert w["account_key"] == "livret_a"
    assert "Sin reembolso" in empty_client.get("/ahorro").text


@pytest.mark.parametrize("data", [
    {"amount": "", "reason": "Dentista"},
    {"amount": "abc", "reason": "Dentista"},
    {"amount": "1" * 400, "reason": "Dentista"},
    {"amount": "0", "reason": "Dentista"},
    {"amount": "10", "reason": ""},
    {"amount": "10", "reason": "x", "account": "revolut"},
    {"amount": "10", "reason": "x", "date": "3000-01-01"},
    {"amount": "10", "reason": "x", "date": "nope"},
    {"amount": "10", "reason": "x", "expects": "1", "expected": "zz"},
])
def test_withdrawal_validation(empty_client, data):
    r = _post(empty_client, "/ahorro/retirada/nueva", data)
    assert r.status_code == 422
    assert 'role="alert"' in r.text
    assert repo.withdrawals() == []


def test_refund_validation_and_missing(client):
    w = repo.withdrawals()[0]
    for amount in ("", "0", "x", "9" * 400):
        assert _post(client, f"/ahorro/retirada/{w['id']}/reembolso", {"amount": amount}).status_code == 422
    assert _post(client, "/ahorro/retirada/999999/reembolso", {"amount": "10"}).status_code == 404
    assert client.get("/ahorro/retirada/999999").status_code == 404
    assert client.get("/ahorro/retirada/0").status_code == 422
    assert client.get(f"/ahorro/retirada/{2**63}").status_code == 422
    assert _post(client, "/ahorro/retirada/999999/eliminar", {}).status_code == 303


def test_contribution(empty_client):
    c = empty_client
    r = _post(c, "/ahorro/aportacion/nueva", {"amount": "700", "to": "livret_a",
                                              "date": date.today().isoformat(), "token": "a1"})
    assert r.status_code == 303
    assert repo.account("livret_a")["balance_cents"] == 70000
    assert repo.account("boursobank")["balance_cents"] == -70000
    assert _post(c, "/ahorro/aportacion/nueva", {"amount": "700", "to": "livret_a", "token": "a1"}).status_code == 303
    assert repo.account("livret_a")["balance_cents"] == 70000      # sin duplicar
    html = c.get("/ahorro").text
    assert "ahorro-line" in html
    for data in ({"amount": ""}, {"amount": "5", "to": "revolut"}, {"amount": "5", "date": "1900-01-01"}):
        assert _post(c, "/ahorro/aportacion/nueva", data).status_code == 422


def test_chart_geometry_flat_and_varied():
    from app.routes.ahorro import _chart
    flat = _chart([{"balance_cents": 0, "in_cents": 0, "out_cents": 0}] * 6)
    assert len(flat["points"]) == 6 and all(b["in_h"] == 0 for b in flat["bars"])
    varied = _chart([{"balance_cents": i * 1000, "in_cents": 900, "out_cents": 100 * i} for i in range(6)])
    ys = [p["y"] for p in varied["points"]]
    assert ys == sorted(ys, reverse=True)       # sube el saldo: la línea sube
    assert _chart([])["line"] == ""
