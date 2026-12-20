"""Movimientos: lista agrupada por día con filtros, alta, detalle, edición y baja.

No es una pestaña de la barra inferior: se abre desde Inicio. Cada cuenta abre
/movimientos?cuenta=<clave> (título = el nombre de la cuenta, sin selector de cuenta dentro)
y «Ver todos» abre /movimientos (todas las cuentas). La flecha de arriba vuelve a Inicio.
Los formularios llevan `volver` (la cuenta de la lista desde la que se abrieron) para que,
al guardar o eliminar, la redirección vuelva a esa misma vista también sin JavaScript.

URLs (las enlazan otras pantallas; no cambiarlas):
  GET  /movimientos            lista. Query: cuenta, categoria, tipo, q (y n = cuántas filas)
  GET  /movimientos/nuevo      formulario (hoja). Query: cuenta, tipo (y destino) para rellenar
  GET  /movimientos/{id}       detalle + edición (hoja)
POST propios: /movimientos/nuevo, /movimientos/{id}, /movimientos/{id}/categoria,
/movimientos/{id}/eliminar, /movimientos/categorizar (reglas, tipo de comercio del banco, Claude
y búsqueda en internet en segundo plano: app/categorizer.py), /movimientos/{id}/aprender y
/movimientos/{id}/aprender/deshacer.

Cambiar el TIPO de una transferencia del banco (de gasto a traspaso, o al revés) no redirige
si hay algo que ofrecer: vuelve a pintar la hoja, ya guardada, con «¿Hacer lo mismo con los
otros N movimientos de <otra parte>?» (bank_sync.learn_offer / learn_apply / learn_undo). El
nombre de la otra parte solo se pinta en la hoja: nunca va en una URL ni en un aviso.

Poner o cambiar a mano la categoría de un gasto (hoja de detalle o edición) la marca
como 'manual', crea la regla de ese comercio y la aplica a los demás gastos suyos que
no eligió el dueño.

«Ahorro» en el filtro de cuenta junta LEP y Livret A. Los traspasos entre cuentas
propias se pintan apagados y nunca cuentan como gasto (repo solo suma kind='gasto').
"""
from __future__ import annotations

import secrets
from datetime import date, timedelta
from typing import Annotated
from urllib.parse import urlencode

from fastapi import APIRouter, Form, HTTPException, Path, Request

from .. import bank_sync, categorizer, db, repo
from ..web import eur as _eur
from ..web import parse_cents, redirect_ok, render

router = APIRouter()

TxId = Annotated[int, Path(ge=1, le=2**63 - 1)]

PAGE = 40                     # filas por tanda («Ver más» pide otras tantas)
MAX_ROWS = 2000               # tope de filas en una sola página
SAVINGS = ("lep", "livret_a")
SUMMARY_ACCOUNTS = ("revolut", "swile", "boursobank", "ahorro")   # desglose del resumen general
FILTER_ACCOUNTS = SUMMARY_ACCOUNTS + SAVINGS      # «ahorro» = las dos libretas; también cada una suelta
MAX_DESC = 120
MAX_NOTE = 500

TIPOS_FILTRO = [("", "Todos los tipos"), ("gasto", "Gastos"), ("ingreso", "Ingresos"),
                ("traspaso", "Traspasos"), ("reembolso", "Reembolsos")]
TIPO_OPCIONES = [("gasto", "Gasto", "remove_circle_outline"), ("ingreso", "Ingreso", "add_circle_outline"),
                 ("traspaso", "Traspaso", "swap_horiz"), ("reembolso", "Reembolso", "undo")]


# ───────────────────────── utilidades ─────────────────────────

def _fmt_input(cents: int) -> str:
    """Céntimos -> texto para el campo de importe: 2099 -> '20,99'."""
    cents = abs(int(cents))
    return f"{cents // 100},{cents % 100:02d}"


def _clean_filters(cuenta, categoria, tipo, q) -> dict:
    """Filtros de la lista ya validados ('' = sin filtro)."""
    cuenta = (cuenta or "").strip().lower()
    cuenta = cuenta if cuenta in FILTER_ACCOUNTS else ""
    categoria = (categoria or "").strip().lower()
    cat_keys = {c["key"] for c in repo.categories()}
    categoria = categoria if categoria in cat_keys or categoria == repo.NO_CATEGORY else ""
    tipo = (tipo or "").strip().lower()
    tipo = tipo if tipo in repo.KINDS else ""
    q = " ".join((q or "").split())[:80]
    return {"cuenta": cuenta, "categoria": categoria, "tipo": tipo, "q": q}


def _link(filters: dict, **changes) -> str:
    """URL de la lista con los filtros actuales cambiando algunos ('' o None los quita)."""
    params = {**filters, **changes}
    query = [(k, str(v)) for k, v in params.items() if v not in (None, "") and k in
             ("cuenta", "categoria", "tipo", "q", "n")]
    return "/movimientos" + ("?" + urlencode(query) if query else "")


