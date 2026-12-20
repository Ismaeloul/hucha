"""Datos de ejemplo de Hucha.

* `ensure_accounts()`  crea las cinco cuentas si faltan (no son datos de ejemplo).
* `seed_if_empty()`    lo llama el arranque: carga el ejemplo solo si no hay cuentas.
* `load_demo()`        (re)carga los datos de ejemplo; todas las filas llevan is_demo = 1.
* `clear_demo()`       borra todo lo que sea de ejemplo y deja los saldos como si nunca hubiera existido.

Lo que el usuario ya ha hecho suyo sobrevive a `clear_demo()`: un saldo fijado
con `repo.set_balance` (la cuenta queda «fijada» y no se le resta nada), un
límite de categoría puesto con `repo.set_category_limit` y una suscripción de
ejemplo que haya editado y guardado (deja de ser de ejemplo).

Las fechas son relativas a hoy. El generador usa una semilla fija, así que el
mismo día produce siempre los mismos datos.
"""
from __future__ import annotations

import calendar
import json
import random
from datetime import date, timedelta

from . import db
from .repo import DEMO_STATE_KEY, add_months

# (key, name, kind, monthly_allowance_cents, connection)
ACCOUNTS = [
    ("revolut", "Revolut", "pago", None, "enable_banking"),
    ("swile", "Swile", "tickets", None, "swile"),
    ("boursobank", "Boursobank", "nomina", None, "enable_banking"),
    ("lep", "LEP", "ahorro", None, "manual"),
    ("livret_a", "Livret A", "ahorro", None, "manual"),
]

# El ajuste interno DEMO_STATE_KEY ('demo_state') guarda en JSON lo necesario para deshacer el
# ejemplo: {"openings": {cuenta: saldo inicial}, "limits": {categoría: límite que puso el ejemplo},
#           "pinned": [cuentas cuyo saldo ha fijado el usuario]}
# Reparto mensual de los datos de ejemplo: cifras redondas INVENTADAS (no son las de nadie).
# Se ponen como ajustes solo si el dueño aún no ha configurado su reparto (nómina a 0) y se
# quitan con los datos de ejemplo si siguen tal cual.
DEMO_REPARTO = {"salary_cents": 180000, "mom_cents": 15000, "savings_cents": 60000,
                "revolut_weekly_cents": 4000, "swile_monthly_cents": 20000, "payday": 25}
DEMO_LIMITS = {"comida": 30000, "suscripciones": 11000, "transporte": 12000, "ocio": 6000, "ropa": 5000}

# Saldos de partida (60 días atrás) de las cuentas que se simulan hacia delante,
# y saldos finales de las que se calculan hacia atrás.
OPENING = {"revolut": 4120, "swile": 5230}
TARGET = {"boursobank": 38640, "lep": 940000, "livret_a": 125000}

# name, price_cents, currency, country, billing_day, account, shared, platform, received_cents,
# refund_pct, eur_aprox_cents, categoría del cargo
SUBSCRIPTIONS = [
    ("Netflix", 22999, "TRY", "TR", 12, "Revolut", 1, "Spliiit", 900, 0, 465, "suscripciones"),
    ("YouTube Premium", 519900, "ARS", "AR", 5, "Revolut", 1, "Sharesub", 600, 0, 315, "suscripciones"),
    ("Spotify Familiar", 2099, "EUR", "FR", 18, "Revolut", 1, "Spliiit", 1400, 0, 2099, "suscripciones"),
    ("iCloud+ 200 GB", 299, "EUR", "FR", 3, "Boursobank", 0, None, 0, 0, 299, "suscripciones"),
    ("Abono transporte", 9800, "EUR", "FR", 1, "Boursobank", 0, None, 0, 50, 9800, "transporte"),
    ("Móvil Free", 1399, "EUR", "FR", 22, "Boursobank", 0, None, 0, 0, 1399, "suscripciones"),
]

# Tipos aproximados para que el ejemplo funcione sin red; se sustituyen en cuanto hay conexión.
FALLBACK_RATES = {"EUR": 1.0, "TRY": 49.5, "ARS": 1650.0, "USD": 1.08, "GBP": 0.86, "INR": 96.0,
                  "BRL": 6.3, "NGN": 1750.0, "EGP": 55.0, "PKR": 310.0, "UAH": 46.0}

