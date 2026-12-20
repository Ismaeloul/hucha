"""Regresiones de la base compartida (repo, seed, web, fx, main): lo que encontró la revisión."""
import json
import threading
from datetime import date, datetime, timedelta

import pytest


def balances():
    from app import repo
    return {a["key"]: a["balance_cents"] for a in repo.accounts()}


# ───────────────────────── aislamiento de los tests ─────────────────────────

def test_tests_never_use_the_real_database(tmp_path):
    """Sin pedir ninguna fixture, la base de datos ya es un fichero temporal propio."""
    from app import db
    assert db.db_path() != db.DEFAULT_DB_PATH
    assert tmp_path in db.db_path().parents
    assert not db.db_path().exists()


# ───────────────────────── borrar los datos de ejemplo ─────────────────────────

def test_clear_demo_keeps_balances_typed_by_the_user(demo_db):
    from app import repo, seed

    repo.set_balance("boursobank", 41250)
    repo.set_balance("lep", 1200000)
    repo.update_account("revolut", balance_cents=2300)
    repo.add_transaction("revolut", 500, "Café de verdad")           # movimiento real posterior
    seed.clear_demo()
    assert balances() == {"revolut": 1800, "swile": 0, "boursobank": 41250, "lep": 1200000, "livret_a": 0}
    assert not repo.has_demo() and repo.get_setting("demo_state", "") == ""

    # sin fijar nada, todo vuelve a cero (y recargar el ejemplo no hereda las cuentas fijadas)
    seed.load_demo()
    assert json.loads(repo.get_setting("demo_state"))["pinned"] == []
    seed.clear_demo()
    assert balances() == {"revolut": 1800, "swile": 0, "boursobank": 41250, "lep": 1200000, "livret_a": 0}


def test_clear_demo_keeps_limits_set_by_the_user(demo_db):
    from app import repo, seed

    assert repo.category("comida")["monthly_limit_cents"] == 30000
    repo.set_category_limit("comida", 25000)          # límite propio
    repo.set_category_limit("ocio", 6000)             # mismo valor que el ejemplo, pero puesto por el usuario
    seed.clear_demo()
    assert repo.category("comida")["monthly_limit_cents"] == 25000
    assert repo.category("ocio")["monthly_limit_cents"] == 6000
    assert repo.category("transporte")["monthly_limit_cents"] is None     # el del ejemplo se va


def test_clear_demo_understands_the_old_state_format(demo_db):
    from app import repo, seed

    state = json.loads(repo.get_setting("demo_state"))
    repo.set_setting("demo_state", json.dumps({"openings": state["openings"], "limits": list(state["limits"])}))
    repo.set_category_limit("ropa", 9900)
    seed.clear_demo()
    assert repo.category("comida")["monthly_limit_cents"] is None
    assert repo.category("ropa")["monthly_limit_cents"] == 9900
    assert all(v == 0 for v in balances().values())


def test_edited_demo_subscription_survives_clear_demo(client):
    from app import repo, seed

    netflix = next(s for s in repo.load_subscriptions()[0] if s["name"] == "Netflix")
    r = client.post(f"/suscripciones/{netflix['id']}/editar", follow_redirects=False, data={
        "name": "Netflix de casa", "price": "13,49", "currency": "EUR", "country": "FR",
        "billing_day": "7", "account": "Revolut"})
    assert r.status_code == 303
    seed.clear_demo()
    assert [s["name"] for s in repo.load_subscriptions()[0]] == ["Netflix de casa"]


# ───────────────────────── movimientos enlazados a retiradas ─────────────────────────

