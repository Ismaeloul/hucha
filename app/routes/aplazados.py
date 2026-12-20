"""Pagos aplazados (Klarna y otras compras a plazos): lista, alta, cuotas y baja."""
from datetime import date
from typing import Annotated

from fastapi import APIRouter, Form, HTTPException, Path, Request

from .. import db, repo
from ..web import parse_cents, parse_int, redirect_ok, render

router = APIRouter()

RowId = Annotated[int, Path(ge=1, le=2**63 - 1)]   # un id fuera del rango de SQLite contesta 422, no 500


def _form(request: Request, values: dict | None = None, error: str = "", status_code: int = 200):
    return render(request, "aplazado_form.html", {
        "cuentas": repo.CUENTAS, "error": error,
        "form": values or {"name": "", "provider": "Klarna", "total": "", "count": 3,
                           "first_date": date.today().isoformat(), "account": "Revolut",
                           "already_paid": 0},
    }, status_code=status_code)


@router.get("/aplazados")
def aplazados(request: Request):
    plans = repo.load_plans()
    today = date.today()
    unpaid = [i for p in plans for i in p["installments"] if not i["paid"]]
    this_month = sum(i["amount_cents"] for i in unpaid if (i["due"].year, i["due"].month) == (today.year, today.month))
    overdue = [i for i in unpaid if i["due"] < today]
    upcoming = [i for i in unpaid if i["due"] >= today]
    return render(request, "aplazados.html", {
        "plans": plans, "today": today, "this_month": this_month,
        "pending": sum(p["pending_cents"] for p in plans),
        "overdue_count": len(overdue), "overdue_cents": sum(i["amount_cents"] for i in overdue),
        "next_due": min(upcoming, key=lambda i: i["due"]) if upcoming else None,
    })


@router.get("/aplazados/nuevo")
def aplazado_nuevo(request: Request):
    return _form(request)


@router.post("/aplazados/nuevo")
def aplazado_crear(
    request: Request,
    name: str = Form(""), provider: str = Form("Klarna"), total: str = Form(""),
    count: str = Form("0"), first_date: str = Form(""), account: str = Form("Revolut"),
    already_paid: str = Form("0"),
):
    count, already_paid = parse_int(count), max(0, parse_int(already_paid))
    values = {"name": name, "provider": provider, "total": total, "count": count,
              "first_date": first_date, "account": account, "already_paid": already_paid}
    try:
        total_cents = parse_cents(total)
        first = date.fromisoformat(first_date)
    except ValueError:
        return _form(request, values, "Revisa el total y la fecha de la primera cuota.", 422)
    if not 2000 <= first.year <= 2100:
        return _form(request, values, "Revisa la fecha de la primera cuota.", 422)
    if not name.strip() or total_cents <= 0 or not 1 <= count <= 60 or account not in repo.CUENTAS:
        return _form(request, values, "Hace falta nombre, total y un número de cuotas entre 1 y 60.", 422)
    base = total_cents // count
    with db.connect() as con:
        plan_id = con.execute(
            "INSERT INTO deferred_plans (name, provider, total_cents, account) VALUES (?,?,?,?)",
            (name.strip(), provider.strip() or "Klarna", total_cents, account),
        ).lastrowid
        for n in range(count):
            amount = base if n < count - 1 else total_cents - base * (count - 1)
            con.execute(
                "INSERT INTO deferred_installments (plan_id, due_date, amount_cents, paid) VALUES (?,?,?,?)",
                (plan_id, repo.add_months(first, n).isoformat(), amount, 1 if n < already_paid else 0),
            )
    return redirect_ok("/aplazados", f"{name.strip()} añadida en {count} cuota{'s' if count != 1 else ''}")


@router.post("/aplazados/cuota/{inst_id}/alternar")
def cuota_alternar(inst_id: RowId):
    with db.connect() as con:
        con.execute("UPDATE deferred_installments SET paid = 1 - paid WHERE id = ?", (inst_id,))
        row = con.execute("SELECT paid FROM deferred_installments WHERE id = ?", (inst_id,)).fetchone()
    if row is None:
        return redirect_ok("/aplazados")
    return redirect_ok("/aplazados", "Cuota marcada como pagada" if row["paid"] else "Cuota pendiente de nuevo")


def _edit_form(request: Request, plan: dict, values: dict, error: str = "", status_code: int = 200):
    return render(request, "aplazado_editar.html", {
        "plan": plan, "form": values, "error": error, "cuentas": repo.CUENTAS,
    }, status_code=status_code)


def _plan_row(plan_id: int) -> dict:
    with db.connect() as con:
        row = con.execute("SELECT * FROM deferred_plans WHERE id = ?", (plan_id,)).fetchone()
    if row is None:
        raise HTTPException(404, "Compra no encontrada")
    return dict(row)


@router.get("/aplazados/{plan_id}/editar")
def aplazado_editar(request: Request, plan_id: RowId):
    plan = _plan_row(plan_id)
    return _edit_form(request, plan, {"name": plan["name"], "provider": plan["provider"], "account": plan["account"]})


@router.post("/aplazados/{plan_id}/editar")
def aplazado_guardar(
    request: Request, plan_id: RowId,
    name: str = Form(""), provider: str = Form(""), account: str = Form(""),
):
    plan = _plan_row(plan_id)
    values = {"name": name, "provider": provider, "account": account}
    if not name.strip():
        return _edit_form(request, plan, values, "Ponle un nombre a la compra.", 422)
    if account not in repo.CUENTAS:
        return _edit_form(request, plan, values, "Elige una cuenta de la lista.", 422)
    with db.connect() as con:
        # is_demo = 0: una compra de ejemplo que el usuario edita pasa a ser suya
        con.execute("UPDATE deferred_plans SET name = ?, provider = ?, account = ?, is_demo = 0 WHERE id = ?",
                    (name.strip(), provider.strip() or "Klarna", account, plan_id))
    return redirect_ok("/aplazados", "Cambios guardados")


@router.post("/aplazados/{plan_id}/eliminar")
def aplazado_eliminar(plan_id: RowId):
    with db.connect() as con:
        row = con.execute("SELECT name FROM deferred_plans WHERE id = ?", (plan_id,)).fetchone()
        con.execute("DELETE FROM deferred_plans WHERE id = ?", (plan_id,))
    return redirect_ok("/aplazados", f"{row['name']} eliminada" if row else None)