# comercio, categoría, mínimo, máximo (céntimos)
REVOLUT_MERCHANTS = [
    ("Carrefour City", "comida", 350, 1290), ("Lidl", "comida", 380, 1180),
    ("Boulangerie Paul", "comida", 180, 640), ("Mercadona", "comida", 420, 1350),
    ("Monoprix", "hogar", 420, 1490), ("Action", "hogar", 300, 1100),
    ("Bolt", "transporte", 590, 1190), ("SNCF Connect", "transporte", 700, 1900),
    ("Cinéma UGC", "ocio", 790, 1290), ("Bar Le Central", "ocio", 450, 1400),
    ("Fnac", "ocio", 599, 1599), ("Zara", "ropa", 1295, 2595), ("Decathlon", "ropa", 600, 1800),
    ("Pharmacie Lafayette", "salud", 390, 1290), ("Amazon", "otros", 499, 1899),
    ("Tabac Presse", "otros", 200, 650),
]
SWILE_LUNCH = ["Boulangerie Paul", "Pokawa", "Sushi Shop", "Bistrot du Coin", "Prêt à Manger",
               "Bagelstein", "Uber Eats", "La Mie Câline"]
SWILE_GROCERY = ["Franprix", "Carrefour Market", "Picard", "Monop'"]


def ensure_accounts(con=None) -> None:
    """Crea las cinco cuentas (a 0 €) si no existen. Idempotente."""
    own = con is None
    con = con or db.connect()
    try:
        for sort, (key, name, kind, allowance, connection) in enumerate(ACCOUNTS):
            con.execute(
                "INSERT OR IGNORE INTO accounts (key, name, kind, monthly_allowance_cents, connection, sort)"
                " VALUES (?,?,?,?,?,?)", (key, name, kind, allowance, connection, sort))
        if own:
            con.commit()
    finally:
        if own:
            con.close()


def seed_if_empty() -> bool:
    """Carga los datos de ejemplo si todavía no hay ninguna cuenta. Devuelve True si los cargó."""
    with db.connect() as con:
        empty = con.execute("SELECT COUNT(*) FROM accounts").fetchone()[0] == 0
    if empty:
        load_demo()
    return empty


def _payday(year: int, month: int, payday: int) -> date:
    return date(year, month, min(payday, calendar.monthrange(year, month)[1]))


