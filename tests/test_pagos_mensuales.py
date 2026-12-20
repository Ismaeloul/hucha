"""Pagos mensuales: la pestaña «Mensuales» (URL /suscripciones) enseña las suscripciones y
las compras a plazos juntas, con un total del mes que se explica en dos partes."""
import re
from datetime import date

import pytest
from fastapi.testclient import TestClient

from app import db, repo
from app.web import eur


@pytest.fixture
def c(empty_db):
    from app.main import app
    return TestClient(app)


def _view(html: str) -> str:
    return html[html.index('id="view"'):]


def _text(html: str) -> str:
    """Texto visible de la pantalla, con los espacios aplanados."""
    return re.sub(r"\s+", " ", re.sub(r"<[^>]+>", " ", _view(html))).replace("\xa0", " ")


def _sub(c, name="Musica Inventada", price="10,00", **kw):
    data = {"name": name, "price": price, "currency": "EUR", "country": "ES", "billing_day": "15",
            "account": "Revolut"} | kw
    assert c.post("/suscripciones/nueva", data=data, follow_redirects=False).status_code == 303


def _plan(c, name, total, count, first, paid=0, provider="Klarna", account="Revolut"):
    r = c.post("/aplazados/nuevo", follow_redirects=False, data={
        "name": name, "provider": provider, "total": total, "count": str(count),
        "first_date": first.isoformat(), "account": account, "already_paid": str(paid)})
    assert r.status_code == 303
    return next(p for p in repo.load_plans() if p["name"] == name)


def _month(n: int) -> date:
    """El día 1 del mes que está a n meses de hoy (así nunca cambia de mes por el día 31)."""
    return repo.add_months(date.today().replace(day=1), n)


def test_tab_is_called_mensuales_and_screen_pagos_mensuales(c):
    html = c.get("/suscripciones").text
    assert re.search(r'<a href="/suscripciones" data-tab="suscripciones" aria-current="page">.*?'
                     r'<span class="app-nav-label">Mensuales</span>', html, re.S)
    assert "<title>Pagos mensuales" in html or 'data-title="Pagos mensuales"' in html
    assert "Pagos mensuales" in _text(html)
    # la pantalla de plazos sigue en la misma pestaña y vuelve a esta
    plazos = c.get("/aplazados").text
    assert 'data-tab="suscripciones" aria-current="page"' in plazos
    assert "Volver a Pagos mensuales" in plazos and "Volver a Suscripciones" not in plazos


def test_empty_states_offer_both_forms(c):
    html = _view(c.get("/suscripciones").text)
    text = _text(html)
    assert "Aún no has añadido ninguna" in text and "Sin compras a plazos" in text
    assert "Ninguna apuntada" in text and "Ninguna compra a plazos" in text
    assert html.count("/suscripciones/nueva") >= 2 and html.count("/aplazados/nuevo") >= 2
    assert "Terminados" not in text


def test_total_is_subscriptions_plus_this_months_instalments(c):
    _sub(c, "Musica Inventada", "10,00")
    _sub(c, "Series Inventadas", "8,50")
    _plan(c, "Bicicleta", "300", 3, _month(-1), paid=1)        # cuota de 100 este mes, sin pagar
    _plan(c, "Lavadora", "240", 4, _month(0), provider="PayPal")   # primera cuota (60) este mes
    data = repo.plans_monthly()
    assert data["month_cents"] == 16000 and data["month_count"] == 2 and data["month_paid_cents"] == 0
    assert data["pending_cents"] == 20000 + 24000
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(1850 + 16000) in text
    assert "2 activas · al año " + eur(1850 * 12) in text and eur(1850) in text
    assert "2 cuotas en " + repo.MESES_LARGOS[date.today().month - 1] in text and eur(16000) in text
    assert "En total te quedan " + eur(44000) + " por pagar a plazos" in text


def test_plan_row_shows_progress_remaining_end_and_link(c):
    plan = _plan(c, "Bicicleta", "300", 3, _month(-1), paid=1, provider="PayPal", account="Boursobank")
    html = _view(c.get("/suscripciones").text)
    assert f'href="/aplazados#plan-{plan["id"]}"' in html
    text = _text(html)
    end = _month(1)
    assert "Bicicleta" in text and "PayPal" in text
    assert "PayPal · 1 de 3 pagadas" in text and f"Quedan {eur(20000)} · Boursobank" in text
    assert f"Termina el 1 {repo.MESES[end.month - 1]} {end.year}" in text
    # la cuota es del día 1: si hoy ya ha pasado y sigue sin marcar, la fila lo dice
    assert ("vencida" if date.today().day > 1 else "este mes") in text
    # y el destino existe: la pantalla de plazos tiene ese ancla
    assert f'id="plan-{plan["id"]}"' in c.get("/aplazados").text


