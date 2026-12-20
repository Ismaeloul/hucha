"""Pagos mensuales (pestaña «Mensuales», URL /suscripciones): la lista con suscripciones y
compras a plazos, y el alta, edición y baja de suscripciones.

Es, junto con aplazados.py, la implementación de referencia del contrato de la
app: el formulario es una página normal que también se abre como hoja
(data-sheet), los POST contestan con redirect_ok(...) y los errores vuelven a
pintar el formulario con estado 422.
"""
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Path, Request

from .. import db, fx, repo
from ..web import parse_cents, parse_int, redirect_ok, render

router = APIRouter()

TAB = "suscripciones"
SubId = Annotated[int, Path(ge=1, le=2**63 - 1)]   # un id fuera del rango de SQLite contesta 422, no 500
NUEVA = {"name": "", "price": "", "currency": "EUR", "country": "FR", "billing_day": 1,
         "account": "Revolut", "shared": False, "platform": "Spliiit", "received": "", "refund_pct": 0,
         "trial_until": "", "trial_months": ""}


def _fmt_input(cents: int) -> str:
    """Céntimos -> texto para un campo de importe: 2099 -> '20,99'."""
    return f"{cents // 100},{cents % 100:02d}"


def _form(request: Request, values: dict, sub: dict | None = None, error: str = "", status_code: int = 200):
    rates = fx.get_rates()[0]
    return render(request, "suscripcion_form.html", {
        "sub": sub, "form": values, "error": error,
        "action": f"/suscripciones/{sub['id']}/editar" if sub else "/suscripciones/nueva",
        "paises": repo.PAISES, "monedas": repo.MONEDAS, "cuentas": repo.CUENTAS,
        "plataformas": repo.PLATAFORMAS, "rates": {m: rates.get(m) for m in repo.MONEDAS},
    }, status_code=status_code)


class BothTrials(ValueError):
    """El periodo gratis viene con fecha Y con meses: no se elige por el dueño."""


def _trial(trial_until: str, trial_months: str) -> str | None:
    """Fin del periodo gratis como 'AAAA-MM-DD' (None = sin periodo gratis). Vale una fecha o
    unos meses (se cuentan desde hoy), no las dos cosas: el asistente tampoco lo acepta.
    Lanza ValueError si no se entiende."""
    until, months = (trial_until or "").strip(), (trial_months or "").strip()
    if until and months:
        raise BothTrials("fecha y meses a la vez")
    if until:
        day = date.fromisoformat(until[:10])
        if not 2000 <= day.year <= 2100:
            raise ValueError("año fuera de rango")
        return day.isoformat()
    if months:
        n = int(months)
        if not 1 <= n <= 36:
            raise ValueError("meses fuera de rango")
        return repo.add_months(date.today(), n).isoformat()
    return None


def _read(name, price, currency, country, billing_day, account, shared, platform, received, refund_pct,
          trial_until="", trial_months=""):
    """Valida el formulario. Devuelve (valores tal cual, fila lista para guardar o None, error)."""
    values = {"name": name, "price": price, "currency": currency, "country": country,
              "billing_day": billing_day, "account": account, "shared": bool(shared),
              "platform": platform or "Spliiit", "received": received, "refund_pct": refund_pct,
              "trial_until": trial_until, "trial_months": trial_months}
    try:
        trial = _trial(trial_until, trial_months)
    except BothTrials:
        return values, None, "Periodo gratis: usa una fecha o unos meses, no los dos."
    except ValueError:
        return values, None, "Revisa el periodo gratis: pon una fecha válida o entre 1 y 36 meses."
    try:
        price_cents = parse_cents(price)
        received_cents = parse_cents(received) if shared and received.strip() else 0
    except ValueError:
        return values, None, "Revisa los importes: usa un número como 13,99."
    if not name.strip() or price_cents <= 0:
        return values, None, "Falta el nombre o el precio."
    if currency not in repo.MONEDAS or account not in repo.CUENTAS:
        return values, None, "Elige una moneda y una cuenta de la lista."
    row = (name.strip(), price_cents, currency, country if country in repo.PAISES else "OT",
           max(1, min(31, parse_int(billing_day, 1))), account, 1 if shared else 0,
           platform if shared and platform in repo.PLATAFORMAS else None,
           abs(received_cents), max(0, min(100, parse_int(refund_pct, 0))), trial)
    return values, row, ""


