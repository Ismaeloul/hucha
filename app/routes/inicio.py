"""Inicio: el estado del dinero de un vistazo.

De arriba abajo: saludo, el ahorro total (lo más grande), las tres cuentas del
día a día en pequeño, accesos rápidos, los próximos pagos (esta semana y la que
viene, app/proximos.py), los últimos movimientos, el reparto de la nómina y los
cargos que aún quedan por pagar este mes.
"""
from datetime import date, datetime

from fastapi import APIRouter, Request

from .. import bank_sync, proximos, repo, swile_sync
from ..web import eur_short, fecha_corta, render
from . import sincronizar

router = APIRouter()

RECIENTES = 6        # movimientos que se enseñan en Inicio
MAX_CARGOS = 6       # cargos pendientes que se listan antes de resumir el resto


def _saludo(hora: int) -> str:
    if 6 <= hora < 13:
        return "Buenos días"
    if 13 <= hora < 21:
        return "Buenas tardes"
    return "Buenas noches"


def _sparkline(values: list[int], width: int = 120, height: int = 36, pad: int = 5) -> dict | None:
    """Curva suave para un SVG (viewBox 0 0 width height) a partir de una serie.
    Devuelve la línea, el área rellena y la posición del último punto en %."""
    if len(values) < 2:
        return None
    lo, hi = min(values), max(values)
    span = hi - lo
    step = width / (len(values) - 1)
    pts = []
    for i, v in enumerate(values):
        y = height - pad - (v - lo) / span * (height - 2 * pad) if span else height / 2
        pts.append((round(i * step, 2), round(y, 2)))
    line = f"M{pts[0][0]},{pts[0][1]}"
    for (x0, y0), (x1, y1) in zip(pts, pts[1:]):
        mid = round((x0 + x1) / 2, 2)
        line += f" C{mid},{y0} {mid},{y1} {x1},{y1}"
    return {
        "width": width, "height": height, "line": line,
        "area": f"{line} L{width},{height} L0,{height} Z",
        "end_top": round(pts[-1][1] / height * 100, 1),
    }


def _reparto_filas(rep: dict) -> list[dict]:
    """Las cuatro piezas del reparto listas para pintar."""
    payday = repo.get_int("payday", 1)

    def estado(p: dict) -> str:
        return "hecho" if p["done"] else ("parcial" if p["done_cents"] > 0 else "pendiente")

    def importe(p: dict) -> dict:
        return {"done_cents": p["done_cents"], "expected_cents": p["expected_cents"]}

    sal, mom, sav, rev = rep["salary"], rep["mom"], rep["savings"], rep["revolut"]
    # La nómina es lo que reconoce repo.is_salary. Si Boursobank llega del banco y aún no se ha
    # dicho cuál es (needs_match), no se da por llegada con cualquier ingreso: se pide.
    llegada = f"Recibida el {fecha_corta(sal['date'])} en Boursobank" if sal.get("date") else "Recibida en Boursobank"
    nomina = {"title": "Nómina", "state": estado(sal), **importe(sal),
              "subtitle": {"hecho": llegada, "parcial": "Ha llegado solo una parte",
                           "pendiente": f"Llega hacia el día {payday}"}[estado(sal)]}
    if sal.get("needs_match"):
        nomina |= {"subtitle": "Dime cuál es tu nómina", "href": "/ajustes/reparto"}
    elif sal.get("no_match"):         # hay concepto guardado, pero no reconoce ningún ingreso
        nomina |= {"subtitle": "Revisa el concepto de tu nómina", "href": "/ajustes/reparto"}
    filas = [
        nomina,
        {"title": "Mamá", "state": estado(mom), **importe(mom),
         "subtitle": {"hecho": "Enviado", "parcial": "Enviado en parte",
                      "pendiente": "Pendiente de enviar"}[estado(mom)]},
        {"title": "Ahorro", "state": estado(sav), **importe(sav),
         "subtitle": {"hecho": "Aportado a LEP y Livret A", "parcial": "Aportado en parte",
                      "pendiente": "Pendiente de aportar"}[estado(sav)]},
    ]
    hechos, total = rev["done_count"], rev["expected_count"]
    filas.append({
        "title": "Revolut semanal", "state": estado(rev), **importe(rev), "always_ratio": True,
        "subtitle": f"{eur_short(rev['weekly_cents'])} por semana · {min(hechos, total)} de {total} "
                    + ("enviado" if total == 1 else "enviados"),
    })
    return filas


