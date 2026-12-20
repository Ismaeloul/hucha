"""Prueba de humo de la base de Hucha: rutas, contrato de la app y repo.py."""
import re
import sqlite3
from datetime import date, timedelta
from urllib.parse import parse_qs, urlsplit

import pytest

VIEW_RE = re.compile(r'<main id="view"([^>]*)>(.*?)</main>', re.S)


def view_of(html: str) -> tuple[str, str]:
    """Devuelve (atributos, contenido) de <main id="view">."""
    m = VIEW_RE.search(html)
    assert m, "la página no tiene <main id=\"view\">"
    return m.group(1), m.group(2)


def static_get_paths(app) -> list[str]:
    """Todas las rutas GET sin parámetros (las pantallas), sacadas del esquema de la app."""
    return sorted(path for path, ops in app.openapi()["paths"].items() if "get" in ops and "{" not in path)


# ───────────────────────── páginas ─────────────────────────

def test_every_page_renders(client):
    paths = static_get_paths(client.app)
    for expected in ["/", "/movimientos", "/ahorro", "/suscripciones", "/suscripciones/nueva", "/aplazados",
                     "/aplazados/nuevo", "/categorias", "/resumen", "/asistente", "/ajustes", "/dev/ui"]:
        assert expected in paths
    for path in paths:
        r = client.get(path)
        assert r.status_code == 200, f"{path} -> {r.status_code}"
        attrs, content = view_of(r.text)
        assert len(re.sub(r"\s+", "", content)) > 80, f"{path}: #view vacío"
        for attr in ("data-tab=", "data-title=", "data-chrome=", "data-depth=", "data-view-root"):
            assert attr in attrs, f"{path}: falta {attr}"
        assert "<title>" in r.text and "Hucha" in r.text
        assert 'id="sheet-host"' in r.text and 'id="confirm-host"' in r.text and 'id="toasts"' in r.text
        assert "/static/app.js" in r.text and "/static/app.css" in r.text


def test_static_files(client):
    for path in ["/static/app.js", "/static/app.css", "/static/manifest.webmanifest", "/static/icon.svg"]:
        r = client.get(path)
        assert r.status_code == 200, path
        assert len(r.content) > 100, path


def test_demo_chip_and_nav(client):
    html = client.get("/suscripciones").text
    assert "Datos de ejemplo" in html
    assert re.search(r'<a href="/suscripciones" data-tab="suscripciones" aria-current="page"', html)
    from app import seed
    seed.clear_demo()
    assert "Datos de ejemplo" not in client.get("/suscripciones").text


def test_server_side_toast(client):
    from app.web import with_toast
    html = client.get(with_toast("/suscripciones", "Hola caracola")).text
    assert "data-server-toast" in html and "Hola caracola" in html
    assert "data-server-toast" not in client.get("/suscripciones").text


def test_un_aviso_sin_firma_no_se_ensena(client):
    """Un enlace hecho por otro con ?toast=… no pinta nada: solo valen los avisos que firma Hucha."""
    from app.web import toast_signature, with_toast
    falso = "Sesión caducada: escribe aquí tu clave del banco"
    for params in ({"toast": falso}, {"toast": falso, "toast_kind": "error"},
                   {"toast": falso, "toast_sig": "0" * 32},
                   {"toast": falso, "toast_sig": toast_signature("Guardado")},             # firma de otro texto
                   {"toast": falso, "toast_kind": "error", "toast_sig": toast_signature(falso)}):   # de otro tipo
        html = client.get("/suscripciones", params=params).text
        assert "data-server-toast" not in html and "Sesión caducada" not in html, params
    bueno = client.get(with_toast("/suscripciones", "Guardado de verdad", "aviso")).text
    assert 'data-server-toast data-kind="aviso"' in bueno and "Guardado de verdad" in bueno
    # app.js ya no lee el texto del aviso de la URL: lo toma de lo que pintó el servidor
    js = client.get("/static/app.js").text
    assert "searchParams.get('toast')" not in js and "serverToastOf" in js