def _build(today: date, payday: int, plan: dict[str, int] | None = None) -> tuple[list[dict], dict[str, int]]:
    """Genera los movimientos de ejemplo. Devuelve (movimientos, saldo inicial simulado).
    `plan`: el reparto con el que se pintan (por defecto el inventado, DEMO_REPARTO)."""
    plan = {**DEMO_REPARTO, **(plan or {})}
    salary, mom, savings = plan["salary_cents"], plan["mom_cents"], plan["savings_cents"]
    weekly, swile = plan["revolut_weekly_cents"], plan["swile_monthly_cents"]
    rng = random.Random(20261220)
    txs: list[dict] = []

    def tx(day: date, account: str, cents: int, description: str, kind: str = "gasto",
           category: str | None = None, counterpart: str | None = None, external_id: str | None = None):
        txs.append({"day": day, "account": account, "cents": cents, "description": description,
                    "kind": kind, "category": category, "counterpart": counterpart,
                    "external_id": external_id})

    balance = dict(OPENING)
    start = today - timedelta(days=59)
    for offset in range(60):
        d = start + timedelta(days=offset)
        last_day = calendar.monthrange(d.year, d.month)[1]

        if d.day == 1:
            tx(d, "swile", swile, "Recarga mensual Swile", "ingreso")
            balance["swile"] += swile
        if d.day == min(payday, last_day):
            tx(d, "boursobank", salary, "Nómina", "ingreso")
            tx(d, "boursobank", mom, "Transferencia a Mamá", "gasto", "familia")
            tx(d, "boursobank", savings, "Ahorro del mes", "traspaso", counterpart="lep")
        if d.weekday() == 0:
            tx(d, "boursobank", weekly, "Semana Revolut", "traspaso", counterpart="revolut")
            balance["revolut"] += weekly

        for (name, _price, _cur, _country, bill_day, account, shared, platform, received,
             _refund, eur, cat) in SUBSCRIPTIONS:
            if d.day == min(bill_day, last_day):
                key = account.lower()
                tx(d, key, eur, name, "gasto", cat)
                if key in balance:
                    balance[key] -= eur
                if shared and received:
                    tx(d, "revolut", received, f"{platform} · {name}", "reembolso")
                    balance["revolut"] += received

        # Revolut: la tarjeta del día a día (con su traspaso semanal)
        for chance in (0.5, 0.12):
            if rng.random() < chance:
                name, cat, lo, hi = rng.choice(REVOLUT_MERCHANTS)
                cents = rng.randrange(lo, hi + 1, 5)
                if balance["revolut"] - cents >= 1000:   # deja margen para las suscripciones
                    tx(d, "revolut", cents, name, "gasto", cat)
                    balance["revolut"] -= cents

        # Swile: solo comida, máximo 25 € al día
        if d.weekday() < 5 and rng.random() < 0.75:
            cents = rng.randrange(750, 1391, 10)
            if balance["swile"] - cents >= 0:
                tx(d, "swile", cents, rng.choice(SWILE_LUNCH), "gasto", "comida")
                balance["swile"] -= cents
        elif d.weekday() == 5 and rng.random() < 0.6:
            cents = rng.randrange(1400, 2491, 10)
            if balance["swile"] - cents >= 0:
                tx(d, "swile", cents, rng.choice(SWILE_GROCERY), "gasto", "comida")
                balance["swile"] -= cents

    # Aportaciones al ahorro más antiguas, hasta sumar seis meses
    contributions = sum(1 for t in txs if t["kind"] == "traspaso" and t["counterpart"] == "lep")
    month = today.replace(day=1)
    for _ in range(12):
        if contributions >= 6:
            break
        d = _payday(month.year, month.month, payday)
        if d < start:
            tx(d, "boursobank", savings, "Ahorro del mes", "traspaso", counterpart="lep")
            contributions += 1
        month = add_months(month, -1)

    return txs, balance