def test_linked_rows_keep_the_withdrawal_in_sync(empty_db):
    from app import db, repo

    repo.set_balance("lep", 500000)
    wd = repo.add_withdrawal("lep", 20000, "Dentista", expects_refund=True, refund_expected_cents=15000)
    repo.register_withdrawal_refund(wd, 10000)
    repo.register_withdrawal_refund(wd, 5000)
    assert repo.withdrawal(wd)["status"] == "reembolsado"

    rows = repo.transactions()
    transfer = next(t for t in rows if t["withdrawal_link"] == "retirada")
    refunds = [t for t in rows if t["withdrawal_link"] == "reembolso"]
    assert transfer["withdrawal_id"] == wd and all(t["withdrawal_id"] == wd for t in refunds)
    assert len(refunds) == 2
    plain = repo.transaction(repo.add_transaction("revolut", 100, "Pan"))
    assert plain["withdrawal_id"] is None and plain["withdrawal_link"] is None

    # borrar un reembolso: Boursobank lo pierde y la retirada vuelve a estar a medias
    small = next(t for t in refunds if t["amount_cents"] == 5000)
    assert repo.delete_transaction(small["id"])
    w = repo.withdrawal(wd)
    assert (w["refund_received_cents"], w["status"], w["refunded_at"]) == (10000, "parcial", None)
    assert repo.pending_refunds_cents() == 5000
    assert balances()["boursobank"] == 20000 + 10000

    # editar el otro reembolso: lo recibido sigue al importe
    big = next(t for t in refunds if t["amount_cents"] == 10000)
    assert repo.update_transaction(big["id"], amount_cents=15000, when="2026-03-04")
    w = repo.withdrawal(wd)
    assert (w["refund_received_cents"], w["status"], w["refunded_at"]) == (15000, "reembolsado", "2026-03-04")

    # editar el traspaso: la retirada cambia de importe y de fecha
    assert repo.update_transaction(transfer["id"], amount_cents=30000, when="2026-03-01")
    w = repo.withdrawal(wd)
    assert (w["amount_cents"], w["date"]) == (30000, "2026-03-01")
    assert balances()["lep"] == 500000 - 30000

    # cambiar el tipo o la cuenta de origen no se permite desde el movimiento
    with pytest.raises(ValueError):
        repo.update_transaction(transfer["id"], kind="gasto")
    with pytest.raises(ValueError):
        repo.update_transaction(transfer["id"], account="livret_a")
    with pytest.raises(ValueError):
        repo.update_transaction(big["id"], kind="ingreso")
    assert repo.update_transaction(transfer["id"], account="lep", description="Retirada · Dentista")

    # borrar el traspaso: desaparece la retirada; el reembolso queda como movimiento normal
    assert repo.delete_transaction(transfer["id"])
    assert repo.withdrawal(wd) is None and repo.withdrawals() == []
    assert balances() == {"revolut": -100, "swile": 0, "boursobank": 15000, "lep": 500000, "livret_a": 0}
    left = repo.transaction(big["id"])
    assert left["external_id"] is None and left["withdrawal_id"] is None
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM savings_withdrawals").fetchone()[0] == 0


def test_delete_withdrawal_still_removes_everything(empty_db):
    from app import repo

    wd = repo.add_withdrawal("lep", 20000, "Gafas", expects_refund=True, refund_expected_cents=5000)
    repo.register_withdrawal_refund(wd, 5000)
    assert repo.update_withdrawal(wd, amount_cents=25000)
    assert balances()["lep"] == -25000
    assert repo.delete_withdrawal(wd)
    assert repo.transactions() == [] and all(v == 0 for v in balances().values())


# ───────────────────────── importes ─────────────────────────

def test_parse_cents_never_overflows():
    from app.web import parse_cents, parse_cents_or, parse_int

    for bad in ("1" * 400, "9999999999999999999999999", "2.000.000.000,00", "12-3", "--5", "1.2.3", ",", "-"):
        with pytest.raises(ValueError):
            parse_cents(bad)
        assert parse_cents_or(bad, None) is None
    assert parse_cents("1,234.56") == 123456          # formato inglés
    assert parse_cents("1,234,567") == 123456700
    assert parse_cents("12.900,00") == 1290000
    assert parse_cents("1.234.567,89") == 123456789
    assert parse_cents("0,005") == 1 and parse_cents("-18,50") == -1850
    assert parse_cents("999.999.999,99") == 99999999999
    assert parse_int("9" * 30, 3) == 3 and parse_int("9" * 5000, 3) == 3