@router.get("/suscripciones")
def suscripciones(request: Request):
    """Pagos mensuales: las suscripciones y, debajo, las compras a plazos (la URL se conserva).

    El total de arriba suma dos cosas que se enseñan por separado: el neto mensual de las
    suscripciones (como siempre: sin las que están en prueba gratis y restando lo que se
    recibe por compartir) y las cuotas de compras a plazos que vencen este mes natural.
    Es una cifra para verla, no entra en ningún otro cálculo (el colchón y los cargos
    pendientes de Inicio salen de repo.subscription_charges_due / installments_due).

    «Este mes pagas» habla de ESTE mes: una suscripción que hoy sigue en prueba gratis pero
    cuyo primer cobro cae antes de que acabe el mes también se paga este mes, así que su
    importe (neto, con la misma cuenta que las demás) se suma y se dice en pantalla. El «al
    año» sigue saliendo solo de las que ya se cobran."""
    subs, total_net, total_received, fetched, missing_fx, _ = repo.load_subscriptions()
    today = date.today()
    plazos = repo.plans_monthly(today)
    month_end = repo.month_range(today)[1]
    first_charges, first_charge_cents = [], 0
    for s in subs:
        if not (s["trial"] and s["first_charge"] and s["first_charge"] <= month_end):
            continue
        if s["eur_cents"] is None:
            missing_fx = True               # sin cambio no se puede sumar: el aviso de la pantalla lo dice
            continue
        own = round(s["eur_cents"] * (100 - s["refund_pct"]) / 100)
        first_charge_cents += own - (s["received_cents"] if s["shared"] else 0)
        first_charges.append(s)
    subs_month = total_net + first_charge_cents
    subs = sorted(subs, key=lambda s: (s["next"], s["name"].lower()))
    has_foreign = any(s["currency"] != "EUR" for s in subs)
    return render(request, "suscripciones.html", {
        "subs": subs, "total_net": total_net, "total_year": total_net * 12,
        "total_received": total_received, "fetched": fetched, "missing_fx": missing_fx,
        "has_foreign": has_foreign,
        "fx_stale": has_foreign and fx.is_stale(fetched),
        "shared_count": sum(1 for s in subs if s["shared"]),
        "trial_count": sum(1 for s in subs if s["trial"]),
        "plazos": plazos,
        "subs_month": subs_month, "first_charges": first_charges, "first_charge_cents": first_charge_cents,
        "total_month": subs_month + plazos["month_cents"],
        "today": today,
    })


@router.get("/suscripciones/nueva")
def suscripcion_nueva(request: Request):
    return _form(request, dict(NUEVA))


@router.post("/suscripciones/nueva")
def suscripcion_crear(
    request: Request,
    name: str = Form(""), price: str = Form(""), currency: str = Form("EUR"),
    country: str = Form("FR"), billing_day: str = Form("1"), account: str = Form("Revolut"),
    shared: str = Form(""), platform: str = Form(""), received: str = Form(""),
    refund_pct: str = Form("0"), trial_until: str = Form(""), trial_months: str = Form(""),
):
    values, row, error = _read(name, price, currency, country, billing_day, account, shared,
                               platform, received, refund_pct, trial_until, trial_months)
    if row is None:
        return _form(request, values, error=error, status_code=422)
    with db.connect() as con:
        con.execute(
            "INSERT INTO subscriptions (name, price_cents, currency, country, billing_day, account,"
            " shared, platform, received_cents, refund_pct, trial_until) VALUES (?,?,?,?,?,?,?,?,?,?,?)", row)
    return redirect_ok("/suscripciones", f"{row[0]} añadida")


@router.get("/suscripciones/{sub_id}/editar")
def suscripcion_editar(request: Request, sub_id: SubId):
    sub = repo.subscription(sub_id)
    if sub is None:
        raise HTTPException(404, "Suscripción no encontrada")
    values = {
        "name": sub["name"], "price": _fmt_input(sub["price_cents"]), "currency": sub["currency"],
        "country": sub["country"], "billing_day": sub["billing_day"], "account": sub["account"],
        "shared": bool(sub["shared"]), "platform": sub["platform"] or "Spliiit",
        "received": _fmt_input(sub["received_cents"]) if sub["received_cents"] else "",
        "refund_pct": sub["refund_pct"],
        "trial_until": sub.get("trial_until") or "", "trial_months": "",
    }
    return _form(request, values, sub=sub)


@router.post("/suscripciones/{sub_id}/editar")
def suscripcion_guardar(
    request: Request, sub_id: SubId,
    name: str = Form(""), price: str = Form(""), currency: str = Form("EUR"),
    country: str = Form("FR"), billing_day: str = Form("1"), account: str = Form("Revolut"),
    shared: str = Form(""), platform: str = Form(""), received: str = Form(""),
    refund_pct: str = Form("0"), trial_until: str = Form(""), trial_months: str = Form(""),
):
    sub = repo.subscription(sub_id)
    if sub is None:
        raise HTTPException(404, "Suscripción no encontrada")
    values, row, error = _read(name, price, currency, country, billing_day, account, shared,
                               platform, received, refund_pct, trial_until, trial_months)
    if row is None:
        return _form(request, values, sub=sub, error=error, status_code=422)
    with db.connect() as con:
        # is_demo = 0: una suscripción de ejemplo que el usuario edita y guarda pasa a ser suya
        # (así «Borrar datos de ejemplo» no se la lleva por delante).
        con.execute(
            "UPDATE subscriptions SET name = ?, price_cents = ?, currency = ?, country = ?,"
            " billing_day = ?, account = ?, shared = ?, platform = ?, received_cents = ?,"
            " refund_pct = ?, trial_until = ?, is_demo = 0 WHERE id = ?", (*row, sub_id))
    return redirect_ok("/suscripciones", "Cambios guardados")


@router.post("/suscripciones/{sub_id}/eliminar")
def suscripcion_eliminar(sub_id: SubId):
    sub = repo.subscription(sub_id)
    with db.connect() as con:
        con.execute("DELETE FROM subscriptions WHERE id = ?", (sub_id,))
    return redirect_ok("/suscripciones", f"{sub['name']} eliminada" if sub else None)