def test_unknown_page_is_404(client):
    assert client.get("/no-existe").status_code == 404
    assert client.get("/suscripciones/999999/editar").status_code == 404


# ───────────────────────── suscripciones ─────────────────────────

def test_subscription_create_edit_delete(client):
    from app import db

    # alta
    r = client.post("/suscripciones/nueva", follow_redirects=False, data={
        "name": "Prueba Plus", "price": "12,50", "currency": "EUR", "country": "ES",
        "billing_day": "15", "account": "Boursobank", "refund_pct": "0",
    })
    assert r.status_code == 303
    target = urlsplit(r.headers["location"])
    assert target.path == "/suscripciones" and "Prueba Plus" in parse_qs(target.query)["toast"][0]
    with db.connect() as con:
        row = con.execute("SELECT * FROM subscriptions WHERE name = 'Prueba Plus'").fetchone()
    assert row["price_cents"] == 1250 and row["account"] == "Boursobank" and row["is_demo"] == 0
    assert "Prueba Plus" in client.get("/suscripciones").text

    # el formulario de edición trae los valores
    page = client.get(f"/suscripciones/{row['id']}/editar")
    assert page.status_code == 200 and 'value="Prueba Plus"' in page.text and 'value="12,50"' in page.text
    assert f'action="/suscripciones/{row["id"]}/eliminar"' in page.text and "data-confirm=" in page.text

    # edición con error: se vuelve a pintar el formulario con 422 y lo escrito
    bad = client.post(f"/suscripciones/{row['id']}/editar", data={"name": "Prueba Plus", "price": "abc"})
    assert bad.status_code == 422
    assert 'role="alert"' in view_of(bad.text)[1] and 'value="abc"' in bad.text

    # edición correcta, compartida
    ok = client.post(f"/suscripciones/{row['id']}/editar", follow_redirects=False, data={
        "name": "Prueba Max", "price": "20", "currency": "EUR", "country": "ES", "billing_day": "40",
        "account": "Revolut", "shared": "1", "platform": "Spliiit", "received": "5,00", "refund_pct": "0",
    })
    assert ok.status_code == 303
    with db.connect() as con:
        row = con.execute("SELECT * FROM subscriptions WHERE id = ?", (row["id"],)).fetchone()
    assert (row["name"], row["price_cents"], row["billing_day"], row["shared"], row["received_cents"]) == \
        ("Prueba Max", 2000, 31, 1, 500)

    # baja
    gone = client.post(f"/suscripciones/{row['id']}/eliminar", follow_redirects=False)
    assert gone.status_code == 303 and "toast=" in gone.headers["location"]
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM subscriptions WHERE id = ?", (row["id"],)).fetchone()[0] == 0


def test_subscription_create_invalid(client):
    r = client.post("/suscripciones/nueva", data={"name": "", "price": "10"})
    assert r.status_code == 422
    assert "Falta el nombre o el precio" in r.text


# ───────────────────────── pagos aplazados ─────────────────────────

def test_deferred_plan_create_toggle_delete(client):
    from app import db, repo

    r = client.post("/aplazados/nuevo", follow_redirects=False, data={
        "name": "Portátil", "provider": "Klarna", "total": "1.000,00", "count": "3",
        "first_date": date.today().isoformat(), "account": "Boursobank", "already_paid": "1",
    })
    assert r.status_code == 303 and urlsplit(r.headers["location"]).path == "/aplazados"
    plan = next(p for p in repo.load_plans() if p["name"] == "Portátil")
    assert [i["amount_cents"] for i in plan["installments"]] == [33333, 33333, 33334]
    assert plan["paid_count"] == 1 and plan["pending_cents"] == 66667
    assert "Portátil" in client.get("/aplazados").text

    first = plan["installments"][0]["id"]
    assert client.post(f"/aplazados/cuota/{first}/alternar", follow_redirects=False).status_code == 303
    plan = next(p for p in repo.load_plans() if p["name"] == "Portátil")
    assert plan["paid_count"] == 0

    bad = client.post("/aplazados/nuevo", data={"name": "X", "total": "", "count": "3", "first_date": "2026-01-01"})
    assert bad.status_code == 422 and 'role="alert"' in bad.text

    assert client.post(f"/aplazados/{plan['id']}/eliminar", follow_redirects=False).status_code == 303
    assert all(p["name"] != "Portátil" for p in repo.load_plans())
    with db.connect() as con:
        assert con.execute("SELECT COUNT(*) FROM deferred_installments WHERE plan_id = ?",
                           (plan["id"],)).fetchone()[0] == 0