def test_huge_amounts_and_ids_are_not_server_errors(client):
    huge = "9" * 23
    sub = {"name": "X", "price": "1" * 400, "currency": "EUR", "country": "FR", "billing_day": "1",
           "account": "Revolut"}
    assert client.post("/suscripciones/nueva", data=sub).status_code == 422
    assert client.post("/suscripciones/nueva", data=sub | {"price": "9999999999999999999999999"}).status_code == 422
    assert client.post("/suscripciones/nueva", data=sub | {
        "price": "5", "shared": "1", "received": "9999999999999999999999999"}).status_code == 422
    plan = {"name": "X", "provider": "Klarna", "total": "9999999999999999999999999", "count": "3",
            "first_date": "2026-01-15", "account": "Revolut"}
    assert client.post("/aplazados/nuevo", data=plan).status_code == 422
    far = client.post("/aplazados/nuevo", data=plan | {"total": "300", "first_date": "9999-12-15"})
    assert far.status_code == 422 and 'role="alert"' in far.text
    assert client.post("/aplazados/nuevo", data=plan | {"total": "300", "count": "9" * 30}).status_code == 422

    assert client.get(f"/suscripciones/{huge}/editar").status_code in (404, 422)
    assert client.post(f"/suscripciones/{huge}/eliminar").status_code in (404, 422)
    assert client.post(f"/aplazados/cuota/{huge}/alternar").status_code in (404, 422)
    assert client.post(f"/aplazados/{huge}/eliminar").status_code in (404, 422)


def test_overflow_in_any_route_is_a_404(client):
    from app import repo
    from app.main import app

    @app.get("/_test/overflow/{tx_id}", include_in_schema=False)
    def _probe(tx_id: int):
        return {"found": repo.transaction(tx_id) is not None}

    try:
        assert client.get("/_test/overflow/1").status_code == 200
        r = client.get("/_test/overflow/" + "9" * 23)
        assert r.status_code == 404 and r.json() == {"detail": "No encontrado"}
    finally:
        app.router.routes[:] = [x for x in app.router.routes if getattr(x, "path", "") != "/_test/overflow/{tx_id}"]


# ───────────────────────── rangos y filtros de lectura ─────────────────────────

def test_one_sided_ranges_are_open(empty_db):
    from app import repo

    today = date.today()
    first, last = repo.month_range(today)
    repo.add_transaction("revolut", 1000, "Antiguo", when=first - timedelta(days=40))
    repo.add_transaction("revolut", 300, "Este mes", when=first)
    repo.add_transaction("revolut", 70, "A fin de mes", when=last)
    assert repo.spend_total() == 370
    assert repo.spend_total(start=first) == 370                       # no se corta en hoy
    assert repo.spend_total(end=first - timedelta(days=1)) == 1000     # todo lo anterior
    assert repo.spend_total(end=last) == 1370
    assert repo.spend_total(start="no-es-fecha") == 370                # ilegible = no dada
    assert repo.spend_by_account(end=first - timedelta(days=1))["revolut"] == 1000
    assert sum(c["spent_cents"] for c in repo.spend_by_category(start=first)) == 370
    assert repo.income_total(start=first) == 0


def test_read_filters_are_lenient(demo_db):
    from app import repo

    total = repo.count_transactions()
    assert total > 50
    for none in (None, "", "todas", "todos", " Todas "):
        assert len(repo.transactions(account=none)) == total
        assert len(repo.transactions(category=none)) == total
        assert len(repo.transactions(kind=none)) == total
    assert repo.transactions(account="foo") == [] and repo.count_transactions(account="foo") == 0
    assert repo.transactions(category="foo") == [] and repo.transactions(account=10 ** 30) == []
    assert repo.transactions(kind="foo") == []
    assert len(repo.transactions(start="nope", end="tampoco")) == total
    assert len(repo.transactions(kind=["gasto", "todos"])) == repo.count_transactions(kind="gasto")
    assert repo.spend_total(account="foo") == 0 and repo.spend_total(category="foo") == 0
    assert repo.income_total(account="foo") == 0
    assert all(c["spent_cents"] == 0 for c in repo.spend_by_category(account="foo"))
    assert repo.withdrawals(account="foo") == [] and len(repo.withdrawals(status="todos")) == 2
    assert repo.month_summary(month=13)["start"] == date.today().replace(day=1)
    assert repo.month_summary(year=99999)["start"] == date.today().replace(day=1)
    days = repo.daily_spend("nope", date.today())
    assert days[0]["day"] == date.today().replace(day=1) and days[-1]["day"] == date.today()
    assert all(d["spent_cents"] == 0 for d in repo.daily_spend(None, None, account="foo"))
    assert len(repo.daily_spend("0001-01-01", "9999-12-31")) == 3661
    # las escrituras siguen siendo estrictas
    with pytest.raises(ValueError):
        repo.add_transaction("foo", 100)
    with pytest.raises(ValueError):
        repo.add_transaction("revolut", 100, category="foo")