def _volver(value: str | None) -> str:
    """Cuenta de la lista a la que hay que volver ('' = la de todas las cuentas)."""
    value = (value or "").strip().lower()
    return value if value in FILTER_ACCOUNTS else ""


def _list_url(volver: str | None = "") -> str:
    """La lista a la que se vuelve tras guardar o eliminar: la de esa cuenta o la general."""
    cuenta = _volver(volver)
    return "/movimientos" + (f"?cuenta={cuenta}" if cuenta else "")


def _accounts_for(cuenta: str) -> tuple[str, ...]:
    if cuenta == "ahorro":
        return SAVINGS
    return (cuenta,) if cuenta else ()


def _fetch_rows(f: dict, limit: int | None, start=None, end=None, kind=None) -> list[dict]:
    """Movimientos con los filtros (para «ahorro», LEP y Livret A juntos, sin duplicar
    los traspasos entre ambas)."""
    kind = kind if kind is not None else f["tipo"]
    keys = _accounts_for(f["cuenta"])
    if len(keys) <= 1:
        return repo.transactions(account=keys[0] if keys else None, category=f["categoria"], kind=kind,
                                 search=f["q"], start=start, end=end, limit=limit)
    seen, rows = set(), []
    for key in keys:
        for t in repo.transactions(account=key, category=f["categoria"], kind=kind, search=f["q"],
                                   start=start, end=end, limit=limit):
            if t["id"] not in seen:
                seen.add(t["id"])
                rows.append(t)
    rows.sort(key=lambda t: (t["date"], t["id"]), reverse=True)
    return rows[:limit] if limit is not None else rows


def _count(f: dict) -> int:
    keys = _accounts_for(f["cuenta"])
    if len(keys) <= 1:
        return repo.count_transactions(account=keys[0] if keys else None, category=f["categoria"],
                                       kind=f["tipo"], search=f["q"])
    return len(_fetch_rows(f, None))


def _display(t: dict, keys: tuple[str, ...]) -> dict:
    """Añade a un movimiento lo que necesita su fila: importe con signo visto desde
    las cuentas filtradas, subtítulo e icono."""
    t = dict(t)
    if t["is_transfer"]:
        amount = abs(t["amount_cents"])
        src_in = t["account_key"] in keys
        dst_in = t["counterpart_key"] in keys
        if not t["counterpart_key"]:
            # Sin otra cuenta de Hucha: dinero tuyo que entra de fuera (+) o sale hacia fuera (-).
            t["amount_text"] = ("+" if t["amount_cents"] > 0 else "-") + _eur(amount)
        elif keys and dst_in and not src_in:
            t["amount_text"] = "+" + _eur(amount)
        elif keys and src_in and not dst_in:
            t["amount_text"] = "-" + _eur(amount)
        else:
            t["amount_text"] = _eur(amount)
        t["subtitle"] = (t["transfer_label"] + " · " if t["description"] else "") + "No cuenta como gasto"
    else:
        t["amount_text"] = None
        parts = []
        if t["kind"] == "gasto":
            parts.append(t["category_name"] or "Sin categoría")
        elif t["kind"] == "reembolso" and t["category_name"]:
            parts.append("Reembolso de " + t["category_name"].lower())
        else:
            parts.append(t["kind_label"])
        parts.append(t["account_name"])
        t["subtitle"] = " · ".join(parts)
    # Un reembolso ya lo dice su subtítulo («Reembolso de ropa · Revolut») y su importe en verde
    # con «+»: sin etiqueta al lado, el nombre del comercio cabe entero en un móvil.
    t["badge"] = "Traspaso" if t["is_transfer"] else None
    if t.get("pending"):
        # Todavía no está en firme en el banco: no cuenta en ningún total. Se dice con palabras
        # (no solo con el color) y el importe va apagado.
        t["badge"] = "Pendiente"
        t["subtitle"] += " · aún no cuenta"
    return t


