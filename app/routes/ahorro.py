"""Ahorro: el LEP y el Livret A, lo que aportas cada mes y las retiradas.

Una retirada es «he cogido X dinero por X razón» (el dentista pagado con el
ahorro); si el seguro o la mutua lo devuelve, se van apuntando los reembolsos
hasta que no falte nada. Todas las hojas (retirada, aportación, edición) son
páginas normales que también se abren con data-sheet.
"""
import uuid
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Path, Request

from .. import consejo, repo
from ..web import parse_cents, redirect_ok, render

router = APIRouter()

WdId = Annotated[int, Path(ge=1, le=2**63 - 1)]
LIBRETAS = [("lep", "LEP"), ("livret_a", "Livret A")]
TOKENS_KEY = "ahorro_form_tokens"      # evita guardar dos veces lo mismo si el envío se repite

# Geometría del gráfico (coordenadas del viewBox 0 0 320 124)
CH_W, CH_TOP, CH_BOTTOM, CH_AREA = 320, 10, 70, 84
BAR_BASE, BAR_MAX = 118, 24


# ───────────────────────── utilidades ─────────────────────────

def _fmt_input(cents: int) -> str:
    """Céntimos -> texto para un campo de importe: 2099 -> '20,99'."""
    cents = abs(int(cents or 0))
    return f"{cents // 100},{cents % 100:02d}"


def _parse_day(text: str) -> date | None:
    """'AAAA-MM-DD' -> date (vacío = hoy). None si no es una fecha razonable."""
    text = (text or "").strip()
    if not text:
        return date.today()
    try:
        d = date.fromisoformat(text[:10])
    except ValueError:
        return None
    return d if 2000 <= d.year <= 2100 else None


def _new_token() -> str:
    return uuid.uuid4().hex[:16]


def _token_entry(token: str, *what) -> str:
    """Token del formulario + lo que se guardó con él. Solo es «el mismo envío repetido» si
    coinciden los dos: con el mismo formulario (botón Atrás) se puede apuntar otra cosa distinta."""
    token = "".join(ch for ch in (token or "") if ch.isalnum())[:40]
    return f"{token}={'/'.join(str(w) for w in what)}" if token else ""


def _token_used(token: str, *what) -> bool:
    entry = _token_entry(token, *what)
    return bool(entry) and entry in repo.get_setting(TOKENS_KEY, "").split(",")


def _remember_token(token: str, *what) -> None:
    entry = _token_entry(token, *what)
    if not entry:
        return
    tokens = [t for t in repo.get_setting(TOKENS_KEY, "").split(",") if t and t != entry]
    repo.set_setting(TOKENS_KEY, ",".join((tokens + [entry])[-30:]))


def _balances() -> dict:
    by_key = repo.accounts_by_key()
    return {k: (by_key.get(k) or {}).get("balance_cents", 0) for k in ("lep", "livret_a", "boursobank")}


def _chart(months: list[dict]) -> dict:
    """Puntos de la línea de saldo y barras de aportado/retirado, ya en coordenadas SVG."""
    n = len(months) or 1
    step = CH_W / n
    balances = [m["balance_cents"] for m in months] or [0]
    lo, hi = min(balances), max(balances)
    span = hi - lo
    flow_max = max([max(m["in_cents"], m["out_cents"]) for m in months] + [1])
    points, bars = [], []
    for i, m in enumerate(months):
        x = round(step * (i + 0.5), 1)
        if span > 0:
            pad = span * 0.12
            y = CH_BOTTOM - (m["balance_cents"] - (lo - pad)) / (span + 2 * pad) * (CH_BOTTOM - CH_TOP)
        else:
            y = (CH_TOP + CH_BOTTOM) / 2
        points.append({"x": x, "y": round(y, 1)})

        def h(cents: int) -> float:
            return 0 if cents <= 0 else round(max(2.0, cents / flow_max * BAR_MAX), 1)

        bars.append({"x": x, "in_x": round(x - 7, 1), "out_x": round(x + 1, 1),
                     "in_h": h(m["in_cents"]), "out_h": h(m["out_cents"])})
    line = " ".join(f"{p['x']},{p['y']}" for p in points)
    area = (f"M{points[0]['x']},{CH_AREA} L" + " L".join(f"{p['x']},{p['y']}" for p in points)
            + f" L{points[-1]['x']},{CH_AREA} Z") if points else ""
    return {"points": points, "bars": bars, "line": line, "area": area, "base": BAR_BASE,
            "area_bottom": CH_AREA, "width": CH_W}


