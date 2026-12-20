"""Regresiones de la revisión: cifras coherentes entre pantallas, filtros, formularios y textos."""
import re
from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import assistant, repo
from app.web import eur


@pytest.fixture()
def empty_client(empty_db):
    from app.main import app
    with TestClient(app) as c:
        yield c


def _post(client, url, data):
    return client.post(url, data=data, follow_redirects=False)


def _token(client, url, name="token"):
    return re.search(rf'name="{name}" value="([^"]+)"', client.get(url).text).group(1)


# ───────── Movimientos: filtro por libreta ─────────

def test_ahorro_enlaza_a_un_filtro_que_existe(client):
    html = client.get("/ahorro").text
    for key in ("lep", "livret_a"):
        assert f'href="/movimientos?cuenta={key}"' in html
        r = client.get(f"/movimientos?cuenta={key}")
        assert r.status_code == 200
        name = repo.account(key)["name"]
        assert f"Tienes en {name}" in r.text
        ids = {int(i) for i in re.findall(r'data-sheet="/movimientos/(\d+)(?:\?volver=\w+)?"', r.text)}
        if key == "lep":
            assert ids, "el LEP de ejemplo tiene movimientos"
            assert len(ids) < repo.count_transactions()
        for i in ids:
            t = repo.transaction(i)
            assert key in (t["account_key"], t["counterpart_key"])


def test_filtro_de_cuenta_desconocida_sigue_sin_filtrar(client):
    assert "Tienes en" not in client.get("/movimientos?cuenta=nada").text


# ───────── «Este mes» del ahorro: una sola definición ─────────

def test_ahorro_del_mes_igual_en_inicio_ahorro_y_asistente(empty_client):
    today = date.today()
    start, _ = repo.pay_period(today)
    repo.set_balance("lep", 500000)
    repo.set_balance("boursobank", 300000)
    repo.add_transfer("boursobank", "lep", 50000, when=start, description="Ahorro del mes")
    repo.add_withdrawal("lep", 18000, "Dentista", when=today)
    # Neto: 500 metidos menos 180 sacados. La misma cifra en las tres pantallas.
    done = repo.reparto(today)["savings"]["done_cents"]
    assert done == 32000

    inicio = empty_client.get("/").text
    assert "+320,00 € este mes" in inicio and "+500,00 € este mes" not in inicio
    assert "trending_down" not in inicio and "-180,00 € este mes" not in inicio
    ahorro = empty_client.get("/ahorro").text
    assert "Aportado este mes" in ahorro and "320,00 €" in ahorro
    assert "Aportado 500,00 € · Retirado 180,00 €" in ahorro
    resumen = assistant.local_answer("resumen", today)
    assert eur(done) in resumen and "Aportado al ahorro desde la nómina" in resumen
    assert eur(done) in assistant.local_answer("¿Cuánto llevo ahorrado?", today)
    assert eur(done) in assistant.figures_summary(today)


def test_prompt_de_claude_sin_importes_fijos():
    assert not re.search(r"\d+\s*€", assistant.SYSTEM_PROMPT.split("Contexto:")[1].split("\n")[0])


def test_plan_real_en_los_datos_para_claude(empty_db):
    repo.set_cents("mom_cents", 30000)
    repo.set_cents("savings_cents", 100000)
    repo.set_cents("revolut_weekly_cents", 5000)
    datos = assistant.figures_summary()
    assert "300,00 €" in datos and "1.000,00 €" in datos and "50,00 €" in datos


# ───────── Ajustes: saldo negativo sin tocar ─────────

def test_saldo_negativo_sin_tocar_no_bloquea(empty_client):
    _post(empty_client, "/movimientos/nuevo", {"tipo": "gasto", "amount": "7,35", "account": "swile",
                                              "description": "Menú"})
    assert repo.account("swile")["balance_cents"] == -735
    html = empty_client.get("/ajustes/saldos").text
    assert 'value="-7,35"' in html
    r = _post(empty_client, "/ajustes/saldos", {"boursobank": "0,00", "revolut": "100", "swile": "-7,35",
                                               "lep": "0,00", "livret_a": "0,00"})
    assert r.status_code == 303
    assert repo.account("revolut")["balance_cents"] == 10000
    assert repo.account("swile")["balance_cents"] == -735
    # pero escribir un negativo nuevo sigue sin valer
    r = _post(empty_client, "/ajustes/saldos", {"swile": "-9,00"})
    assert r.status_code == 422 and "no puede ser negativo" in r.text
    # y la hoja de conexión de Swile tampoco se atasca
    r = _post(empty_client, "/ajustes/conexion/swile", {"swile": "-7,35", "allowance": "210,00"})
    assert r.status_code == 303


# ───────── Movimientos: doble envío, fecha vacía, destino de una retirada ─────────