def _incoming(keys: tuple[str, ...], start: date, end: date) -> int:
    """Dinero que ha entrado en `keys`: ingresos y traspasos desde otras cuentas.

    Los reembolsos NO se suman aquí: ya están restados del «Has gastado» que se enseña al
    lado (repo.spend_breakdown), y contarlos en los dos sitios los contaría dos veces. Solo
    entra la parte de los reembolsos que supera el gasto de la cuenta (el gastado no baja de
    cero), para que las dos cifras cuadren con lo que ha cambiado el saldo."""
    if not keys:
        return 0
    direct = 0
    for k in keys:
        b = repo.spend_breakdown(start, end, account=k)
        direct += repo.income_total(start, end, account=k) + max(0, b["refunds_cents"] - b["gross_cents"])
    marks = ",".join("?" * len(keys))
    with db.connect() as con:
        row = con.execute(
            "SELECT IFNULL(SUM(-t.amount_cents), 0) FROM transactions t"
            " JOIN accounts a ON a.id = t.account_id JOIN accounts b ON b.id = t.counterpart_account_id"
            f" WHERE t.kind = 'traspaso' AND b.key IN ({marks}) AND a.key NOT IN ({marks})"
            " AND t.date >= ? AND t.date <= ?",
            (*keys, *keys, start.isoformat(), end.isoformat())).fetchone()
        # Dinero propio que entra desde una cuenta que Hucha no lleva (recargas, otros bolsillos).
        outside = con.execute(
            "SELECT IFNULL(SUM(t.amount_cents), 0) FROM transactions t JOIN accounts a ON a.id = t.account_id"
            f" WHERE t.kind = 'traspaso' AND t.counterpart_account_id IS NULL AND t.amount_cents > 0"
            f" AND t.pending = 0 AND a.key IN ({marks}) AND t.date >= ? AND t.date <= ?",
            (*keys, start.isoformat(), end.isoformat())).fetchone()
    return int(row[0] or 0) + int(outside[0] or 0) + direct


def _outgoing_transfers(keys: tuple[str, ...], start: date, end: date) -> int:
    """Dinero que ha salido de `keys` por traspasos a cuentas que no están en `keys`
    (lo sacado de una libreta, o de las dos: mover de una a otra no cuenta)."""
    if not keys:
        return 0
    marks = ",".join("?" * len(keys))
    with db.connect() as con:
        row = con.execute(
            "SELECT IFNULL(SUM(-t.amount_cents), 0) FROM transactions t"
            " JOIN accounts a ON a.id = t.account_id JOIN accounts b ON b.id = t.counterpart_account_id"
            f" WHERE t.kind = 'traspaso' AND a.key IN ({marks}) AND b.key NOT IN ({marks})"
            " AND t.date >= ? AND t.date <= ?",
            (*keys, *keys, start.isoformat(), end.isoformat())).fetchone()
    return int(row[0] or 0)


def _summary(f: dict, today: date) -> dict:
    """Resumen del mes en curso para la cabecera, según la cuenta (y la categoría) filtradas."""
    first, last = repo.month_range(today)
    keys = _accounts_for(f["cuenta"])
    cat = f["categoria"] or None
    spent = sum(repo.spend_total(first, last, account=k, category=cat) for k in keys) if keys \
        else repo.spend_total(first, last, category=cat)
    # Reembolsos del mes que ya están restados de `spent` (para decirlo debajo de la cifra).
    refunds = sum(repo.spend_breakdown(first, last, account=k, category=cat)["refunds_cents"]
                  for k in (keys or (None,)))
    by_account = []
    if not keys:
        for key in SUMMARY_ACCOUNTS:
            cents = sum(repo.spend_total(first, last, account=k, category=cat) for k in _accounts_for(key))
            by_account.append({"key": key, "cents": cents})
    accs = repo.accounts_by_key()
    balance = sum(accs[k]["balance_cents"] for k in keys if k in accs) if keys else None
    daily = []
    if not cat:
        days = {}
        for k in (keys or (None,)):
            for d in repo.daily_spend(first, today if today <= last else last, account=k):
                days[d["day"]] = days.get(d["day"], 0) + d["spent_cents"]
        daily = [{"day": d, "cents": c} for d, c in sorted(days.items())]
    peak = max([d["cents"] for d in daily] + [0])
    week_start = max(today - timedelta(days=today.weekday()), first)
    # Neto de la semana (dentro del mes): un reembolso puede caer en un día sin gastos.
    week = sum(repo.spend_total(week_start, today, account=k) for k in (keys or (None,))) if daily else 0
    by_account_total = sum(a["cents"] for a in by_account)
    return {
        "first": first, "last": last, "spent": spent, "refunds": refunds, "by_account": by_account,
        "by_account_total": by_account_total,
        # Cada cuenta resta solo SUS reembolsos y no baja de cero: si un reembolso llega a otra
        # cuenta que el gasto, las filas suman más que el total. Se dice cuánto, no se esconde.
        "by_account_gap": max(0, by_account_total - spent) if by_account else 0,
        "balance": balance, "incoming": _incoming(keys, first, last) if keys else 0,
        "daily": daily, "peak": peak, "week": week,
        "is_savings": f["cuenta"] in ("ahorro",) + SAVINGS,
        "out_savings": _outgoing_transfers(keys, first, last) if f["cuenta"] in ("ahorro",) + SAVINGS else 0,
    }


def _day_totals(f: dict, rows: list[dict]) -> dict:
    """{fecha: gasto del día} con los mismos filtros, para las cabeceras de cada día. Sin
    filtro de tipo es el neto del día: los reembolsos de ese día restan (sin bajar de 0)."""
    if not rows or f["tipo"] not in ("", "gasto"):
        return {}
    newest, oldest = rows[0]["date"], rows[-1]["date"]
    totals: dict[str, int] = {}
    kinds = ("gasto",) if f["tipo"] else ("gasto", "reembolso")
    for t in _fetch_rows(f, None, start=oldest, end=newest, kind=kinds):
        if not t["pending"]:              # los pendientes del banco no cuentan en ningún total
            totals[t["date"]] = totals.get(t["date"], 0) - t["amount_cents"]
    return {day: max(0, cents) for day, cents in totals.items()}