# ───────────────────────── pantalla principal ─────────────────────────

@router.get("/ahorro")
def ahorro(request: Request):
    libretas = repo.savings_accounts()
    total = repo.savings_total()
    months = repo.savings_contributions(6)
    reparto = repo.reparto()
    planned = repo.get_cents("savings_cents")
    done = reparto["savings"]["done_cents"]
    wds = repo.withdrawals()
    has_activity = any(m["balance_cents"] or m["in_cents"] or m["out_cents"] for m in months)
    return render(request, "ahorro.html", {
        "libretas": libretas,
        "total": total,
        "months": months,
        "chart": _chart(months),
        "has_activity": has_activity,
        "change_cents": (months[-1]["balance_cents"] - months[0]["balance_cents"]) if months else 0,
        "planned": planned,
        "done": done,                                       # neto: aportado − retirado en el periodo
        "done_in": reparto["savings"]["in_cents"],
        "done_out": reparto["savings"]["out_cents"],
        "period_start": reparto["start"],
        "withdrawals": wds,
        "pending": repo.pending_refunds_cents(),
        "pending_count": sum(1 for w in wds if w["pending_cents"] > 0),
        "month_names": repo.MESES_LARGOS,
        "lep": consejo.objetivo_lep(),
    })


# ───────────────────────── objetivo: llenar el LEP ─────────────────────────

def _lep_form(request: Request, value: str | None = None, error: str = "", status_code: int = 200):
    lep = consejo.objetivo_lep()
    return render(request, "ahorro_lep.html", {
        "lep": lep, "value": _fmt_input(lep["techo_cents"]) if value is None else value, "error": error,
        "defecto": consejo.LEP_TECHO_DEFECTO,
    }, status_code=status_code)


@router.get("/ahorro/lep")
def lep_objetivo(request: Request):
    return _lep_form(request)


@router.post("/ahorro/lep")
def lep_guardar(request: Request, techo: str = Form("")):
    """El tope del LEP es un ajuste: el legal puede cambiar."""
    try:
        cents = parse_cents(techo)
    except ValueError:
        return _lep_form(request, techo[:40], "Revisa el tope: usa un número como 10.000,00.", 422)
    if cents <= 0:
        return _lep_form(request, techo[:40], "El tope tiene que ser mayor que cero.", 422)
    repo.set_cents(consejo.LEP_TECHO_KEY, cents)
    return redirect_ok("/ahorro", "Tope del LEP guardado")


# ───────────────────────── retiradas ─────────────────────────

def _wd_form(request: Request, values: dict, wd: dict | None = None, error: str = "",
             status_code: int = 200):
    return render(request, "ahorro_retirada_form.html", {
        "wd": wd, "form": values, "error": error, "libretas": LIBRETAS, "balances": _balances(),
        "action": f"/ahorro/retirada/{wd['id']}/editar" if wd else "/ahorro/retirada/nueva",
    }, status_code=status_code)


def _read_wd(amount: str, reason: str, account: str, day: str, expects: str, expected: str,
             token: str = "") -> tuple[dict, dict | None, str]:
    values = {"amount": amount, "reason": reason, "account": account, "date": day,
              "expects": bool(expects), "expected": expected, "token": token}
    try:
        cents = parse_cents(amount)
    except ValueError:
        return values, None, "Revisa el importe: usa un número como 120,00."
    if cents <= 0:
        return values, None, "El importe tiene que ser mayor que cero."
    if not reason.strip():
        return values, None, "Escribe para qué lo has cogido (por ejemplo, Dentista)."
    when = _parse_day(day)
    if when is None:
        return values, None, "Revisa la fecha."
    expected_cents = 0
    if expects:
        try:
            expected_cents = parse_cents(expected) if expected.strip() else cents
        except ValueError:
            return values, None, "Revisa cuánto esperas que te devuelvan."
        if expected_cents <= 0:
            return values, None, "Lo que esperas que te devuelvan tiene que ser mayor que cero."
    return values, {"amount_cents": cents, "reason": reason.strip()[:120], "when": when,
                    "account": account, "expects_refund": bool(expects),
                    "refund_expected_cents": expected_cents}, ""