def load_demo(today: date | None = None) -> None:
    """Carga los datos de ejemplo (borrando antes los que hubiera)."""
    today = today or date.today()
    db.init()
    clear_demo()
    with db.connect() as con:
        ensure_accounts(con)
        acc = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
        cat = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM categories")}
        # ── reparto: si el dueño aún no ha puesto el suyo (nómina a 0), el ejemplo trae uno inventado
        current = {r["key"]: r["value"] for r in con.execute(
            "SELECT key, value FROM settings WHERE key IN (%s)" % ",".join("?" * len(db.REPARTO_SETTINGS)),
            db.REPARTO_SETTINGS)}
        reparto = {}
        if not str(current.get("salary_cents") or "0").strip("0"):
            reparto = {key: str(value) for key, value in DEMO_REPARTO.items()}
            for key, value in reparto.items():
                con.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value = excluded.value", (key, value))
            con.execute("UPDATE accounts SET monthly_allowance_cents = ? WHERE key = 'swile'"
                        " AND monthly_allowance_cents IS NULL", (DEMO_REPARTO["swile_monthly_cents"],))
            current.update(reparto)

        def number(key: str) -> int:
            text = str(current.get(key) or "")
            return int(text) if text.isdigit() else DEMO_REPARTO[key]

        plan = {key: number(key) for key in DEMO_REPARTO}
        payday = max(1, min(31, plan["payday"]))

        txs, _ = _build(today, payday, plan)

        # ── compra a plazos con Klarna: 3 cuotas, 1 pagada, la segunda vence este mes
        month_end = today.replace(day=calendar.monthrange(today.year, today.month)[1])
        second = min(today + timedelta(days=6), month_end)
        dues = [add_months(second, -1), second, add_months(second, 1)]
        plan_id = con.execute(
            "INSERT INTO deferred_plans (name, provider, total_cents, account, is_demo) VALUES (?,?,?,?,1)",
            ("Auriculares Sony", "Klarna", 17997, "Boursobank")).lastrowid
        for n, due in enumerate(dues):
            con.execute(
                "INSERT INTO deferred_installments (plan_id, due_date, amount_cents, paid) VALUES (?,?,?,?)",
                (plan_id, due.isoformat(), 5999, 1 if n == 0 else 0))
        txs.append({"day": dues[0], "account": "boursobank", "cents": 5999,
                    "description": "Klarna · Auriculares Sony", "kind": "gasto", "category": "ocio",
                    "counterpart": None, "external_id": None})

        # ── retiradas del ahorro: una ya reembolsada y otra pendiente
        dentist_day, dentist_back = today - timedelta(days=45), today - timedelta(days=18)
        glasses_day = today - timedelta(days=9)
        w1 = con.execute(
            "INSERT INTO savings_withdrawals (account_id, date, amount_cents, reason, expects_refund,"
            " refund_expected_cents, refund_received_cents, refunded_at, is_demo) VALUES (?,?,?,?,1,?,?,?,1)",
            (acc["lep"], dentist_day.isoformat(), 32000, "Dentista", 22400, 22400,
             dentist_back.isoformat())).lastrowid
        w2 = con.execute(
            "INSERT INTO savings_withdrawals (account_id, date, amount_cents, reason, expects_refund,"
            " refund_expected_cents, refund_received_cents, refunded_at, is_demo) VALUES (?,?,?,?,1,?,0,NULL,1)",
            (acc["lep"], glasses_day.isoformat(), 18000, "Gafas nuevas", 12000)).lastrowid
        extra = [
            (dentist_day, "lep", 32000, "Retirada · Dentista", "traspaso", None, "boursobank", f"retirada:{w1}"),
            (dentist_day, "boursobank", 32000, "Dentista Dr. Martin", "gasto", "salud", None, None),
            (dentist_back, "boursobank", 22400, "Reembolso · Dentista", "reembolso", None, None,
             f"reembolso:{w1}:demo"),
            (glasses_day, "lep", 18000, "Retirada · Gafas nuevas", "traspaso", None, "boursobank",
             f"retirada:{w2}"),
            (glasses_day, "boursobank", 18000, "Óptica Krys", "gasto", "salud", None, None),
        ]
        for day, account, cents, description, kind, category, counterpart, external_id in extra:
            txs.append({"day": day, "account": account, "cents": cents, "description": description,
                        "kind": kind, "category": category, "counterpart": counterpart,
                        "external_id": external_id})

        # ── movimientos
        effect = {key: 0 for key in acc}
        txs.sort(key=lambda t: t["day"])
        for t in txs:
            amount = t["cents"] if t["kind"] in ("ingreso", "reembolso") else -t["cents"]
            con.execute(
                "INSERT INTO transactions (account_id, date, description, amount_cents, category_id, kind,"
                " counterpart_account_id, external_id, is_demo) VALUES (?,?,?,?,?,?,?,?,1)",
                (acc[t["account"]], t["day"].isoformat(), t["description"], amount,
                 cat.get(t["category"]) if t["category"] else None, t["kind"],
                 acc[t["counterpart"]] if t["counterpart"] else None, t["external_id"]))
            effect[t["account"]] += amount
            if t["kind"] == "traspaso" and t["counterpart"]:
                effect[t["counterpart"]] -= amount

        # ── saldos: unos se simulan hacia delante y otros se ajustan a un saldo final creíble
        openings = {}
        for key in acc:
            openings[key] = OPENING[key] if key in OPENING else TARGET.get(key, 0) - effect[key]
            con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
                        (openings[key] + effect[key], acc[key]))

        # ── suscripciones
        for (name, price, currency, country, bill_day, account, shared, platform, received,
             refund, _eur, _cat) in SUBSCRIPTIONS:
            con.execute(
                "INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account,"
                " shared, platform, received_cents, refund_pct, is_demo) VALUES (?,?,?,?,?,?,?,?,?,?,1)",
                (name, price, currency, country, bill_day, account, shared, platform, received, refund))

        # ── límites de categoría de ejemplo (solo donde no había uno)
        limits = {}
        for key, cents in DEMO_LIMITS.items():
            changed = con.execute(
                "UPDATE categories SET monthly_limit_cents = ? WHERE key = ? AND monthly_limit_cents IS NULL",
                (cents, key)).rowcount
            if changed:
                limits[key] = cents

        # ── tipos de cambio aproximados si nunca se han descargado
        if con.execute("SELECT COUNT(*) FROM fx_rates").fetchone()[0] == 0:
            con.executemany(
                "INSERT INTO fx_rates (currency, per_eur, fetched_at) VALUES (?, ?, '2000-01-01T00:00:00')",
                list(FALLBACK_RATES.items()))

        con.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (DEMO_STATE_KEY, json.dumps({"openings": openings, "limits": limits, "pinned": [],
                                         "reparto": reparto})))