# ───────────────────────── lista ─────────────────────────

@router.get("/movimientos")
def movimientos(request: Request, cuenta: str = "", categoria: str = "", tipo: str = "",
                q: str = "", n: str = ""):
    today = date.today()
    f = _clean_filters(cuenta, categoria, tipo, q)
    try:
        shown = max(PAGE, min(MAX_ROWS, int(n)))
    except (TypeError, ValueError):
        shown = PAGE
    keys = _accounts_for(f["cuenta"])
    fetched = _fetch_rows(f, shown + 1)
    has_more = len(fetched) > shown
    rows = [_display(t, keys) for t in fetched[:shown]]
    day_totals = _day_totals(f, rows)
    groups: list[dict] = []
    for t in rows:
        if not groups or groups[-1]["date"] != t["date"]:
            prev = groups[-1]["day"] if groups else today
            new_month = (t["day"].year, t["day"].month) != (prev.year, prev.month)
            groups.append({"date": t["date"], "day": t["day"], "rows": [],
                           "spent": day_totals.get(t["date"], 0), "new_month": new_month})
        groups[-1]["rows"].append(t)

    filtered = any(f.values())
    total_any = repo.count_transactions() if filtered else None
    cats = repo.categories()
    cat_name = {c["key"]: c["name"] for c in cats}
    cat_name[repo.NO_CATEGORY] = "Sin categoría"
    accs = repo.accounts_by_key()
    account_names = {"revolut": accs.get("revolut", {}).get("name", "Revolut"),
                     "swile": accs.get("swile", {}).get("name", "Swile"),
                     "boursobank": accs.get("boursobank", {}).get("name", "Boursobank"),
                     "ahorro": "Ahorro",
                     "lep": accs.get("lep", {}).get("name", "LEP"),
                     "livret_a": accs.get("livret_a", {}).get("name", "Livret A")}
    # El «+» abre el formulario ya con la cuenta de esta vista («ahorro» son dos: no se elige por él)
    # y con `volver`, para regresar a esta misma lista al guardar.
    add_preset = f["cuenta"] in repo.ACCOUNT_KEYS
    add_query = ([("cuenta", f["cuenta"])] if add_preset else []) + ([("volver", f["cuenta"])] if f["cuenta"] else [])
    add_href = "/movimientos/nuevo" + ("?" + urlencode(add_query) if add_query else "")
    return render(request, "movimientos.html", {
        "screen_title": account_names[f["cuenta"]] if f["cuenta"] else "Movimientos",
        "add_preset": add_preset,
        "volver_q": ("?volver=" + f["cuenta"]) if f["cuenta"] else "",
        "f": f, "groups": groups, "has_more": has_more, "shown": shown,
        "count": _count(f) if (filtered or has_more) else len(rows),
        "filtered": filtered, "nothing_at_all": (total_any == 0) if filtered else not rows,
        "summary": _summary(f, today), "today": today,
        "cats": cats, "cat_name": cat_name, "tipos": TIPOS_FILTRO,
        "kind_labels": dict(TIPOS_FILTRO),
        "account_names": account_names,
        "link": lambda **kw: _link(f, **kw),
        "more_href": _link(f, n=shown + PAGE),
        "add_href": add_href,
        # La tarjeta de «sin categoría» cuenta lo de ESTA vista (sus enlaces filtran dentro de
        # ella); lo que haya en otras cuentas se dice aparte y enlaza a la lista de todas.
        "uncategorised": categorizer.count_pending(_accounts_for(f["cuenta"])),
        "uncategorised_total": categorizer.count_pending(),
        "categorizar": categorizer.card_state(),
    })


@router.post("/movimientos/categorizar")
def movimientos_categorizar(reintentar: str = Form("")):
    """Reglas y tipo de comercio del banco primero; Claude para lo que no cubren (si está
    configurado y activado) y, para lo que Claude no reconoce por el nombre, una búsqueda en
    internet que sigue en segundo plano: la petición no la espera, y la tarjeta de «gastos sin
    categoría» enseña su avance y su resultado en las cargas siguientes.
    `reintentar=1`: vuelve a buscar también los comercios que ya se buscaron sin éxito."""
    result = categorizer.categorize_pending(use_claude=True, search=True, retry=bool(reintentar.strip()))
    text, kind = categorizer.summary_toast(result)
    return redirect_ok("/movimientos", text, kind)


# ───────────────────────── formulario ─────────────────────────

