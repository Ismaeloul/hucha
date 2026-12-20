"""Próximos pagos: lo que se va a cobrar esta semana y la que viene.

Suscripciones y cuotas de compras a plazos SIN pagar cuyo día cae entre hoy y el
domingo de la semana que viene (semanas de lunes a domingo), aunque ese día sea ya
del mes siguiente. Las cuotas sin pagar de fecha pasada salen aparte, como vencidas.

Las funciones de fechas (`ventana`, `dia_de_cobro`, `cuando`) y `montar` son puras:
reciben el día de hoy y listas de diccionarios, no leen la base de datos ni el reloj.
`cargar` es lo único que lee (suscripciones, planes, saldos y el ajuste del aviso).

Tres importes por pago, para no mezclar preguntas distintas:
  * `cents`        lo que te cuesta a ti (neto: sin lo que te devuelven ni lo que recibes
                   por compartir), como en Pagos mensuales. Es el que se enseña y se suma.
  * `charge_cents` lo que sale de la cuenta ese día (el cargo íntegro), como en «Cargos
                   pendientes este mes» y en el colchón. Es el que se compara con el saldo.
  * None en los dos = precio en otra moneda sin tipo de cambio: se lista y no se suma.
"""
from __future__ import annotations

from datetime import date, datetime, timedelta, timezone

from . import bank_sync, db, repo

AVISO_KEY = "proximos_aviso_dias"      # ajuste: con cuántos días de antelación se resalta un pago
AVISO_DEFECTO = 5
AVISO_MIN, AVISO_MAX = 1, 14
CUENTAS_CON_SALDO = ("revolut", "boursobank")     # las cuentas desde las que se paga
SALDO_BANCO_MAX_DIAS = 3     # un saldo del banco más viejo que esto ya no se da por bueno (se sincroniza cada 6 h)

DIAS = ("lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo")
DIAS_CORTOS = ("lun", "mar", "mié", "jue", "vie", "sáb", "dom")

GRUPOS = (("vencidas", "Vencidas"), ("esta", "Esta semana"), ("proxima", "La semana que viene"),
          ("despues", "Poco después"))


# ───────────────────────── fechas (puro) ─────────────────────────

def aviso_valido(value, default: int = AVISO_DEFECTO) -> int:
    """El ajuste del aviso como entero entre 1 y 14 (cualquier otra cosa = el valor por defecto)."""
    try:
        n = int(str(value).strip())
    except (TypeError, ValueError):
        return default
    return n if AVISO_MIN <= n <= AVISO_MAX else default


def ventana(today: date, aviso_dias: int = AVISO_DEFECTO) -> dict:
    """Los límites de la lista, todos incluidos:
    `esta_fin` = domingo de esta semana, `proxima_fin` = domingo de la semana que viene,
    `fin` = último día que se lista. Normalmente es `proxima_fin`; solo si el aviso es más
    largo que eso (hoy domingo y aviso de 10 días, por ejemplo) llega hasta hoy + aviso,
    para que nunca se avise de menos días de los pedidos."""
    esta_fin = today + timedelta(days=6 - today.weekday())
    proxima_fin = esta_fin + timedelta(days=7)
    aviso_fin = today + timedelta(days=aviso_dias)
    return {"inicio": today, "esta_fin": esta_fin, "proxima_fin": proxima_fin,
            "aviso_fin": aviso_fin, "fin": max(proxima_fin, aviso_fin)}


def dia_de_cobro(billing_day, today: date, trial_until: date | None = None) -> tuple[date, bool]:
    """(día del próximo cobro, es el primer cobro tras una prueba gratis).

    El próximo cobro es el primer «día `billing_day`» de hoy en adelante (hoy incluido); en un
    mes más corto se cobra su último día (el 31 en abril = día 30, en febrero = 28 o 29).
    Con periodo gratis hasta `trial_until`, hasta ese día no se cobra nada: el primer cobro es
    el primer día de cobro de `trial_until` en adelante. Misma regla que `repo.load_subscriptions`."""
    try:
        day = max(1, min(31, int(billing_day)))
    except (TypeError, ValueError):
        day = 1
    if trial_until is None:
        return repo.next_billing(day, today), False
    primero = repo.next_billing(day, trial_until)
    cobro = repo.next_billing(day, max(today, trial_until))
    return cobro, cobro == primero


def cuando(day: date, today: date) -> str:
    """'hoy', 'mañana', 'en 3 días'; hacia atrás 'ayer', 'hace 3 días'."""
    delta = (day - today).days
    if delta == 0:
        return "hoy"
    if delta == 1:
        return "mañana"
    if delta == -1:
        return "ayer"
    return f"en {delta} días" if delta > 0 else f"hace {-delta} días"


def fecha(day: date, today: date) -> str:
    """'lun 28 dic' (con el año si no es el de hoy)."""
    text = f"{DIAS_CORTOS[day.weekday()]} {day.day} {repo.MESES[day.month - 1]}"
    return text if day.year == today.year else f"{text} {day.year}"