def test_mismo_token_con_otro_movimiento_se_guarda(empty_client):
    token = _token(empty_client, "/movimientos/nuevo")
    a = {"tipo": "gasto", "amount": "10,00", "account": "revolut", "description": "A", "token": token}
    b = {"tipo": "gasto", "amount": "25,00", "account": "revolut", "description": "B distinto", "token": token}
    assert _post(empty_client, "/movimientos/nuevo", a).status_code == 303
    assert _post(empty_client, "/movimientos/nuevo", a).status_code == 303      # repetido: no duplica
    assert repo.count_transactions() == 1
    assert _post(empty_client, "/movimientos/nuevo", b).status_code == 303      # otro distinto: se guarda
    assert _post(empty_client, "/movimientos/nuevo", b).status_code == 303      # y tampoco se duplica
    assert sorted(-t["amount_cents"] for t in repo.transactions()) == [1000, 2500]
    assert repo.account("revolut")["balance_cents"] == -3500


def test_mismo_token_en_ahorro_con_otra_aportacion_se_guarda(empty_client):
    token = _token(empty_client, "/ahorro/aportacion/nueva")
    a = {"amount": "100,00", "to": "lep", "token": token}
    assert _post(empty_client, "/ahorro/aportacion/nueva", a).status_code == 303
    r = _post(empty_client, "/ahorro/aportacion/nueva", a)
    assert r.status_code == 303 and "Ya+estaba" in r.headers["location"]
    assert repo.account("lep")["balance_cents"] == 10000
    assert _post(empty_client, "/ahorro/aportacion/nueva", {**a, "amount": "50,00"}).status_code == 303
    assert repo.account("lep")["balance_cents"] == 15000


def test_editar_con_la_fecha_vacia_conserva_la_fecha(empty_client):
    old = date.today() - timedelta(days=47)
    tx = repo.add_transaction("revolut", 1200, "Antiguo", when=old, kind="gasto")
    r = _post(empty_client, f"/movimientos/{tx}", {"tipo": "gasto", "amount": "13,00", "account": "revolut",
                                                   "description": "Antiguo", "date": ""})
    assert r.status_code == 303
    t = repo.transaction(tx)
    assert t["date"] == old.isoformat() and t["amount_cents"] == -1300


def test_destino_de_una_retirada_no_se_cambia_desde_movimientos(empty_client):
    repo.set_balance("lep", 100000)
    wd = repo.add_withdrawal("lep", 7000, "Dentista", expects_refund=True, refund_expected_cents=7000)
    tx = next(t for t in repo.transactions() if t["withdrawal_id"] == wd and t["withdrawal_link"] == "retirada")
    html = empty_client.get(f"/movimientos/{tx['id']}").text
    assert 'type="hidden" name="destino" value="boursobank"' in html
    assert 'type="radio" name="destino"' not in html
    r = _post(empty_client, f"/movimientos/{tx['id']}", {"amount": "70,00", "destino": "livret_a",
                                                         "date": tx["date"], "description": "Dentista"})
    assert r.status_code == 303
    after = repo.transaction(tx["id"])
    assert after["counterpart_key"] == "boursobank" and after["account_key"] == "lep"
    assert repo.account("livret_a")["balance_cents"] == 0


def test_te_ha_llegado_cuenta_ingresos_y_reembolsos(empty_client):
    today = date.today()
    repo.add_transaction("boursobank", 180000, "Nómina", when=today, kind="ingreso")
    repo.add_transaction("boursobank", 22400, "Dentista", when=today, kind="reembolso")
    repo.add_transfer("lep", "boursobank", 18000, when=today)
    html = empty_client.get("/movimientos?cuenta=boursobank").text
    assert "Te ha llegado este mes" in html and "+2.204,00 €" in html


# ───────── Textos ─────────

def test_textos_que_no_prometen_lo_que_no_hay(empty_client):
    assert "conecta una cuenta" not in empty_client.get("/movimientos").text
    repo.set_setting("anthropic_api_key", "sk-ant-prueba-1234")
    assert "lo escribirá" not in empty_client.get("/resumen").text


def test_categorias_de_un_mes_pasado_no_dicen_este_mes(client):
    past = repo.add_months(date.today().replace(day=1), -30)
    html = client.get(f"/categorias?mes={past:%Y-%m}").text
    assert "este mes" not in html
    assert "Sin gasto" in html          # con «en <mes>»: quedan las categorías con límite, o el estado vacío


def test_hoja_de_categoria_abre_el_movimiento_en_hoja(client):
    html = client.get("/categorias/comida").text
    rows = re.findall(r'<a href="/movimientos/\d+"[^>]*>', html)
    assert rows and all("data-sheet=" in r for r in rows)


def test_inicio_cargos_y_cuotas(client):
    html = client.get("/").text
    assert "Por cobrar este mes" not in html and "Plazo de" not in html
    assert "Cargos pendientes este mes" in html