def _form_context(values: dict, tx: dict | None = None) -> dict:
    accounts = [a for a in repo.accounts()]
    return {
        "form": values, "tx": tx, "cats": repo.categories(),
        "cuentas": [(a["key"], a["name"]) for a in accounts],
        "tipo_opciones": TIPO_OPCIONES,
    }


def _blank(cuenta: str = "", tipo: str = "", destino: str = "") -> dict:
    tipo = tipo if tipo in repo.KINDS else "gasto"
    cuenta = cuenta if cuenta in repo.ACCOUNT_KEYS else ""
    destino = destino if destino in repo.ACCOUNT_KEYS else ""
    if tipo == "traspaso":
        account = cuenta or "boursobank"
        dest = destino if destino and destino != account else ("revolut" if account != "revolut" else "boursobank")
    else:
        account = cuenta or ("boursobank" if tipo == "ingreso" else "revolut")
        dest = destino or ("revolut" if account != "revolut" else "boursobank")
    return {"tipo": tipo, "amount": "", "description": "", "account": account, "destino": dest,
            "category": "comida" if (tipo == "gasto" and account == "swile") else "",
            "date": date.today().isoformat(), "note": "", "token": secrets.token_hex(8)}


def _values_from_tx(t: dict) -> dict:
    return {"tipo": t["kind"], "amount": _fmt_input(t["amount_cents"]), "description": t["description"],
            "account": t["account_key"], "destino": t["counterpart_key"] or "",
            "category": t["category_key"] or "", "date": t["date"], "note": t["note"] or "", "token": ""}


def _read(tipo, amount, description, account, destino, category, fecha, note, token,
          locked: dict | None = None) -> tuple[dict, dict | None, str]:
    """Valida el formulario. Devuelve (valores tal cual, campos para repo o None, error)."""
    values = {"tipo": tipo, "amount": amount, "description": description[:MAX_DESC * 2],
              "account": account, "destino": destino, "category": category, "date": fecha,
              "note": note[:MAX_NOTE * 2], "token": token}
    if locked:
        values.update(locked)
        tipo = values["tipo"]
        account = values["account"]
        destino = values["destino"]
    if tipo not in repo.KINDS:
        return values, None, "Elige si es un gasto, un ingreso, un traspaso o un reembolso."
    try:
        cents = abs(parse_cents(amount))
    except ValueError:
        return values, None, "Escribe el importe con números, por ejemplo 12,50."
    if cents == 0:
        return values, None, "El importe no puede ser cero."
    if account not in repo.ACCOUNT_KEYS:
        return values, None, "Elige una cuenta."
    counterpart = None
    if tipo == "traspaso" and destino == OUTSIDE and (locked or {}).get("destino") == OUTSIDE:
        pass                              # sigue yendo a (o viniendo de) fuera de Hucha: sin contrapartida
    elif tipo == "traspaso":
        if destino not in repo.ACCOUNT_KEYS:
            return values, None, "Elige a qué cuenta va el dinero."
        if destino == account:
            return values, None, "Un traspaso necesita dos cuentas distintas."
        counterpart = destino
    cat = None
    if tipo in ("gasto", "reembolso") and category:
        if repo.category(category) is None:
            return values, None, "Esa categoría ya no existe: elige otra."
        cat = category
    when = None
    if (fecha or "").strip():
        try:
            when = date.fromisoformat(fecha.strip())
        except ValueError:
            return values, None, "Revisa la fecha."
        if not 2000 <= when.year <= 2100:
            return values, None, "Revisa la fecha: el año no parece correcto."
    else:
        when = date.today()
    description = " ".join(description.split())
    if len(description) > MAX_DESC:
        return values, None, f"La descripción es demasiado larga (máximo {MAX_DESC} letras)."
    note = note.strip()
    if len(note) > MAX_NOTE:
        return values, None, f"La nota es demasiado larga (máximo {MAX_NOTE} letras)."
    fields = {"kind": tipo, "amount_cents": cents, "description": description, "account": account,
              "counterpart": counterpart, "category": cat, "when": when, "note": note or None}
    return values, fields, ""


def _render_form(request: Request, values: dict, error: str = "", status_code: int = 200, volver: str = ""):
    return render(request, "movimiento_form.html",
                  {**_form_context(values), "error": error, "volver": _volver(volver), "back_href": _list_url(volver)},
                  status_code=status_code)


@router.get("/movimientos/nuevo")
def movimiento_nuevo(request: Request, cuenta: str = "", tipo: str = "", destino: str = "", volver: str = ""):
    return _render_form(request, _blank(cuenta.strip().lower(), tipo.strip().lower(), destino.strip().lower()),
                        volver=volver)