def test_search_ignores_case_and_accents(demo_db):
    from app import repo

    def found(text):
        return {t["description"] for t in repo.transactions(search=text)}

    assert found("optica") == found("ÓPTICA") == found("óptica") == {"Óptica Krys"}
    assert "Transferencia a Mamá" in found("mama")
    assert found("cinema") == {"Cinéma UGC"}
    assert found("_") == set() and found("%") == set()                # no son comodines
    assert found("pret a") == {"Prêt à Manger"} or found("pret a") == set()   # según el sorteo del ejemplo
    assert repo.count_transactions(search="boursobank") > 0           # también busca en el nombre de la cuenta
    repo.add_transaction("revolut", 100, "100% algodón_bio")
    assert found("100%") == found("algodon_b") == {"100% algodón_bio"}


def test_savings_history_undoes_every_movement(empty_db):
    from app import repo

    today = date.today()
    repo.set_balance("lep", 100000)
    repo.add_transaction("lep", 5000, "Intereses", kind="ingreso", when=today)
    repo.add_transfer("boursobank", "lep", 20000, when=repo.add_months(today.replace(day=1), -1))
    repo.add_transfer("lep", "livret_a", 7000, when=repo.add_months(today.replace(day=1), -1))   # interno
    months = repo.savings_contributions(3, today)
    assert [m["balance_cents"] for m in months] == [100000, 120000, 125000]
    assert [m["in_cents"] for m in months] == [0, 20000, 0]
    assert months[-1]["balance_cents"] == repo.savings_total()


# ───────────────────────── colchón real ─────────────────────────

def test_colchon_flags_missing_rates_and_todays_charges(empty_db):
    from app import db, repo

    today = date.today()
    repo.set_balance("boursobank", 50000)
    with db.connect() as con:
        con.executemany(
            "INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account)"
            " VALUES (?,?,?,?,?,'Boursobank')",
            [("Móvil Free", 1399, "EUR", "FR", today.day), ("Canal raro", 9900, "XXX", "OT", today.day),
             ("Gimnasio", 2500, "EUR", "FR", today.day)])
    c = repo.colchon_real(today)
    assert c["subs_due_cents"] == 1399 + 2500 and c["missing_fx"] is True
    assert c["missing_fx_names"] == ["Canal raro"]

    # el cargo de hoy ya apuntado (por nombre, sin acentos) deja de restar
    repo.add_transaction("boursobank", 1399, "PRLV MOVIL FREE", when=today)
    c = repo.colchon_real(today)
    assert c["subs_due_cents"] == 2500 and c["balance_cents"] == 50000 - 1399
    assert c["colchon_cents"] == 50000 - 1399 - 2500
    # ...o por importe exacto si la suscripción es en euros; un gasto en otra cuenta no cuenta
    repo.add_transaction("revolut", 2500, "Basic Fit", when=today)
    assert repo.colchon_real(today)["subs_due_cents"] == 2500
    repo.add_transaction("boursobank", 2500, "BASIC FIT SAS", when=today)
    assert repo.colchon_real(today)["subs_due_cents"] == 0


# ───────────────────────── tipos de cambio ─────────────────────────