def test_paid_instalment_of_this_month_still_counts_and_says_so(c):
    _plan(c, "Bicicleta", "300", 3, _month(-1), paid=2)       # la de este mes ya está pagada
    data = repo.plans_monthly()
    assert data["month_cents"] == 10000 and data["month_paid_cents"] == 10000
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(10000) in text
    assert "1 cuota en " + repo.MESES_LARGOS[date.today().month - 1] + " · ya pagada" in text
    assert "pagada" in text and "2 de 3 pagadas" in text


def test_plan_paid_off_this_month_stays_until_month_end_then_is_finished(c):
    _plan(c, "Zapatillas", "90", 3, _month(-2), paid=3)        # última cuota este mes, ya pagada
    _plan(c, "Televisor", "600", 2, _month(-8), paid=2)        # terminó hace meses
    data = repo.plans_monthly()
    assert [p["name"] for p in data["active"]] == ["Zapatillas"]
    assert [p["name"] for p in data["finished"]] == ["Televisor"]
    assert data["month_cents"] == 3000 and data["pending_cents"] == 0
    text = _text(c.get("/suscripciones").text)
    assert "Zapatillas" in text and "3 de 3 pagadas" in text and "Ya pagado · Revolut" in text and "Terminó el 1 " in text
    assert "Televisor" not in text
    assert "Terminados: 1 compra ya pagada del todo" in text
    # un mes después ya no cuenta
    later = repo.plans_monthly(_month(1))
    assert later["active"] == [] and len(later["finished"]) == 2 and later["month_cents"] == 0


def test_only_finished_plans_shows_quiet_line_and_empty_state(c):
    _plan(c, "Televisor", "600", 2, _month(-8), paid=2)
    text = _text(c.get("/suscripciones").text)
    assert "Nada a plazos ahora mismo" in text and "Terminados: 1 compra ya pagada del todo" in text
    assert "Este mes pagas " + eur(0) in text


def test_plan_without_instalment_this_month_adds_nothing(c):
    _plan(c, "Sofa", "400", 4, _month(1))                      # empieza el mes que viene
    data = repo.plans_monthly()
    assert data["month_cents"] == 0 and data["month_count"] == 0 and len(data["active"]) == 1
    assert data["active"][0]["show"]["due"] == _month(1)
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(0) in text
    assert "Ninguna cuota en " + repo.MESES_LARGOS[date.today().month - 1] in text
    assert "próxima cuota" in text and "0 de 4 pagadas" in text and "Quedan " + eur(40000) in text


def test_overdue_instalments_are_flagged_not_added_to_the_month(c):
    _plan(c, "Portatil", "300", 3, _month(-3))                 # tres cuotas pasadas, ninguna marcada
    data = repo.plans_monthly()
    assert data["month_cents"] == 0 and data["overdue_count"] == 3 and data["overdue_cents"] == 30000
    text = _text(c.get("/suscripciones").text)
    assert "3 cuotas vencidas sin marcar (" + eur(30000) + ")" in text
    assert "3 vencidas sin marcar" in text and "Este mes pagas " + eur(0) in text


def test_free_trial_and_shared_subscription_keep_their_rules_in_the_total(c):
    _sub(c, "Prueba Inventada", "9,99", trial_months="2")                        # gratis: cuenta 0
    _sub(c, "Familiar Inventado", "20,00", shared="1", platform="Spliiit", received="12,00")
    _plan(c, "Bicicleta", "300", 3, _month(0))
    subs, total_net = repo.load_subscriptions()[:2]
    assert total_net == 800
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(800 + 10000) in text
    assert "2 activas · 1 en prueba gratis · al año " + eur(800 * 12) in text
    assert "ya está descontado" in text


def test_monthly_view_does_not_change_colchon_nor_pending_charges(c):
    """La pantalla es solo una vista: el colchón y los cargos pendientes siguen contando
    cada cuota una vez, y solo si está sin pagar."""
    repo.set_balance("boursobank", 100000)
    _plan(c, "Bicicleta", "300", 3, _month(-1), paid=2, account="Boursobank")    # la de este mes, pagada
    _plan(c, "Lavadora", "240", 4, _month(0), account="Boursobank")              # 60 este mes, sin pagar
    before = repo.colchon_real()
    c.get("/suscripciones")
    repo.plans_monthly()
    after = repo.colchon_real()
    assert before["deferred_due_cents"] == after["deferred_due_cents"] == 6000
    assert after["colchon_cents"] == 100000 - 6000 - after["subs_due_cents"]
    assert repo.installments_due(None)[0] == 6000
    assert repo.plans_monthly()["month_cents"] == 16000          # aquí sí sale la ya pagada