def neto(sub: dict) -> int | None:
    """Lo que le cuesta al dueño un cobro de la suscripción (None = sin tipo de cambio)."""
    if sub.get("eur_cents") is None:
        return None
    propio = round(sub["eur_cents"] * (100 - (sub.get("refund_pct") or 0)) / 100)
    return propio - ((sub.get("received_cents") or 0) if sub.get("shared") else 0)


# ───────────────────────── la lista (puro) ─────────────────────────

def _grupo(day: date, today: date, v: dict) -> str:
    if day < today:
        return "vencidas"
    if day <= v["esta_fin"]:
        return "esta"
    return "proxima" if day <= v["proxima_fin"] else "despues"


def montar(today: date, subs: list[dict], plans: list[dict], aviso_dias: int = AVISO_DEFECTO,
           charged: set[int] | frozenset = frozenset(), balances: dict[str, int] | None = None) -> dict:
    """Arma la sección a partir de datos ya leídos.

    subs: suscripciones con `id, name, billing_day, account, eur_cents` y, si los tienen,
          `trial_day` (date), `refund_pct, shared, received_cents`.
    plans: planes con `id, name, provider, account, installments` (cada cuota con `due`,
           `amount_cents`, `paid`), ordenadas por fecha como las da `repo.load_plans`.
    charged: ids de suscripciones cuyo próximo cargo ya está apuntado (no se listan; su cobro del
             mes siguiente cuenta para `siguiente`).
    balances: {cuenta en minúsculas: saldo en céntimos} SOLO de las cuentas cuyo saldo se conoce.

    Devuelve {'ventana', 'aviso_dias', 'filas' (todas las filas, vencidas primero y luego por día),
    'grupos' [{'key', 'title', 'filas', 'cents'}] sin los vacíos, 'total_cents' (de hoy en adelante,
    neto), 'cargo_cents' (lo mismo, cargo íntegro), 'vencidas_cents', 'vencidas_count',
    'aviso_count', 'aviso_cents', 'sin_cambio', 'saldos_cortos' [{'account', 'balance_cents',
    'due_cents', 'falta_cents'}], 'hay_algo' (existe alguna suscripción o plan), 'siguiente'
    (el primer pago posterior a la ventana, o None)}."""
    v = ventana(today, aviso_dias)
    items: list[dict] = []
    despues: list[dict] = []          # candidatos a «el siguiente», ya fuera de la ventana

    for s in subs:
        day, primero = dia_de_cobro(s.get("billing_day"), today, s.get("trial_day"))
        fila = {
            "kind": "suscripcion", "id": s["id"], "title": s["name"], "day": day,
            "account": s["account"], "icon": "autorenew",
            "label": "Primer cobro tras la prueba gratis" if primero else "Suscripción",
            "first_charge": primero, "cents": neto(s), "charge_cents": s.get("eur_cents"),
            "href": "/suscripciones", "overdue": False,
        }
        if day > v["fin"]:
            despues.append(fila)
        elif s["id"] not in charged:
            items.append(fila)
        else:
            # Este cobro ya está apuntado: su siguiente cobro (un mes después, siempre fuera de la
            # ventana) sigue siendo candidato a «el siguiente».
            otro = repo.next_billing(max(1, min(31, int(s.get("billing_day") or 1))), day + timedelta(days=1))
            despues.append(fila | {"day": otro, "label": "Suscripción", "first_charge": False})

    for p in plans:
        cuotas = p.get("installments") or []
        for n, c in enumerate(cuotas, start=1):
            if c.get("paid"):
                continue
            proveedor = (p.get("provider") or "").strip()
            fila = {
                "kind": "cuota", "id": c.get("id"), "plan_id": p["id"], "title": p["name"], "day": c["due"],
                "account": p["account"], "icon": "event_repeat",
                "label": f"Cuota {n} de {len(cuotas)}" + (f" · {proveedor}" if proveedor else ""),
                "n": n, "of": len(cuotas), "provider": proveedor, "last": n == len(cuotas),
                "first_charge": False, "cents": c["amount_cents"], "charge_cents": c["amount_cents"],
                "href": f"/aplazados#plan-{p['id']}", "overdue": c["due"] < today,
            }
            (despues if c["due"] > v["fin"] else items).append(fila)

    for f in items + despues:
        delta = (f["day"] - today).days
        f["delta"] = delta
        f["when"] = cuando(f["day"], today)
        f["date_text"] = fecha(f["day"], today)
        f["group"] = _grupo(f["day"], today, v)
        f["warn"] = 0 <= delta <= aviso_dias
        # lo que sale de la cuenta es distinto de lo que te cuesta (compartida o con devolución)
        f["differs"] = f["cents"] is not None and f["cents"] != f["charge_cents"]

    # Vencidas primero (la más antigua arriba) y después por día; a igualdad, por nombre.
    items.sort(key=lambda f: (0 if f["overdue"] else 1, f["day"], f["title"].lower()))
    futuros = [f for f in items if not f["overdue"]]
    vencidas = [f for f in items if f["overdue"]]
    avisados = [f for f in futuros if f["warn"]]

    grupos = []
    for key, title in GRUPOS:
        filas = [f for f in items if f["group"] == key]
        if filas:
            grupos.append({"key": key, "title": title, "filas": filas,
                           "cents": sum(f["cents"] or 0 for f in filas)})

    # Saldo corto: lo que sale de cada cuenta en los días del aviso frente a su saldo conocido.
    cortos = []
    por_cuenta: dict[str, int] = {}
    for f in avisados:
        por_cuenta[f["account"].lower()] = por_cuenta.get(f["account"].lower(), 0) + (f["charge_cents"] or 0)
    for cuenta, sale in sorted(por_cuenta.items()):
        saldo = (balances or {}).get(cuenta)
        if saldo is not None and sale > saldo:
            nombre = next(f["account"] for f in avisados if f["account"].lower() == cuenta)
            cortos.append({"account": nombre, "balance_cents": saldo, "due_cents": sale,
                           "falta_cents": sale - saldo})

    despues.sort(key=lambda f: (f["day"], f["title"].lower()))
    return {
        "ventana": v, "aviso_dias": aviso_dias, "filas": items, "grupos": grupos,
        "total_cents": sum(f["cents"] or 0 for f in futuros),
        "cargo_cents": sum(f["charge_cents"] or 0 for f in futuros),
        "vencidas_cents": sum(f["cents"] or 0 for f in vencidas), "vencidas_count": len(vencidas),
        "aviso_count": len(avisados), "aviso_cents": sum(f["cents"] or 0 for f in avisados),
        "sin_cambio": any(f["charge_cents"] is None for f in futuros),
        "saldos_cortos": cortos,
        "hay_algo": bool(subs or plans),
        "siguiente": despues[0] if despues else None,
    }