@router.get("/ahorro/retirada/nueva")
def retirada_nueva(request: Request):
    return _wd_form(request, {"amount": "", "reason": "", "account": "lep",
                              "date": date.today().isoformat(), "expects": False, "expected": "",
                              "token": _new_token()})


@router.post("/ahorro/retirada/nueva")
def retirada_crear(
    request: Request,
    amount: str = Form(""), reason: str = Form(""), account: str = Form("lep"),
    date_: str = Form("", alias="date"), expects: str = Form(""), expected: str = Form(""),
    token: str = Form(""),
):
    values, row, error = _read_wd(amount, reason, account, date_, expects, expected, token)
    if row is not None and row["account"] not in dict(LIBRETAS):
        row, error = None, "Elige el LEP o el Livret A."
    if row is None:
        return _wd_form(request, values, error=error, status_code=422)
    sig = ("retirada", row["account"], row["amount_cents"], row["when"].isoformat())
    if _token_used(token, *sig):
        return redirect_ok("/ahorro", "Ya estaba apuntada", "aviso")
    try:
        repo.add_withdrawal(row["account"], row["amount_cents"], row["reason"], when=row["when"],
                            expects_refund=row["expects_refund"],
                            refund_expected_cents=row["refund_expected_cents"])
    except ValueError:
        return _wd_form(request, values, error="No se ha podido guardar. Revisa los datos.",
                        status_code=422)
    _remember_token(token, *sig)
    return redirect_ok("/ahorro", "Retirada apuntada")


def _get_wd(wd_id: int) -> dict:
    wd = repo.withdrawal(wd_id)
    if wd is None:
        raise HTTPException(404, "Retirada no encontrada")
    return wd


def _detail(request: Request, wd: dict, refund_values: dict | None = None, error: str = "",
            status_code: int = 200):
    suggested = wd["pending_cents"] if wd["pending_cents"] > 0 else 0
    return render(request, "ahorro_retirada.html", {
        "wd": wd, "error": error,
        "refund": refund_values or {"amount": _fmt_input(suggested) if suggested else "",
                                    "date": date.today().isoformat()},
    }, status_code=status_code)


@router.get("/ahorro/retirada/{wd_id}")
def retirada_detalle(request: Request, wd_id: WdId):
    return _detail(request, _get_wd(wd_id))


@router.post("/ahorro/retirada/{wd_id}/reembolso")
def retirada_reembolso(request: Request, wd_id: WdId, amount: str = Form(""),
                       date_: str = Form("", alias="date")):
    wd = _get_wd(wd_id)
    values = {"amount": amount, "date": date_}
    try:
        cents = parse_cents(amount)
    except ValueError:
        return _detail(request, wd, values, "Revisa el importe: usa un número como 84,00.", 422)
    if cents <= 0:
        return _detail(request, wd, values, "El importe tiene que ser mayor que cero.", 422)
    when = _parse_day(date_)
    if when is None:
        return _detail(request, wd, values, "Revisa la fecha.", 422)
    try:
        repo.register_withdrawal_refund(wd_id, cents, when=when)
    except ValueError:
        return _detail(request, wd, values, "No se ha podido guardar el reembolso.", 422)
    after = repo.withdrawal(wd_id)
    if after and after["status"] == "reembolsado":
        return redirect_ok("/ahorro", f"{wd['reason'] or 'Retirada'}: todo devuelto")
    return redirect_ok("/ahorro", "Reembolso apuntado")


@router.get("/ahorro/retirada/{wd_id}/editar")
def retirada_editar(request: Request, wd_id: WdId):
    wd = _get_wd(wd_id)
    return _wd_form(request, {
        "amount": _fmt_input(wd["amount_cents"]), "reason": wd["reason"], "account": wd["account_key"],
        "date": wd["date"], "expects": bool(wd["expects_refund"]),
        "expected": _fmt_input(wd["refund_expected_cents"]) if wd["expects_refund"] else "",
        "token": "",
    }, wd=wd)