def test_marking_an_instalment_updates_the_monthly_screen(c):
    plan = _plan(c, "Bicicleta", "300", 3, _month(0))
    first = plan["installments"][0]["id"]
    assert c.post(f"/aplazados/cuota/{first}/alternar", follow_redirects=False).status_code == 303
    text = _text(c.get("/suscripciones").text)
    assert "1 de 3 pagadas" in text and "Quedan " + eur(20000) in text and "ya pagada" in text
    assert "Este mes pagas " + eur(10000) in text


def test_deleting_a_plan_removes_it(c):
    plan = _plan(c, "Bicicleta", "300", 3, _month(0))
    assert c.post(f"/aplazados/{plan['id']}/eliminar", follow_redirects=False).status_code == 303
    text = _text(c.get("/suscripciones").text)
    assert "Bicicleta" not in text and "Sin compras a plazos" in text


def test_demo_data_renders_both_sections(client):
    html = client.get("/suscripciones").text
    text = _text(html)
    assert "Este mes pagas" in text and 'id="lista-titulo"' in html and 'id="plazos-titulo"' in html
    data = repo.plans_monthly()
    total = repo.load_subscriptions()[1] + data["month_cents"]
    assert "Este mes pagas " + eur(total) in text
    for p in data["active"]:
        assert f'href="/aplazados#plan-{p["id"]}"' in html


def test_other_places_use_the_new_name(client):
    import json
    inicio = _text(client.get("/").text)
    assert "Pagos mensuales" in inicio
    manifest = json.loads(client.get("/static/manifest.webmanifest").text)
    assert {"name": "Pagos mensuales", "url": "/suscripciones"} in manifest["shortcuts"]
    with db.connect() as con:
        con.execute("DELETE FROM subscriptions")
    from app import assistant
    assert "Pagos mensuales" in assistant._r_suscripciones()


# ───────────────────────── tras la revisión ─────────────────────────

def test_first_charge_after_trial_inside_this_month_counts_in_este_mes_pagas(c):
    """«Este mes pagas» habla de este mes: si la prueba gratis acaba y el primer cobro cae
    antes de fin de mes, ese cobro se paga este mes aunque hoy la suscripción siga gratis."""
    today = date.today()
    last = repo.month_range(today)[1]
    if today == last:
        pytest.skip("hoy es el último día del mes: no queda ningún día posterior dentro del mes")
    _sub(c, "Prueba Inventada", "15,00", billing_day=str(last.day), trial_until=last.isoformat(),
         account="Boursobank")
    _sub(c, "Musica Inventada", "10,00")
    sub = next(s for s in repo.load_subscriptions()[0] if s["name"] == "Prueba Inventada")
    assert sub["trial"] and sub["first_charge"] == last and repo.load_subscriptions()[1] == 1000
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(2500) in text
    assert "Incluye el primer cobro de Prueba Inventada tras la prueba gratis (" + eur(1500) + ")" in text
    assert "al año " + eur(1000 * 12) in text                   # el «al año» sigue sin la que está en prueba
    # misma cuenta que Inicio: ese cobro está entre los cargos pendientes del mes
    assert repo.subscription_charges_due("Boursobank")[0] == 1500


def test_trial_that_ends_in_a_later_month_still_adds_nothing(c):
    _sub(c, "Prueba Inventada", "15,00", trial_months="2")
    text = _text(c.get("/suscripciones").text)
    assert "Este mes pagas " + eur(0) in text and "Incluye el primer cobro" not in text


def test_overdue_last_instalment_is_labelled_vencida_and_terminaba(c):
    """La última cuota quedó sin marcar el mes pasado: no es una «próxima cuota» ni «termina»."""
    _plan(c, "Portatil", "300", 3, _month(-3), paid=2)         # cuotas hace 3, 2 y 1 meses; la última sin marcar
    text = _text(c.get("/suscripciones").text)
    end = _month(-1)
    assert f"Terminaba el 1 {repo.MESES[end.month - 1]} {end.year}" in text
    assert "próxima cuota" not in text and "Termina el" not in text
    assert "1 vencida sin marcar" in text and re.search(r"\bvencida\b(?! sin)", text)


def test_no_subscriptions_but_plans_uses_a_one_line_empty_state(c):
    """Con compras a plazos y ninguna suscripción, el hueco de suscripciones es una línea:
    lo que sí hay tiene que caber en la primera pantalla."""
    _plan(c, "Sofa", "400", 4, _month(1))
    text = _text(c.get("/suscripciones").text)
    assert "No tienes ninguna suscripción apuntada." in text and "Aún no has añadido ninguna" not in text
    assert "/suscripciones/nueva" in c.get("/suscripciones").text          # se puede añadir igualmente