# ───────────────────────── repo: movimientos y saldos ─────────────────────────

def balances():
    from app import repo
    return {a["key"]: a["balance_cents"] for a in repo.accounts()}


def test_add_transaction_keeps_balances(empty_db):
    from app import repo

    assert balances() == {"revolut": 0, "swile": 0, "boursobank": 0, "lep": 0, "livret_a": 0}

    salary = repo.add_transaction("boursobank", 180000, "Nómina", kind="ingreso")
    assert balances()["boursobank"] == 180000

    # el signo se normaliza según el tipo: un gasto siempre resta
    coffee = repo.add_transaction("boursobank", 450, "Café", category="comida")
    assert repo.transaction(coffee)["amount_cents"] == -450
    assert balances()["boursobank"] == 180000 - 450

    # traspaso: una sola fila, dos saldos
    transfer = repo.add_transfer("boursobank", "revolut", 4500, description="Semana Revolut")
    b = balances()
    assert b["boursobank"] == 180000 - 450 - 4500 and b["revolut"] == 4500
    assert sum(b.values()) == 180000 - 450
    assert repo.count_transactions() == 3

    row = repo.transaction(transfer)
    assert row["kind"] == "traspaso" and row["amount_cents"] == -4500 and row["counterpart_key"] == "revolut"
    # visto desde Revolut entra dinero; desde Boursobank sale
    assert [t["signed_cents"] for t in repo.transactions(account="revolut")] == [4500]
    assert repo.transactions(account="boursobank", kind="traspaso")[0]["signed_cents"] == -4500

    # los traspasos no son gasto ni ingreso
    assert repo.spend_total() == 450
    assert repo.income_total() == 180000
    assert repo.spend_by_account()["boursobank"] == 450 and repo.spend_by_account()["revolut"] == 0
    comida = next(c for c in repo.spend_by_category() if c["key"] == "comida")
    assert comida["spent_cents"] == 450 and comida["count"] == 1

    # editar: cambia importe y cuenta, los saldos siguen cuadrando
    assert repo.update_transaction(coffee, amount_cents=1000, account="revolut")
    b = balances()
    assert b["boursobank"] == 180000 - 4500 and b["revolut"] == 4500 - 1000

    # convertir el traspaso en gasto deja de sumar en Revolut
    assert repo.update_transaction(transfer, kind="gasto", category="otros")
    b = balances()
    assert b["revolut"] == -1000 and b["boursobank"] == 180000 - 4500

    # borrar lo deshace todo
    for tx in (transfer, coffee, salary):
        assert repo.delete_transaction(tx)
    assert set(balances().values()) == {0}
    assert repo.delete_transaction(salary) is False
    assert repo.update_transaction(999999, description="x") is False

    with pytest.raises(ValueError):
        repo.add_transfer("revolut", "revolut", 100)
    with pytest.raises(ValueError):
        repo.add_transaction("no-existe", 100)
    with pytest.raises(ValueError):
        repo.add_transaction("revolut", 0)
    assert set(balances().values()) == {0}


