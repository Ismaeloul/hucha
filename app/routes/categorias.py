"""Categorías: gasto del mes por categoría, reparto visual y límites mensuales.

También las reglas aprendidas para categorizar (enlazadas desde Ajustes):
  GET  /ajustes/reglas                  lista (comercio, categoría, origen)
  POST /ajustes/reglas/{id}/eliminar    borra una regla (los movimientos no cambian)
"""
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Path, Request

from .. import categorizer, repo
from ..web import parse_cents, redirect_ok, render

router = APIRouter()

CatKey = Annotated[str, Path(min_length=1, max_length=60)]
RuleId = Annotated[int, Path(ge=1, le=2**63 - 1)]


def _parse_mes(text: str | None) -> date:
    """'2026-12' -> 1 de diciembre de 2026. Algo ilegible o futuro cae en el mes actual."""
    today = date.today()
    cur = today.replace(day=1)
    try:
        y, m = (text or "").split("-")[:2]
        d = date(int(y), int(m), 1)
    except (ValueError, TypeError):
        return cur
    if d.year < 2000 or d > cur:
        return cur
    return d


def _mes_q(d: date) -> str:
    return d.strftime("%Y-%m")


def _fmt_input(cents: int) -> str:
    return f"{cents // 100},{cents % 100:02d}"


def _ring(cats: list[dict]) -> list[dict]:
    """Segmentos del anillo (circunferencia = 100); el color sale de la clave (filtro cat_color)."""
    total = sum(c["spent_cents"] for c in cats)
    out, acc = [], 0.0
    if total <= 0:
        return out
    for c in cats:
        if c["spent_cents"] <= 0:
            continue
        pct = 100 * c["spent_cents"] / total
        out.append({"key": c.get("key") or "otros", "pct": round(pct, 3), "offset": round(-acc, 3), "name": c["name"]})
        acc += pct
    return out


@router.get("/categorias")
def categorias(request: Request, mes: str = ""):
    first = _parse_mes(mes)
    start, end = repo.month_range(first)
    cats = repo.spend_by_category(start, end)
    # El mismo «gastado» que en Inicio y Movimientos: gastos menos reembolsos del mes.
    totals = repo.spend_breakdown(start, end)
    total = totals["spent_cents"]
    # Cada fila resta solo sus reembolsos y no baja de cero. Lo que una categoría recibe de más
    # (o los reembolsos sin categoría) sí resta del total: se dice cuánto y de dónde.
    surplus = [(c["name"], c["refunds_cents"] - c["gross_cents"]) for c in cats
               if c["refunds_cents"] > c["gross_cents"]]
    cur = date.today().replace(day=1)
    prev = repo.add_months(first, -1)
    nxt = repo.add_months(first, 1)
    return render(request, "categorias.html", {
        "first": first, "mes_q": _mes_q(first), "total": total, "refunds": totals["refunds_cents"],
        "refunds_fuera": sum(cents for _name, cents in surplus),
        "refunds_fuera_de": [name for name, _cents in surplus],
        "cats": [c for c in cats if c["spent_cents"] > 0 or c["monthly_limit_cents"]],
        "ring": _ring(cats), "es_actual": first == cur,
        "prev_q": _mes_q(prev) if prev.year >= 2000 else None,
        "next_q": _mes_q(nxt) if first < cur else None,
        "over": [c for c in cats if c["over"]],
    })


def _hoja(request: Request, key: str, mes: str, form: dict | None = None, error: str = "", status_code: int = 200):
    first = _parse_mes(mes)
    start, end = repo.month_range(first)
    if key == repo.NO_CATEGORY:
        cat = {"key": key, "name": "Sin categoría", "icon": "help", "color": "", "monthly_limit_cents": None}
    else:
        cat = repo.category(key)
        if cat is None:
            raise HTTPException(404, "Categoría no encontrada")
    spent = next((c for c in repo.spend_by_category(start, end) if c["key"] == cat["key"]), None)
    if spent is None:
        spent = cat | {"spent_cents": 0, "count": 0, "share_pct": 0, "limit_pct": None, "remaining_cents": None, "over": False}
    txs = repo.transactions(category=cat["key"], kind="gasto", start=start, end=end, limit=8)
    limit = cat.get("monthly_limit_cents")
    if form is None:
        form = {"limit": _fmt_input(limit) if limit else ""}
    return render(request, "categoria_hoja.html", {
        "cat": cat, "sp": spent, "txs": txs, "form": form, "error": error, "first": first,
        "mes_q": _mes_q(first), "es_actual": first == date.today().replace(day=1),
        "editable": cat["key"] != repo.NO_CATEGORY,
    }, status_code=status_code)


@router.get("/categorias/{key}")
def categoria(request: Request, key: CatKey, mes: str = ""):
    return _hoja(request, key, mes)


@router.post("/categorias/{key}/limite")
def categoria_limite(request: Request, key: CatKey, limit: str = Form(""), mes: str = Form(""), quitar: str = Form("")):
    if key == repo.NO_CATEGORY or repo.category(key) is None:
        raise HTTPException(404, "Categoría no encontrada")
    if quitar:
        repo.set_category_limit(key, None)
        return redirect_ok("/categorias", "Límite quitado")
    try:
        cents = parse_cents(limit)
    except ValueError:
        return _hoja(request, key, mes, {"limit": limit}, "Escribe un importe, por ejemplo 150,00.", 422)
    if cents <= 0:
        return _hoja(request, key, mes, {"limit": limit}, "El límite tiene que ser mayor que cero.", 422)
    try:
        repo.set_category_limit(key, cents)
    except ValueError:
        raise HTTPException(404, "Categoría no encontrada")
    return redirect_ok("/categorias", "Límite guardado")


# ───────────────────────── reglas de categorías ─────────────────────────

@router.get("/ajustes/reglas")
def reglas(request: Request):
    rules = categorizer.rules()
    return render(request, "categoria_reglas.html", {
        "rules": rules,
        "manual": [r for r in rules if r["source"] == "manual"],
        "claude": [r for r in rules if r["source"] == "claude"],
        "base_count": len(categorizer.BASE_RULES),
    })


@router.post("/ajustes/reglas/{rule_id}/eliminar")
def regla_eliminar(rule_id: RuleId):
    if not categorizer.delete_rule(rule_id):
        return redirect_ok("/ajustes/reglas", "Esa regla ya no existe", "aviso")
    return redirect_ok("/ajustes/reglas", "Regla borrada")