def _free_external_id(base: str, fields: dict) -> tuple[str, bool]:
    """(external_id que usar, ya estaba guardado). El token solo delata un envío repetido si
    lo guardado con él es el MISMO movimiento (tipo, cuenta, destino, importe y fecha); si con
    el mismo formulario (botón Atrás del navegador) llega otro distinto, se guarda con un
    sufijo en vez de descartarlo."""
    candidate = base
    with db.connect() as con:
        for n in range(2, 60):
            row = con.execute("SELECT id FROM transactions WHERE external_id = ?", (candidate,)).fetchone()
            if row is None:
                return candidate, False
            t = repo.transaction(row["id"])
            if t and (t["kind"], t["account_key"], t["counterpart_key"] or None, abs(t["amount_cents"]),
                      t["date"]) == (fields["kind"], fields["account"], fields["counterpart"],
                                     fields["amount_cents"], fields["when"].isoformat()):
                return candidate, True
            candidate = f"{base}:{n}"
    return f"{base}:{secrets.token_hex(4)}", False


_SAVED_TOAST = {"gasto": "Gasto apuntado", "ingreso": "Ingreso apuntado",
                "traspaso": "Traspaso apuntado", "reembolso": "Reembolso apuntado"}


@router.post("/movimientos/nuevo")
def movimiento_crear(
    request: Request,
    tipo: str = Form("gasto"), amount: str = Form(""), description: str = Form(""),
    account: str = Form(""), destino: str = Form(""), category: str = Form(""),
    date_: str = Form("", alias="date"), note: str = Form(""), token: str = Form(""),
    volver: str = Form(""),
):
    back = _list_url(volver)
    values, fields, error = _read(tipo, amount, description, account, destino, category, date_, note, token)
    if fields is None:
        return _render_form(request, values, error, 422, volver)
    # Tolerante a un doble envío (la conexión se corta y el usuario repite): el token del
    # formulario va en external_id, que es único; si ya existe, ya estaba guardado.
    token = "".join(ch for ch in token if ch.isalnum())[:32]
    external_id = f"manual:{token}" if token else None
    if external_id:
        external_id, repeated = _free_external_id(external_id, fields)
        if repeated:
            return redirect_ok(back, _SAVED_TOAST[fields["kind"]])
    twin = None
    if fields["kind"] == "traspaso" and fields["counterpart"]:
        # Un traspaso con el ahorro que el banco ya trajo es el mismo dinero: repo no crea otra fila.
        twin = repo.bank_twin(fields["account"], fields["counterpart"], fields["amount_cents"], fields["when"])
    try:
        new_id = repo.add_transaction(fields["account"], fields["amount_cents"], fields["description"],
                                      when=fields["when"], kind=fields["kind"], category=fields["category"],
                                      counterpart=fields["counterpart"], note=fields["note"],
                                      external_id=external_id)
        if fields["category"]:
            categorizer.mark_manual(new_id)       # la eligió el dueño: nada automático la cambia
    except ValueError:
        return _render_form(request, values, "No se ha podido guardar: revisa la cuenta, la categoría y el importe.", 422, volver)
    except Exception as exc:  # p. ej. el mismo token guardado a la vez por otra petición
        if "UNIQUE" in str(exc):
            return redirect_ok(back, _SAVED_TOAST[fields["kind"]])
        raise
    if twin is not None:
        return redirect_ok(back, "El banco ya había traído ese traspaso: no se ha apuntado otra vez", "aviso")
    return redirect_ok(back, _SAVED_TOAST[fields["kind"]])


# ───────────────────────── detalle y edición ─────────────────────────

OUTSIDE = "fuera"     # «destino» de un traspaso del banco con una cuenta o bolsillo que Hucha no lleva


def _locked(t: dict) -> dict:
    """Campos que no se pueden cambiar desde aquí: en un movimiento de una retirada del ahorro,
    el tipo (y las cuentas); en un traspaso importado del banco que va a (o viene de) fuera de
    Hucha, solo la otra punta: si sigue siendo traspaso, sigue sin contrapartida y con su sentido."""
    if not t.get("withdrawal_id"):
        if t["is_transfer"] and not t.get("counterpart_key") and str(t.get("external_id") or "").startswith("eb"):
            return {"destino": OUTSIDE}
        return {}
    locked = {"tipo": t["kind"]}
    if t["withdrawal_link"] == "retirada":
        # La retirada sale de una libreta y llega a la cuenta donde luego entran los reembolsos:
        # ni el origen ni el destino se cambian desde aquí.
        locked["account"] = t["account_key"]
        locked["destino"] = t["counterpart_key"] or ""
    return locked


def _back_account(request: Request) -> str:
    return _volver(request.query_params.get("volver"))


def _learned(tx_id: int) -> dict | None:
    """Lo que Hucha recuerda para los movimientos de la otra parte de este (o None)."""
    try:
        return bank_sync.learn_rule_for(tx_id)
    except Exception:            # es un extra de la hoja: si falla, la hoja se pinta igual
        return None