def test_transaction_filters(empty_db):
    from app import repo

    today = date.today()
    repo.add_transaction("revolut", 1200, "Carrefour City", when=today, category="comida")
    repo.add_transaction("revolut", 800, "Cinéma UGC", when=today - timedelta(days=3), category="ocio", note="con Ana")
    repo.add_transaction("swile", 950, "Pokawa", when=today - timedelta(days=40), category="comida")
    repo.add_transaction("revolut", 300, "Sin clasificar", when=today)

    assert [t["description"] for t in repo.transactions(search="carrefour")] == ["Carrefour City"]
    assert [t["description"] for t in repo.transactions(search="ana")] == ["Cinéma UGC"]
    assert len(repo.transactions(category="comida")) == 2
    assert len(repo.transactions(category=repo.NO_CATEGORY)) == 1
    assert len(repo.transactions(account="swile")) == 1
    assert len(repo.transactions(start=today - timedelta(days=5), end=today)) == 3
    assert len(repo.transactions(limit=2)) == 2 and len(repo.transactions(limit=2, offset=2)) == 2
    first = repo.transactions(limit=1)[0]
    assert first["day"] == today and first["account_key"] == "revolut" and first["icon"]
    days = repo.daily_spend(today - timedelta(days=3), today)
    assert len(days) == 4 and days[0]["spent_cents"] == 800 and days[-1]["spent_cents"] == 1500


def test_withdrawals(empty_db):
    from app import repo

    repo.set_balance("lep", 500000)
    wid = repo.add_withdrawal("lep", 32000, "Dentista", expects_refund=True, refund_expected_cents=22400)
    b = balances()
    assert b["lep"] == 500000 - 32000 and b["boursobank"] == 32000
    w = repo.withdrawal(wid)
    assert w["status"] == "pendiente" and w["pending_cents"] == 22400
    assert repo.pending_refunds_cents() == 22400
    assert repo.savings_flow()["out_cents"] == 32000

    assert repo.register_withdrawal_refund(wid, 10000)
    assert repo.withdrawal(wid)["status"] == "parcial"
    assert repo.register_withdrawal_refund(wid, 12400)
    w = repo.withdrawal(wid)
    assert w["status"] == "reembolsado" and w["refunded_day"] == date.today() and w["pending_cents"] == 0
    assert balances()["boursobank"] == 32000 + 22400
    assert repo.refunds_total() == 22400

    assert repo.update_withdrawal(wid, amount_cents=30000, reason="Dentista (2 visitas)")
    assert balances()["lep"] == 500000 - 30000

    assert repo.delete_withdrawal(wid)
    assert balances() == {"revolut": 0, "swile": 0, "boursobank": 0, "lep": 500000, "livret_a": 0}
    assert repo.withdrawals() == [] and repo.count_transactions() == 0


def test_settings(empty_db):
    from app import repo

    assert repo.get_cents("salary_cents") == 180000 and repo.get_int("payday") == 28
    assert repo.get_setting("anthropic_api_key") == "" and repo.get_setting("no_existe", "x") == "x"
    repo.set_cents("mom_cents", 25000)
    repo.set_setting("anthropic_model", "modelo")
    assert repo.get_cents("mom_cents") == 25000 and repo.all_settings()["anthropic_model"] == "modelo"
    start, end = repo.pay_period(date(2026, 12, 20))
    assert (start, end) == (date(2026, 11, 28), date(2026, 12, 27))
    assert repo.pay_period(date(2026, 12, 28))[0] == date(2026, 12, 28)


# ───────────────────────── datos de ejemplo ─────────────────────────