def test_rates_are_never_fetched_inside_a_request(empty_db, monkeypatch):
    from app import fx, repo

    monkeypatch.delenv("HUCHA_OFFLINE")
    started, release, callers = threading.Event(), threading.Event(), []

    class Response:
        @staticmethod
        def json():
            return {"rates": {"EUR": 1, "TRY": 50.0, "USD": 1.1}}

    def slow_get(url, timeout=None):
        callers.append(threading.current_thread().name)
        started.set()
        release.wait(5)
        return Response()

    monkeypatch.setattr(fx.httpx, "get", slow_get)
    rates, fetched = fx.get_rates()                    # vuelve al momento, con lo que haya
    assert rates == {"EUR": 1.0} and fetched is None
    assert started.wait(5) and callers == ["hucha-fx"]
    assert fx.refresh_in_background() is False         # ya hay una descarga en marcha
    fx.get_rates()
    assert callers == ["hucha-fx"]
    release.set()
    for _ in range(100):
        if fx.get_rates()[1] is not None:
            break
        threading.Event().wait(0.05)
    rates, fetched = fx.get_rates()
    assert rates["TRY"] == 50.0 and fetched is not None and not fx.is_stale(fetched)
    assert repo.get_setting(fx.FAILURE_KEY, "") == ""
    assert fx.refresh_in_background() is False         # al día: nada que hacer


def test_rate_failures_are_remembered_across_restarts(empty_db, monkeypatch):
    from app import fx, repo

    monkeypatch.delenv("HUCHA_OFFLINE")
    calls = []

    def broken_get(url, timeout=None):
        calls.append(url)
        raise OSError("sin red")

    monkeypatch.setattr(fx.httpx, "get", broken_get)
    assert fx.refresh_now() is False and len(calls) == 1
    assert repo.get_setting(fx.FAILURE_KEY, "") != ""          # guardado en la base de datos
    assert fx.refresh_in_background() is False and fx.get_rates() == ({"EUR": 1.0}, None)
    assert len(calls) == 1                                      # no reintenta durante diez minutos
    old = datetime.now() - timedelta(seconds=fx.RETRY_AFTER_FAILURE + 5)
    repo.set_setting(fx.FAILURE_KEY, old.replace(microsecond=0).isoformat())
    assert fx._recently_failed() is False


def test_offline_never_touches_the_network(demo_db, monkeypatch):
    from app import fx

    monkeypatch.setattr(fx.httpx, "get", lambda *a, **k: pytest.fail("no debería salir a la red"))
    with fx.db.connect() as con:
        con.execute("UPDATE fx_rates SET fetched_at = '2000-01-01T00:00:00'")
    rates, fetched = fx.get_rates()
    assert rates["TRY"] > 0 and fetched.year == 2000
    assert fx.refresh_in_background(force=True) is False


# ───────────────────────── peticiones desde otra web ─────────────────────────

def test_writes_from_another_site_are_rejected(client, monkeypatch):
    from app import repo
    monkeypatch.setenv("HUCHA_ALLOWED_HOSTS", "testserver,hucha.casa")      # el nombre del proxy de delante

    sub = repo.load_subscriptions()[0][0]
    url = f"/suscripciones/{sub['id']}/eliminar"
    for headers in ({"Origin": "https://evil.example"}, {"Origin": "null"},
                    {"Sec-Fetch-Site": "cross-site"}, {"Sec-Fetch-Site": "same-site"},
                    {"Sec-Fetch-Site": "cross-site", "Origin": "http://testserver"}):
        r = client.post(url, headers=headers, follow_redirects=False)
        assert r.status_code == 403, headers
    assert repo.subscription(sub["id"]) is not None
    # las lecturas no se tocan
    assert client.get("/suscripciones", headers={"Origin": "https://evil.example"}).status_code == 200
    # la propia app (con o sin JavaScript) y los clientes que no son navegadores pasan
    ok = client.post("/dev/ui/eco", data={"mensaje": "hola"}, follow_redirects=False,
                     headers={"Origin": "http://testserver", "Sec-Fetch-Site": "same-origin"})
    assert ok.status_code == 303
    assert client.post("/dev/ui/eco", headers={"Origin": "http://testserver"},
                       follow_redirects=False).status_code == 303
    assert client.post("/dev/ui/eco", headers={"Origin": "https://hucha.casa", "X-Forwarded-Host": "hucha.casa"},
                       follow_redirects=False).status_code == 303
    assert client.post(url, headers={"Sec-Fetch-Site": "none"}, follow_redirects=False).status_code == 303
    assert repo.subscription(sub["id"]) is None