def clear_demo() -> None:
    """Borra todos los datos de ejemplo.

    Resta de cada cuenta lo que el ejemplo aportaba a su saldo (saldo inicial
    de ejemplo + efecto de los movimientos de ejemplo que queden), de modo que
    los movimientos reales que hayas añadido siguen cuadrando. Las cuentas, las
    categorías y los ajustes se conservan.

    Excepciones, para no pisar lo que ya es del usuario:
    * una cuenta cuyo saldo se fijó a mano (`repo.set_balance`) mientras había
      datos de ejemplo conserva ese saldo tal cual: es el real;
    * un límite de categoría solo se quita si sigue siendo el que puso el ejemplo.
    """
    db.init()
    with db.connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (DEMO_STATE_KEY,)).fetchone()
        try:
            state = json.loads(row["value"]) if row and row["value"] else {}
        except ValueError:
            state = {}
        if not isinstance(state, dict):
            state = {}
        openings = state.get("openings") or {}
        pinned = set(state.get("pinned") or [])
        for a in con.execute("SELECT id, key FROM accounts").fetchall():
            if a["key"] in pinned:
                continue                    # saldo fijado por el usuario: ya es el real
            own = con.execute(
                "SELECT IFNULL(SUM(amount_cents), 0) FROM transactions WHERE is_demo = 1 AND account_id = ?",
                (a["id"],)).fetchone()[0]
            incoming = con.execute(
                "SELECT IFNULL(SUM(-amount_cents), 0) FROM transactions WHERE is_demo = 1"
                " AND kind = 'traspaso' AND counterpart_account_id = ?", (a["id"],)).fetchone()[0]
            delta = own + incoming + int(openings.get(a["key"], 0))
            if delta:
                con.execute("UPDATE accounts SET balance_cents = balance_cents - ? WHERE id = ?",
                            (delta, a["id"]))
        con.execute("DELETE FROM transactions WHERE is_demo = 1")
        con.execute("DELETE FROM savings_withdrawals WHERE is_demo = 1")
        con.execute("DELETE FROM subscriptions WHERE is_demo = 1")
        con.execute("DELETE FROM deferred_plans WHERE is_demo = 1")   # las cuotas caen en cascada
        limits = state.get("limits") or {}
        if not isinstance(limits, dict):    # formato antiguo: lista de claves
            limits = {key: DEMO_LIMITS.get(key) for key in limits}
        for key, cents in limits.items():
            con.execute(
                "UPDATE categories SET monthly_limit_cents = NULL WHERE key = ? AND monthly_limit_cents IS ?",
                (key, cents))
        # El reparto inventado del ejemplo se va con él (solo las cifras que sigan siendo las suyas)
        reparto = state.get("reparto") or {}
        if isinstance(reparto, dict):
            for key, value in reparto.items():
                if key in db.REPARTO_SETTINGS:
                    con.execute("UPDATE settings SET value = ? WHERE key = ? AND value = ?",
                                (db.DEFAULT_SETTINGS[key], key, str(value)))
            if reparto.get("swile_monthly_cents"):
                con.execute("UPDATE accounts SET monthly_allowance_cents = NULL WHERE key = 'swile'"
                            " AND monthly_allowance_cents = ?", (int(reparto["swile_monthly_cents"]),))
        con.execute("DELETE FROM settings WHERE key = ?", (DEMO_STATE_KEY,))