@router.post("/ahorro/retirada/{wd_id}/editar")
def retirada_guardar(
    request: Request, wd_id: WdId,
    amount: str = Form(""), reason: str = Form(""),
    date_: str = Form("", alias="date"), expects: str = Form(""), expected: str = Form(""),
):
    wd = _get_wd(wd_id)
    values, row, error = _read_wd(amount, reason, wd["account_key"], date_, expects, expected)
    if row is not None and not row["expects_refund"] and wd["refund_received_cents"] > 0:
        row = None
        error = (f"Ya te han devuelto {_fmt_input(wd['refund_received_cents'])} €: "
                 "deja activado «Espero que me lo devuelvan».")
    if row is None:
        return _wd_form(request, values, wd=wd, error=error, status_code=422)
    try:
        repo.update_withdrawal(wd_id, reason=row["reason"], when=row["when"],
                               amount_cents=row["amount_cents"], expects_refund=row["expects_refund"],
                               refund_expected_cents=row["refund_expected_cents"])
    except ValueError as exc:
        error = str(exc) if str(exc) == repo.BANK_WITHDRAWAL_EDIT else "No se ha podido guardar. Revisa los datos."
        return _wd_form(request, values, wd=wd, error=error, status_code=422)
    return redirect_ok("/ahorro", "Cambios guardados")


@router.post("/ahorro/retirada/{wd_id}/eliminar")
def retirada_eliminar(wd_id: WdId):
    wd = repo.withdrawal(wd_id)
    repo.delete_withdrawal(wd_id)
    return redirect_ok("/ahorro", "Retirada eliminada" if wd else None)


# ───────────────────────── aportaciones ─────────────────────────

def _ap_form(request: Request, values: dict, error: str = "", status_code: int = 200):
    reparto = repo.reparto()
    return render(request, "ahorro_aportacion.html", {
        "form": values, "error": error, "libretas": LIBRETAS, "balances": _balances(),
        "planned": repo.get_cents("savings_cents"),
        "done": reparto["savings"]["done_cents"], "period_start": reparto["start"],
    }, status_code=status_code)


@router.get("/ahorro/aportacion/nueva")
def aportacion_nueva(request: Request):
    planned = repo.get_cents("savings_cents")
    done = repo.reparto()["savings"]["done_cents"]
    left = planned - done
    suggested = left if left > 0 else planned
    return _ap_form(request, {
        "amount": _fmt_input(suggested) if suggested > 0 else "", "to": "lep",
        "date": date.today().isoformat(), "note": "",
        "token": _new_token(),
    })


@router.post("/ahorro/aportacion/nueva")
def aportacion_crear(
    request: Request,
    amount: str = Form(""), to: str = Form("lep"), date_: str = Form("", alias="date"),
    note: str = Form(""), token: str = Form(""),
):
    values = {"amount": amount, "to": to, "date": date_, "note": note, "token": token}
    try:
        cents = parse_cents(amount)
    except ValueError:
        return _ap_form(request, values, "Revisa el importe: usa un número como 900,00.", 422)
    if cents <= 0:
        return _ap_form(request, values, "El importe tiene que ser mayor que cero.", 422)
    if to not in dict(LIBRETAS):
        return _ap_form(request, values, "Elige el LEP o el Livret A.", 422)
    when = _parse_day(date_)
    if when is None:
        return _ap_form(request, values, "Revisa la fecha.", 422)
    sig = ("aportacion", to, cents, when.isoformat())
    if _token_used(token, *sig):
        return redirect_ok("/ahorro", "Ya estaba apuntada", "aviso")
    # ¿El banco ya trajo ese traspaso? Entonces es el mismo dinero: `add_transfer` no crea otra
    # fila (la del banco queda como la de esta aportación) y aquí se dice.
    twin = repo.bank_twin("boursobank", to, cents, when)
    try:
        repo.add_transfer("boursobank", to, cents, when=when, description="Ahorro del mes",
                          note=note.strip()[:200] or None)
    except ValueError:
        return _ap_form(request, values, "No se ha podido guardar. Revisa los datos.", 422)
    _remember_token(token, *sig)
    if twin is not None:
        return redirect_ok("/ahorro", "El banco ya había traído ese traspaso: no se ha apuntado otra vez", "aviso")
    return redirect_ok("/ahorro", f"{_fmt_input(cents)} € al {dict(LIBRETAS)[to]}")