def test_demo_data_shape(demo_db):
    from app import repo

    assert repo.has_demo()
    assert [a["key"] for a in repo.accounts()] == ["revolut", "swile", "boursobank", "lep", "livret_a"]
    assert [c["name"] for c in repo.categories()] == ["Comida", "Suscripciones", "Transporte", "Ocio", "Hogar",
                                                       "Ropa", "Salud", "Familia", "Otros"]
    b = balances()
    assert b["revolut"] >= 0 and b["swile"] >= 0 and b["boursobank"] > 0
    assert repo.savings_total() == b["lep"] + b["livret_a"] == 940000 + 125000
    assert repo.account("swile")["monthly_allowance_cents"] is None      # la recarga la pone cada dueño

    txs = repo.transactions()
    assert len(txs) > 60
    assert min(t["day"] for t in txs if t["account_key"] == "revolut") >= date.today() - timedelta(days=59)
    assert all(t["is_demo"] == 1 for t in txs)
    assert max(t["day"] for t in txs) <= date.today()

    subs, total_net, total_received, _fetched, missing_fx, _rates = repo.load_subscriptions()
    assert len(subs) == 6 and not missing_fx and total_received == 2900
    assert {s["currency"] for s in subs} >= {"TRY", "ARS", "EUR"}
    assert any(s["refund_pct"] == 50 for s in subs) and any(s["price_cents"] == 1399 for s in subs)

    plans = repo.load_plans()
    assert len(plans) == 1 and len(plans[0]["installments"]) == 3 and plans[0]["paid_count"] == 1

    ws = repo.withdrawals()
    assert sorted(w["status"] for w in ws) == ["pendiente", "reembolsado"]

    contributions = repo.savings_contributions(8)
    assert sum(1 for c in contributions if c["in_cents"] == 60000) == 6
    assert contributions[-1]["balance_cents"] == repo.savings_total()

    summary = repo.month_summary()
    assert summary["spent_cents"] == sum(summary["by_account"].values()) > 0
    # El gastado es neto: los reembolsos del mes (aquí, el de la mutua, sin categoría) restan.
    assert sum(c["gross_cents"] - c["refunds_cents"] for c in summary["by_category"]) == summary["spent_cents"]
    assert summary["gross_cents"] - summary["refunds_cents"] == summary["spent_cents"]

    r = repo.reparto()
    assert set(r) == {"start", "end", "salary", "mom", "savings", "revolut"}
    assert r["salary"]["expected_cents"] == 180000 and r["revolut"]["weekly_cents"] == 4000


def test_colchon_real(demo_db):
    from app import repo

    today = date.today()
    c = repo.colchon_real(today)
    assert c["balance_cents"] == repo.account("boursobank")["balance_cents"]
    assert c["colchon_cents"] == c["balance_cents"] - c["subs_due_cents"] - c["deferred_due_cents"]
    assert all(s["account"] == "Boursobank" and s["next"].month == today.month for s in c["subs_due"])
    assert c["deferred_due_cents"] == 5999 and len(c["installments_due"]) == 1

    # a día 1 faltan por cobrarse las suscripciones de Boursobank; la que se cobra ese mismo día
    # (el abono de transporte) ya está apuntada como movimiento, así que no se resta otra vez
    first = today.replace(day=1)
    total, due = repo.subscription_charges_due("Boursobank", first)
    assert total == 299 + 1399 and [s["name"] for s in due] == ["iCloud+ 200 GB", "Móvil Free"]
    assert c["missing_fx"] is False and c["missing_fx_names"] == []
    # una cuota pagada deja de restar
    inst = c["installments_due"][0]["id"]
    from app import db
    with db.connect() as con:
        con.execute("UPDATE deferred_installments SET paid = 1 WHERE id = ?", (inst,))
    assert repo.colchon_real(today)["deferred_due_cents"] == 0


def test_clear_and_reload_demo(demo_db):
    from app import repo, seed

    real = repo.add_transaction("revolut", 990, "Gasto real", category="otros")
    before = balances()["revolut"]
    seed.clear_demo()
    assert not repo.has_demo()
    assert balances() == {"revolut": -990, "swile": 0, "boursobank": 0, "lep": 0, "livret_a": 0}
    assert [t["id"] for t in repo.transactions()] == [real]
    assert repo.load_subscriptions()[0] == [] and repo.load_plans() == [] and repo.withdrawals() == []
    assert all(c["monthly_limit_cents"] is None for c in repo.categories())

    seed.load_demo()
    seed.load_demo()      # cargar dos veces no duplica
    assert repo.has_demo() and balances()["revolut"] == before
    assert len(repo.load_subscriptions()[0]) == 6
    assert seed.seed_if_empty() is False