def _render_detail(request: Request, t: dict, values: dict | None = None, error: str = "",
                   cat_error: str = "", status_code: int = 200, offer: dict | None = None):
    keys = (t["account_key"],) if t["is_transfer"] else ()
    ctx = _form_context(values or _values_from_tx(t), t)
    withdrawal = repo.withdrawal(t["withdrawal_id"]) if t.get("withdrawal_id") else None
    ctx.update({
        # `offer`: se acaba de cambiar el tipo y hay otros movimientos de la misma otra parte.
        # `learned`: decisión ya guardada para esa otra parte (se puede deshacer desde aquí).
        "offer": offer, "learned": None if offer else _learned(t["id"]),
        "t": _display(t, keys), "error": error, "cat_error": cat_error, "editing": bool(error),
        "source_label": categorizer.SOURCE_LABELS.get(t.get("category_source") or "")
        if t["kind"] in ("gasto", "reembolso") else None,
        "raw_text": (t.get("raw_description") or "").strip()
        if (t.get("raw_description") or "").strip() != (t["description"] or "").strip() else "",
        "locked": _locked(t), "withdrawal": withdrawal,
        "accs": repo.accounts_by_key(),
        # La lista desde la que se abrió (?volver=<cuenta>): va en la acción de los formularios
        # de la hoja y en su flecha, para volver a esa misma vista.
        "volver_q": ("?volver=" + _back_account(request)) if _back_account(request) else "",
        "back_href": _list_url(_back_account(request)),
    })
    return render(request, "movimiento_detalle.html", ctx, status_code=status_code)


def _get_tx(tx_id: int) -> dict:
    t = repo.transaction(tx_id)
    if t is None:
        raise HTTPException(404, "Movimiento no encontrado")
    return t


@router.get("/movimientos/{tx_id}")
def movimiento_detalle(request: Request, tx_id: TxId):
    return _render_detail(request, _get_tx(tx_id))


@router.post("/movimientos/{tx_id}")
def movimiento_guardar(
    request: Request, tx_id: TxId,
    tipo: str = Form(""), amount: str = Form(""), description: str = Form(""),
    account: str = Form(""), destino: str = Form(""), category: str = Form(""),
    date_: str = Form("", alias="date"), note: str = Form(""),
):
    t = _get_tx(tx_id)
    if t["pending"]:
        return _render_detail(request, t, error="Este movimiento aún está pendiente en el banco: se podrá cambiar "
                              "cuando el banco lo asiente. Mientras tanto solo se le puede poner la categoría.",
                              status_code=422)
    locked = _locked(t)
    # Un campo de fecha vaciado no mueve el movimiento a hoy: conserva su fecha.
    values, fields, error = _read(tipo or t["kind"], amount, description, account or t["account_key"],
                                  destino, category, date_.strip() or t["date"], note, "", locked)
    if fields is None:
        return _render_detail(request, t, values, error, status_code=422)
    if locked:
        if "tipo" in locked:
            fields.pop("kind", None)
        if "account" in locked:
            fields.pop("account", None)
        if t["kind"] != "traspaso" or "destino" in locked:
            fields.pop("counterpart", None)
    category_changed = (fields.get("kind", t["kind"]) in ("gasto", "reembolso")
                        and (fields.get("category") or None) != (t["category_key"] or None))
    try:
        repo.update_transaction(tx_id, **fields)
    except ValueError as exc:
        msg = str(exc)
        if msg == getattr(repo, "_LINKED_EDIT", None) or "retirada" in msg:
            msg = "Este movimiento es parte de una retirada del ahorro: el tipo y las cuentas se cambian desde Ahorro."
        else:
            msg = "No se ha podido guardar: revisa la cuenta, la categoría y el importe."
        return _render_detail(request, t, values, msg, status_code=422)
    toast = "Cambios guardados"
    if category_changed:
        more = _learn(tx_id, fields.get("kind", t["kind"]), fields.get("category"))
        toast += _more_text(more)
    # ¿Ha cambiado el tipo de una transferencia del banco? Se ofrece, aquí mismo, hacer lo mismo
    # con los demás movimientos de esa otra parte (y con los que lleguen). El cambio ya está guardado.
    try:
        offer = bank_sync.learn_offer(tx_id, t)
    except Exception:
        offer = None
    if offer:
        return _render_detail(request, _get_tx(tx_id), offer=offer)
    return redirect_ok(_list_url(_back_account(request)), toast)


@router.post("/movimientos/{tx_id}/contar")
def movimiento_contar(request: Request, tx_id: TxId, contar: str = Form("")):
    """Botón «No contar en mis totales» / «Volver a contar» de la hoja (repo.set_counted): el
    movimiento sigue en la lista y los saldos no cambian. Después, como al cambiar el tipo, se
    ofrece hacer lo mismo con los demás movimientos de esa otra parte."""
    t = _get_tx(tx_id)
    counted = contar == "1"
    try:
        repo.set_counted(tx_id, counted)
    except ValueError as exc:
        msg = str(exc)
        if "pendiente" in msg:
            msg = "Este movimiento aún está pendiente en el banco: se podrá cambiar cuando el banco lo asiente."
        elif "retirada" in msg:
            msg = "Este movimiento es parte de una retirada del ahorro: se cambia desde Ahorro."
        else:
            msg = "Este movimiento no se puede cambiar desde aquí."
        return _render_detail(request, t, error=msg, status_code=422)
    try:
        offer = bank_sync.learn_offer(tx_id, t)
    except Exception:
        offer = None
    if offer:
        return _render_detail(request, _get_tx(tx_id), offer=offer)
    return redirect_ok(_list_url(_back_account(request)),
                       "Vuelve a contar en tus totales" if counted else "Ya no cuenta en tus totales")