def _cargos(today: date) -> tuple[list[dict], int, bool]:
    """Suscripciones y cuotas que aún se cobran este mes (todas las cuentas), por fecha.
    Devuelve (cargos, total en céntimos, falta algún tipo de cambio)."""
    _, subs = repo.subscription_charges_due(None, today)
    _, plazos = repo.installments_due(None, today)
    cargos = [{
        "title": s["name"], "day": s["next"], "account": s["account"], "icon": "autorenew",
        "label": "Primer cobro tras la prueba gratis" if s.get("is_first_charge") else "Suscripción",
        "cents": s["eur_cents"], "href": "/suscripciones",
    } for s in subs] + [{
        "title": p["plan_name"], "day": p["due"], "account": p["account"], "icon": "event_repeat",
        "label": f"Cuota de {p['provider']}" if p.get("provider") else "Cuota", "cents": p["amount_cents"],
        "href": "/aplazados",
    } for p in plazos]
    cargos.sort(key=lambda c: (c["day"], c["title"].lower()))
    total = sum(c["cents"] or 0 for c in cargos)
    return cargos, total, any(c["cents"] is None for c in cargos)


@router.get("/")
def inicio(request: Request):
    today = date.today()
    cuentas = repo.accounts_by_key()
    recientes = repo.transactions(limit=RECIENTES)
    cargos, cargos_total, cargos_sin_cambio = _cargos(today)

    def saldo(key: str) -> int:
        return (cuentas.get(key) or {}).get("balance_cents") or 0

    vacio = not recientes and not any((a.get("balance_cents") or 0) for a in cuentas.values())
    ctx = {
        "banco_aviso": bank_sync.home_warning() or swile_sync.home_warning(),      # permiso del banco caducado, a punto, o sincronización fallida
        "saludo": _saludo(datetime.now().hour), "today": today, "vacio": vacio,
        "mes_corto": repo.MESES[today.month - 1],
        "recientes": recientes,
        "cargos": cargos[:MAX_CARGOS], "cargos_resto": max(0, len(cargos) - MAX_CARGOS),
        "cargos_total": cargos_total, "cargos_sin_cambio": cargos_sin_cambio,
        # Esta semana y la que viene, con aviso. Solo se pinta si hay alguna suscripción o plan.
        "prox": proximos.cargar(today),
        # Tirar hacia abajo / «Actualizar»: qué hay conectado y cómo va la tanda (routes/sincronizar.py).
        "sync": sincronizar.home_view(),
    }
    if vacio:
        return render(request, "inicio.html", ctx)

    aportes = repo.savings_contributions(6, today)
    ahorro_total = repo.savings_total()
    saldos_mes = [m["balance_cents"] for m in aportes]
    gastado = repo.spend_by_account()
    colchon = repo.colchon_real(today)
    rep = repo.reparto(today)
    filas = _reparto_filas(rep)
    ctx.update({
        "ahorro_total": ahorro_total,
        "ahorro_cuentas": repo.savings_accounts(),
        # Aportado desde el último día de cobro: la misma cifra que Ahorro y que el Reparto de abajo
        "ahorro_mes_cents": rep["savings"]["done_cents"],       # neto, nunca negativo (lo que usa el reparto)
        "ahorro_mes_neto": rep["savings"]["net_cents"],         # neto con signo: metido − sacado
        "spark": _sparkline(saldos_mes) if any(saldos_mes) else None,
        "spark_desde": aportes[0]["label"] if aportes else "",
        "te_deben": repo.pending_refunds_cents(),
        "tiles": [
            {"key": "revolut", "name": (cuentas.get("revolut") or {}).get("name") or "Revolut",
             "balance": saldo("revolut"), "label": "Gastado", "cents": gastado.get("revolut", 0)},
            {"key": "swile", "name": (cuentas.get("swile") or {}).get("name") or "Swile",
             "balance": saldo("swile"), "label": "Gastado", "cents": gastado.get("swile", 0)},
            {"key": "boursobank", "name": (cuentas.get("boursobank") or {}).get("name") or "Boursobank",
             "balance": saldo("boursobank"), "label": "Colchón", "cents": colchon["colchon_cents"],
             "colchon": True, "warn": colchon["missing_fx"]},
        ],
        "colchon": colchon,
        "reparto": rep, "reparto_filas": filas,
        "reparto_sin_poner": repo.get_cents("salary_cents") <= 0,      # recién instalada: nadie ha puesto su reparto
        "reparto_hechos": sum(1 for f in filas if f["state"] == "hecho"),
    })
    return render(request, "inicio.html", ctx)