# ───────────────────────── lectura ─────────────────────────

def aviso_dias() -> int:
    return aviso_valido(repo.get_setting(AVISO_KEY, str(AVISO_DEFECTO)))


def saldos_del_banco_al_dia(now: datetime | None = None) -> set[str]:
    """Cuentas cuyo saldo dio el banco hace `SALDO_BANCO_MAX_DIAS` días o menos y cuya conexión
    sigue en pie. Con el permiso caducado o la sincronización fallando el último saldo puede
    tener semanas: decir «faltan X» con él sería afirmar algo que Hucha ya no sabe."""
    now = now or bank_sync._now()
    out = set()
    with db.connect() as con:
        filas = con.execute(
            "SELECT b.hucha_account AS cuenta, b.balance_at FROM bank_accounts b"
            " JOIN bank_connections c ON c.id = b.connection_id"
            " WHERE b.hucha_account IS NOT NULL AND b.balance_at IS NOT NULL AND c.status = 'conectada'").fetchall()
    for f in filas:
        try:
            visto = datetime.fromisoformat(f["balance_at"])
        except (TypeError, ValueError):
            continue
        if visto.tzinfo is None:
            visto = visto.replace(tzinfo=timezone.utc)
        if now - visto <= timedelta(days=SALDO_BANCO_MAX_DIAS):
            out.add(f["cuenta"])
    return out


def saldos_conocidos() -> dict[str, int]:
    """{cuenta: saldo} de Revolut y Boursobank, solo cuando Hucha lleva ese saldo de verdad:
    lo da el banco, o lo pone el dueño a mano en una cuenta que el banco no alimenta (ahí cada
    movimiento lo mueve). Una cuenta cuyos movimientos llegan del banco pero sin saldo, o una
    cuenta a cero que nadie ha tocado nunca, no se usa: sería adivinar. Tampoco un saldo del
    banco viejo (permiso caducado, sincronización fallando): ver `saldos_del_banco_al_dia`."""
    del_banco, alimentadas = saldos_del_banco_al_dia(), set(bank_sync.fed_keys())
    cuentas = repo.accounts_by_key()
    out = {}
    for key in CUENTAS_CON_SALDO:
        acc = cuentas.get(key)
        if not acc:
            continue
        if key in del_banco:
            out[key] = acc["balance_cents"] or 0
        elif key in alimentadas:
            continue
        elif (acc["balance_cents"] or 0) != 0 or repo.get_setting(f"ajustes_saldo_{key}", ""):
            out[key] = acc["balance_cents"] or 0
    return out


def cargar(today: date | None = None) -> dict:
    """La sección de Inicio (y lo que consulta el asistente) con los datos guardados."""
    today = today or date.today()
    dias = aviso_dias()
    subs = repo.load_subscriptions(today)[0]
    fin = ventana(today, dias)["fin"]
    cerca = [s for s in subs if s["next"] <= fin]
    return montar(today, subs, repo.load_plans(), dias,
                  charged=repo.subscriptions_charged(cerca, today), balances=saldos_conocidos())