@router.post("/movimientos/{tx_id}/aprender")
def movimiento_aprender(request: Request, tx_id: TxId, otros: str = Form("")):
    """Respuesta a «¿Hacer lo mismo con los otros movimientos de <otra parte>?». `otros=1`: sí
    (se cambian y se recuerda para los que lleguen); cualquier otra cosa: solo este."""
    back = _list_url(_back_account(request))
    if repo.transaction(tx_id) is None:
        return redirect_ok(back, "Ese movimiento ya no existe", "aviso")
    if otros != "1":
        return redirect_ok(back, "Cambios guardados")
    try:
        done = bank_sync.learn_apply(tx_id)
    except Exception:
        done = None
    if done is None:
        return redirect_ok(back, "No se ha podido aplicar a los demás movimientos", "error")
    n = done["changed"]
    if n == 0:
        return redirect_ok(back, "Guardado. Los próximos entrarán igual")
    return redirect_ok(back, ("También 1 movimiento más" if n == 1 else f"También {n} movimientos más")
                       + ". Los próximos entrarán igual")


@router.post("/movimientos/{tx_id}/aprender/deshacer")
def movimiento_aprender_deshacer(request: Request, tx_id: TxId):
    """Deshace la decisión guardada para la otra parte de este movimiento: los que cambió vuelven
    a como estaban (salvo los que el dueño haya tocado después) y deja de aplicarse."""
    back = _list_url(_back_account(request))
    rule = _learned(tx_id)
    done = None
    if rule:
        try:
            done = bank_sync.learn_undo(rule["id"])
        except Exception:
            done = None
    if done is None:
        return redirect_ok(back, "No había nada que deshacer", "aviso")
    n = done["restored"]
    text = "Deshecho" + ("" if n == 0 else (": 1 movimiento vuelve a como estaba" if n == 1
                                             else f": {n} movimientos vuelven a como estaban"))
    if done["skipped"]:
        text += ". Los que cambiaste después se quedan como los dejaste"
    return redirect_ok(back, text)


def _learn(tx_id: int, kind: str, category: str | None) -> int:
    """Categoría puesta a mano: se marca y, en los gastos, se aprende la regla del comercio."""
    try:
        if kind == "gasto":
            return categorizer.learn(tx_id, category)
        categorizer.mark_manual(tx_id)
    except Exception:            # aprender es un extra: el cambio ya está guardado
        pass
    return 0


def _more_text(n: int) -> str:
    if not n:
        return ""
    return (". También 1 gasto más del mismo comercio" if n == 1
            else f". También {n} gastos más del mismo comercio")


@router.get("/movimientos/{tx_id}/categoria")
def movimiento_categoria_get(request: Request, tx_id: TxId):
    """Tras un 422 la hoja queda en esta URL: si se vuelve a pedir, es el detalle."""
    return _render_detail(request, _get_tx(tx_id))


@router.post("/movimientos/{tx_id}/categoria")
def movimiento_categoria(request: Request, tx_id: TxId, category: str = Form("")):
    t = _get_tx(tx_id)
    if t["kind"] not in ("gasto", "reembolso"):
        return _render_detail(request, t, cat_error="Solo los gastos y los reembolsos llevan categoría.",
                              status_code=422)
    cat = category.strip().lower() or None
    if cat and repo.category(cat) is None:
        return _render_detail(request, t, cat_error="Esa categoría ya no existe: elige otra.", status_code=422)
    try:
        repo.update_transaction(tx_id, category=cat)
    except ValueError:
        return _render_detail(request, t, cat_error="No se ha podido cambiar la categoría.", status_code=422)
    more = _learn(tx_id, t["kind"], cat)
    name = repo.category(cat)["name"] if cat else "Sin categoría"
    return redirect_ok(_list_url(_back_account(request)), f"Ahora en {name}" + _more_text(more))


@router.post("/movimientos/{tx_id}/eliminar")
def movimiento_eliminar(request: Request, tx_id: TxId):
    back = _list_url(_back_account(request))
    t = repo.transaction(tx_id)
    if t is None:
        return redirect_ok(back, "Ese movimiento ya no existe", "aviso")
    try:
        repo.delete_transaction(tx_id)
    except ValueError:
        return redirect_ok(back, "No se ha podido eliminar", "error")
    return redirect_ok(back, "Movimiento eliminado")
