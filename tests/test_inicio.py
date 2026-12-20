"""Inicio: la pantalla principal con datos de ejemplo, vacía y a medio llenar."""
import re
from datetime import date

from fastapi.testclient import TestClient

from app import repo
from app.routes import inicio as mod
from app.web import eur


def _cliente():
    from app.main import app
    return TestClient(app)


def test_inicio_con_datos(client):
    r = client.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'id="view"' in html and 'data-tab="inicio"' in html
    # el ahorro total es la cifra protagonista y lleva a /ahorro
    assert eur(repo.savings_total()) in html
    assert 'href="/ahorro" class="inicio-hero"' in html
    assert "data-countup" in html
    # las tres cuentas enlazan a sus movimientos
    for key in ("revolut", "swile", "boursobank"):
        assert f'href="/movimientos?cuenta={key}"' in html
    assert "Colchón real" in html and eur(repo.colchon_real()["colchon_cents"]) in html
    assert eur(repo.spend_by_account().get("revolut", 0)) in html
    # acciones rápidas
    assert re.search(r'href="/movimientos/nuevo\?tipo=gasto" data-sheet', html)
    assert 'href="/ahorro/retirada/nueva" data-sheet' in html
    assert 'href="/categorias"' in html
    # secciones
    assert "Reparto del mes" in html and "Revolut semanal" in html
    assert 'href="/suscripciones"' in html and 'href="/aplazados"' in html
    assert "Empieza por tus saldos" not in html


def test_ultimos_movimientos_arriba_y_en_hoja(client):
    html = client.get("/").text
    recientes = repo.transactions(limit=mod.RECIENTES)
    assert recientes
    for t in recientes:
        assert f'data-sheet="/movimientos/{t["id"]}"' in html
    assert html.count('data-sheet="/movimientos/') == len(recientes)
    assert 'href="/movimientos" class="text-link' in html
    # los movimientos van antes que el reparto y que los cargos
    assert html.index("Últimos movimientos") < html.index("Reparto del mes") < html.index("Cargos pendientes este mes")
    assert html.index("inicio-tiles\"") < html.index("Últimos movimientos")


def test_te_deben_solo_si_hay_reembolsos_pendientes(client):
    pendiente = repo.pending_refunds_cents()
    html = client.get("/").text
    assert ("Te deben" in html) == (pendiente > 0)
    repo.add_withdrawal("lep", 12345, "Dentista", expects_refund=True, refund_expected_cents=12345)
    html = client.get("/").text
    assert f"Te deben {eur(pendiente + 12345)}" in html


def test_inicio_vacio(empty_db):
    with _cliente() as c:
        r = c.get("/")
    assert r.status_code == 200
    html = r.text
    assert 'id="view"' in html
    assert "Empieza por tus saldos" in html
    assert 'data-sheet="/ajustes/saldos"' in html and 'href="/ajustes"' in html
    assert "inicio-hero\"" not in html and "Reparto del mes" not in html
    assert "/movimientos/nuevo?tipo=gasto" in html      # se puede empezar apuntando un gasto


def test_inicio_con_saldos_y_sin_movimientos(empty_db):
    repo.set_balance("lep", 500000)
    repo.set_balance("revolut", 4210)
    with _cliente() as c:
        r = c.get("/")
    assert r.status_code == 200
    html = r.text
    assert "Empieza por tus saldos" not in html
    assert "5.000,00 €" in html and "Aún no hay movimientos" in html
    assert "Sin aportar este mes" in html and "Te deben" not in html
    assert "No queda ningún cargo fijo" in html
    assert "0 de 4 hechos" in html


def test_un_solo_gasto_no_rompe(empty_db):
    repo.add_transaction("revolut", 1250, "Café con nombre larguísimo " * 6, kind="gasto", category="ocio")
    with _cliente() as c:
        r = c.get("/")
    assert r.status_code == 200
    assert "Gastado en" in r.text and "12,50 €" in r.text


def test_aviso_si_falta_un_tipo_de_cambio(client):
    from app import db
    with db.connect() as con:
        con.execute(
            "INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account,"
            " shared, platform, received_cents, refund_pct) VALUES ('Prueba rara', 9900, 'XXX', 'OT', ?,"
            " 'Boursobank', 0, NULL, 0, 0)", (repo.month_range()[1].day,))
    col = repo.colchon_real()
    r = client.get("/")
    assert r.status_code == 200
    if col["missing_fx"]:
        assert "Falta el cambio de" in r.text and "Prueba rara" in r.text
        assert "Sin cambio" in r.text


def test_saludo_y_sparkline():
    assert mod._saludo(8) == "Buenos días"
    assert mod._saludo(15) == "Buenas tardes"
    assert mod._saludo(23) == mod._saludo(2) == "Buenas noches"
    assert mod._sparkline([5]) is None
    plano = mod._sparkline([100, 100, 100])
    assert plano["line"].startswith("M0.0,18.0") and plano["end_top"] == 50.0
    sube = mod._sparkline([0, 50, 100])
    assert sube["end_top"] < 50 and sube["area"].endswith("Z")


def test_cargos_ordenados_por_fecha(demo_db):
    cargos, total, _ = mod._cargos(date.today())
    assert [c["day"] for c in cargos] == sorted(c["day"] for c in cargos)
    assert total == sum(c["cents"] or 0 for c in cargos)
    assert all(c["href"] in ("/suscripciones", "/aplazados") for c in cargos)