# ───────────────────────── esquema y utilidades ─────────────────────────

def test_migrates_old_database(db_path):
    from app import db

    con = sqlite3.connect(db_path)
    con.executescript("""
        CREATE TABLE subscriptions (id INTEGER PRIMARY KEY, name TEXT NOT NULL, price_cents INTEGER NOT NULL,
            currency TEXT NOT NULL DEFAULT 'EUR', country TEXT NOT NULL DEFAULT 'FR',
            billing_day INTEGER NOT NULL DEFAULT 1, account TEXT NOT NULL DEFAULT 'Revolut',
            shared INTEGER NOT NULL DEFAULT 0, platform TEXT, received_cents INTEGER NOT NULL DEFAULT 0,
            refund_pct INTEGER NOT NULL DEFAULT 0, created_at TEXT NOT NULL DEFAULT (datetime('now')));
        CREATE TABLE deferred_plans (id INTEGER PRIMARY KEY, name TEXT NOT NULL,
            provider TEXT NOT NULL DEFAULT 'Klarna', total_cents INTEGER NOT NULL,
            account TEXT NOT NULL DEFAULT 'Revolut', created_at TEXT NOT NULL DEFAULT (datetime('now')));
        INSERT INTO subscriptions (name, price_cents) VALUES ('Vieja', 999);
    """)
    con.commit()
    con.close()

    db.init()
    db.init()   # idempotente
    with db.connect() as con:
        assert con.execute("SELECT name, is_demo FROM subscriptions").fetchone()[:] == ("Vieja", 0)
        assert "is_demo" in {r["name"] for r in con.execute("PRAGMA table_info(deferred_plans)")}
        tables = {r["name"] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    assert {"accounts", "categories", "transactions", "savings_withdrawals", "settings", "chat_messages",
            "subscriptions", "deferred_plans", "deferred_installments", "fx_rates"} <= tables


def test_parse_cents_and_filters(empty_db):
    from app.web import (dia_relativo, eur, eur_short, eur_signed, fecha_corta, fmt, parse_cents,
                         parse_cents_or, parse_int, with_toast)

    assert parse_cents("449,90") == 44990
    assert parse_cents("449.90") == 44990
    assert parse_cents("12.900,00") == 1290000
    assert parse_cents("1.500") == 150000
    assert parse_cents("13,99 €") == 1399
    with pytest.raises(ValueError):
        parse_cents("")
    assert parse_cents_or("", None) is None and parse_int("x", 7) == 7 and parse_int(" 12 ") == 12

    assert fmt(123456) == "1.234,56" and eur(-1850) == "-18,50 €"
    assert eur_signed(1200) == "+12,00 €" and eur_signed(-1850) == "-18,50 €" and eur_signed(0) == "0,00 €"
    assert eur_short(180000) == "1.800 €" and eur_short(1399) == "13,99 €"
    assert fecha_corta(date(2026, 12, 20)) == "20 dic" and fecha_corta("2026-01-05") == "5 ene"
    today = date(2026, 12, 20)
    assert dia_relativo(today, today) == "Hoy" and dia_relativo(date(2026, 12, 19), today) == "Ayer"
    assert dia_relativo("2026-12-14", today) == "lun 14 dic"

    assert with_toast("/a", "Hola qué tal").startswith("/a?toast=Hola+qu%C3%A9+tal&toast_sig=")
    assert with_toast("/a?x=1&toast=viejo&toast_sig=zz", "Nuevo", "error").startswith(
        "/a?x=1&toast=Nuevo&toast_kind=error&toast_sig=")
    assert with_toast("/a", None) == "/a"
