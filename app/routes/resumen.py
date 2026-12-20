"""Resumen semanal: una pantalla corta con la semana, una comparación y un par de consejos.

Las frases de siempre se calculan aquí al momento. Si hay clave de Anthropic y el ajuste
`ai_weekly_summary` es '1', el botón «Escribir con Claude» (POST /resumen/claude) pide
2-4 frases a partir de cifras AGREGADAS de la semana (totales por categoría y cuenta,
comparación con la semana anterior y el gasto más grande como comercio + importe) y las
guarda en `weekly_summaries` con un hash de esas cifras. Un GET nunca llama a la API.
"""
import hashlib
import json
import re
from datetime import date, timedelta

from fastapi import APIRouter, Form, Request

from .. import ai, categorizer, db, repo
from ..web import eur, eur_short, redirect_ok, render
from .movimientos import _display as _fila      # la fila de siempre: subtítulo, etiqueta e importe

router = APIRouter()

DIAS = ["L", "M", "X", "J", "V", "S", "D"]
DIAS_LARGOS = ["lunes", "martes", "miércoles", "jueves", "viernes", "sábado", "domingo"]


def _monday(text: str | None) -> date:
    today = date.today()
    cur = today - timedelta(days=today.weekday())
    try:
        d = date.fromisoformat((text or "").strip())
    except ValueError:
        return cur
    if d.year < 2000:
        return cur
    d -= timedelta(days=d.weekday())
    return min(d, cur)


def _sentences(total, prev_total, partial, days_n, bars, cats, week_start) -> list[str]:
    if total <= 0 and prev_total <= 0:
        return ["No hay gastos apuntados en esta semana."]
    out = []
    if total <= 0:
        out.append("Esta semana no has gastado nada" + (" por ahora." if partial else "."))
    else:
        out.append(f"{'Llevas' if partial else 'Has gastado'} {eur(total)} {'esta semana' if partial else 'en la semana'}"
                   f"{', unos ' + eur(total // max(days_n, 1)) + ' al día' if days_n else ''}.")
    if prev_total > 0:
        diff = total - prev_total
        pct = round(100 * abs(diff) / prev_total)
        ref = "los mismos días de la semana anterior" if partial else "la semana anterior"
        if pct < 5:
            out.append(f"Es casi lo mismo que en {ref}.")
        elif diff > 0:
            out.append(f"Es un {pct} % más que en {ref} ({eur(prev_total)}).")
        else:
            out.append(f"Es un {pct} % menos que en {ref} ({eur(prev_total)}).")
    elif total > 0:
        out.append("La semana anterior no tuviste gastos con los que comparar.")
    # La parte de un día se mide contra la suma de las barras (el gasto de cada día), no contra
    # el total de la semana: ese total lleva restados reembolsos que pueden haber llegado otro
    # día, y la división daría más del 100 %.
    bars_total = sum(b["cents"] for b in bars)
    if total > 0 and bars_total > 0:
        peak = max(bars, key=lambda b: b["cents"])
        share = min(100, round(100 * peak["cents"] / bars_total))
        if peak["cents"] > 0 and peak["cents"] >= bars_total * 0.4 and len([b for b in bars if b["cents"] > 0]) > 1:
            out.append(f"El {DIAS_LARGOS[peak['weekday']]} concentró {share} % del gasto.")
    return out[:3]


def _dia(text: str | None, start: date) -> date | None:
    """Día elegido en el gráfico. Solo vale un día de la semana que se enseña; sin elegir
    (o con algo que no es de esa semana) es HOY en la semana en curso y ninguno en las pasadas:
    lo de hoy es lo que más se mira, y en una semana pasada ningún día es «el natural»."""
    today = date.today()
    end = start + timedelta(days=6)
    try:
        d = date.fromisoformat((text or "").strip())
    except ValueError:
        d = None
    if d is not None and start <= d <= end:
        return d
    return today if start <= today <= end else None


def _day(day: date) -> dict:
    """Lo gastado un día, con la MISMA definición que su barra (repo.spend_breakdown: gastos
    menos reembolsos de ese día, sin bajar de cero; ni traspasos ni pendientes del banco).

    `rows` son los gastos y reembolsos del día, que es de donde sale la cifra: su suma
    (`gross` − `refunds`) es el total salvo cuando ese día devolvieron más de lo gastado
    (`sobra` > 0: el día cuenta como 0). Ingresos y traspasos no se listan (`otros` los cuenta)."""
    today = date.today()
    totals = repo.spend_breakdown(day, day)
    cats = [c for c in repo.spend_by_category(day, day) if c["spent_cents"] > 0]
    todos = repo.transactions(start=day, end=day)
    rows = [_fila(t, ()) for t in todos if t["kind"] in ("gasto", "reembolso")]
    return {
        "day": day, "today": day == today, "future": day > today,
        "spent": totals["spent_cents"], "gross": totals["gross_cents"], "refunds": totals["refunds_cents"],
        "sobra": max(0, totals["refunds_cents"] - totals["gross_cents"]),
        "cats": cats,
        # Cada categoría resta solo SUS reembolsos: si uno es de otra categoría (o de ninguna), no suman el total.
        "cats_gap": max(0, sum(c["spent_cents"] for c in cats) - totals["spent_cents"]),
        "rows": rows,
        "pendientes": sum(1 for t in rows if t.get("pending")),
        "otros": len(todos) - len(rows),
    }


def _week(start: date, dia: str | None = None) -> dict:
    """Todo lo que la pantalla necesita de una semana (empieza en `start`, lunes)."""
    today = date.today()
    end = start + timedelta(days=6)
    cur_monday = today - timedelta(days=today.weekday())
    es_actual = start == cur_monday
    days = repo.daily_spend(start, end)
    spent_by_day = {d["day"]: d["spent_cents"] for d in days}
    bars = []
    for i in range(7):
        d = start + timedelta(days=i)
        bars.append({"day": d, "weekday": i, "label": DIAS[i], "cents": spent_by_day.get(d, 0),
                     "today": d == today, "future": d > today})
    # Neto de la semana: gastos menos los reembolsos que han llegado en ella (repo.spend_breakdown).
    week_totals = repo.spend_breakdown(start, end)
    total = week_totals["spent_cents"]
    days_n = (min(today, end) - start).days + 1       # días transcurridos de la semana mostrada
    prev_start = start - timedelta(days=7)
    prev_end = prev_start + timedelta(days=(days_n - 1 if es_actual else 6))
    prev_total = repo.spend_total(prev_start, prev_end)
    top = max([b["cents"] for b in bars] + [1])
    elegido = _dia(dia, start)
    for b in bars:
        b["pct"] = round(100 * b["cents"] / top) if b["cents"] else 0
        b["selected"] = b["day"] == elegido
        b["href"] = f"?semana={start.isoformat()}&dia={b['day'].isoformat()}"
        b["name"] = DIAS_LARGOS[b["weekday"]]

    cats = [c for c in repo.spend_by_category(start, end) if c["spent_cents"] > 0]
    tips = []
    if cats and total > 0:
        c = cats[0]
        # El porcentaje solo se dice si las categorías suman el total de la semana (no es así
        # cuando un reembolso cae en otra categoría que su gasto, o en ninguna).
        share = f" ({c['share_pct']} % de la semana)" if sum(x["spent_cents"] for x in cats) == total else ""
        tips.append({"icon": c["icon"], "tone": "neutral",
                     "text": f"Lo que más pesa es {c['name'].lower()}: {eur(c['spent_cents'])}{share}."})
    # Categorías por encima del límite en el mes en el que acaba la semana.
    m_start, m_end = repo.month_range(min(end, today) if es_actual else end)
    over = [c for c in repo.spend_by_category(m_start, m_end) if c["over"]]
    for c in over[:1]:
        tips.append({"icon": "warning", "tone": "warning",
                     "text": f"{c['name']} ya pasa del límite del mes en {eur(-c['remaining_cents'])}."})
    subs = sum(c["spent_cents"] for c in cats if c["key"] == "suscripciones")
    if subs > 0:
        tips.append({"icon": "autorenew", "tone": "neutral", "text": f"Se han cobrado {eur(subs)} en suscripciones esta semana."})
    pend = repo.pending_refunds_cents()
    if pend > 0:
        tips.append({"icon": "undo", "tone": "neutral", "text": f"Te falta por recibir {eur(pend)} de lo que sacaste del ahorro."})
    tips = tips[:3]

    n = start.isocalendar()[1]
    rango = f"{start.day} {repo.MESES[start.month - 1]} – {end.day} {repo.MESES[end.month - 1]}"
    return {
        "start": start, "end": end, "rango": rango, "week_no": n, "es_actual": es_actual,
        "total": total, "refunds": week_totals["refunds_cents"], "gross": week_totals["gross_cents"],
        "prev_total": prev_total, "bars": bars, "tips": tips,
        # Las barras son el gasto de cada día; si suman más que el total es por reembolsos de otro día.
        "bars_gap": max(0, sum(b["cents"] for b in bars) - total),
        "sentences": _sentences(total, prev_total, es_actual, days_n if es_actual else 7, bars, cats, start),
        "diff": total - prev_total, "tiene_prev": prev_total > 0,
        "prev_q": (start - timedelta(days=7)).isoformat() if start.year >= 2000 else None,
        "next_q": (start + timedelta(days=7)).isoformat() if not es_actual else None,
        "top_short": eur_short(top) if top > 1 else "",
        "days_n": days_n, "cats": cats, "prev_start": prev_start, "prev_end": prev_end,
        "dia": _day(elegido) if elegido else None,
        "dia_q": elegido.isoformat() if elegido else "",
    }


# ───────────────────────── resumen con Claude ─────────────────────────

MAX_SUMMARY = 700


def figures(w: dict) -> dict:
    """Cifras AGREGADAS de la semana que se envían a Claude (y cuyo hash se guarda).
    Nada de IBAN, saldos ni movimientos sueltos, salvo el gasto más grande: su importe
    y el nombre limpio del comercio con las mismas reglas que al categorizar
    (`categorizer.claude_text_for`: nunca una transferencia); si no, «(sin nombre)»."""
    start, end = w["start"], w["end"]
    last = min(end, date.today()) if w["es_actual"] else end
    by_acc = repo.spend_by_account(start, last)
    names = {a["key"]: a["name"] for a in repo.accounts()}
    biggest = None
    for t in repo.transactions(kind="gasto", start=start, end=last):
        if t["pending"]:
            continue                      # los pendientes del banco no cuentan en ningún total
        if biggest is None or t["amount_cents"] < biggest["amount_cents"]:
            biggest = t
    big = None
    if biggest is not None:
        # Mismo filtro que la categorización: nunca una transferencia; del banco, solo tarjeta o recibo.
        merchant = categorizer.claude_text_for(biggest)
        big = {"comercio": merchant or "(sin nombre)", "importe": eur(-biggest["amount_cents"]),
               "categoria": biggest["category_name"] or "Sin categoría"}
    refunds = {}
    if w["refunds"]:
        # Con reembolsos se dan las tres cifras, para que el texto no mezcle bruto y neto.
        refunds = {"gastos_sin_restar_reembolsos": eur(w["gross"]), "reembolsos_recibidos": eur(w["refunds"]),
                   "nota": "gastado = gastos menos reembolsos recibidos en la semana. por_categoria y por_cuenta "
                           "llevan restados solo sus propios reembolsos: pueden sumar más que gastado. "
                           "El total bueno es gastado."}
    return {
        "semana": f"{start.isoformat()} a {end.isoformat()}",
        "semana_en_curso": w["es_actual"],
        "dias_contados": w["days_n"] if w["es_actual"] else 7,
        "gastado": eur(w["total"]),
        **refunds,
        "semana_anterior_mismos_dias" if w["es_actual"] else "semana_anterior": eur(w["prev_total"]),
        "por_categoria": {c["name"]: eur(c["spent_cents"]) for c in w["cats"]},
        "por_cuenta": {names.get(k, k): eur(v) for k, v in by_acc.items() if v},
        "gasto_mas_grande": big,
    }


def figures_hash(fig: dict) -> str:
    return hashlib.sha256(json.dumps(fig, sort_keys=True, ensure_ascii=False).encode("utf-8")).hexdigest()


def stored(week_start: date) -> dict | None:
    with db.connect() as con:
        row = con.execute("SELECT * FROM weekly_summaries WHERE week_start = ?",
                          (week_start.isoformat(),)).fetchone()
    return dict(row) if row else None


SYSTEM_RESUMEN = (
    "Escribes el resumen semanal de gastos de una app personal de ahorro. "
    "Responde en español de España con 2 a 4 frases cortas y sencillas, en un solo párrafo. "
    "Usa solo las cifras que te doy, escritas como 1.234,56 €. "
    "Sin saludos, sin títulos, sin listas, sin negritas y sin consejos de inversión.")


def _clean_summary(text: str) -> str:
    text = re.sub(r"[*#_`>]+", "", text or "")
    text = re.sub(r"^\s*[-•]\s*", "", text, flags=re.M)
    text = " ".join(text.split())
    if len(text) > MAX_SUMMARY:
        cut = text[:MAX_SUMMARY]
        text = cut[:cut.rfind(".") + 1] if "." in cut else cut.rstrip() + "…"
    return text.strip()


def write_with_claude(w: dict) -> str:
    """Pide el resumen a Claude y lo guarda. Lanza ai.ClaudeError con el motivo."""
    fig = figures(w)
    response = ai.create("resumen", {
        "max_tokens": 2000,
        "system": SYSTEM_RESUMEN,
        "messages": [{"role": "user", "content": "Cifras de la semana (JSON):\n"
                      + json.dumps(fig, ensure_ascii=False, indent=1)}],
    }, timeout=25.0)
    text = _clean_summary(ai.text_of(response))
    if len(text) < 10:
        raise ai.ClaudeError("Claude ha devuelto un texto vacío.")
    model = getattr(response, "model", None)
    model = model if isinstance(model, str) and model else ai.model_for("resumen")
    with db.connect() as con:
        con.execute(
            "INSERT INTO weekly_summaries (week_start, text, model, figures_hash, created_at)"
            " VALUES (?, ?, ?, ?, datetime('now'))"
            " ON CONFLICT(week_start) DO UPDATE SET text = excluded.text, model = excluded.model,"
            " figures_hash = excluded.figures_hash, created_at = excluded.created_at",
            (w["start"].isoformat(), text, model[:100], figures_hash(fig)))
    return text


def _claude_context(w: dict) -> dict:
    available, state, reason = ai.availability("resumen")
    saved = stored(w["start"])
    changed = bool(saved) and saved["figures_hash"] != figures_hash(figures(w))
    return {"claude": saved, "claude_changed": changed, "claude_available": available,
            "claude_state": state}


@router.get("/resumen")
def resumen(request: Request, semana: str = "", dia: str = ""):
    w = _week(_monday(semana), dia)
    return render(request, "resumen.html", {**w, **_claude_context(w), "claude_error": ""})


def _parse_semana(text: str) -> date | None:
    """Lunes de la semana pedida en el POST, o None si no es una fecha válida."""
    try:
        d = date.fromisoformat((text or "").strip())
    except ValueError:
        return None
    if not 2000 <= d.year <= 2100:
        return None
    return _monday(d.isoformat())


@router.post("/resumen/claude")
def resumen_claude(request: Request, semana: str = Form(""), dia: str = Form("")):
    start = _parse_semana(semana)
    if start is None:
        w = _week(_monday(""))
        return render(request, "resumen.html", {**w, **_claude_context(w),
                                                "claude_error": "Esa semana no es válida."}, status_code=422)
    back = f"/resumen?semana={start.isoformat()}"
    elegido = _dia(dia, start) if dia.strip() else None
    if elegido is not None:               # sin JavaScript: se vuelve al mismo día que se estaba mirando
        back += f"&dia={elegido.isoformat()}"
    available, _state, reason = ai.availability("resumen")
    if not available:
        return redirect_ok(back, "Claude no se ha usado. " + reason, "aviso")
    w = _week(start)
    try:
        write_with_claude(w)
    except ai.ClaudeError as exc:
        return redirect_ok(back, f"No se ha podido escribir con Claude: {exc} Se queda el texto de siempre.", "error")
    except Exception:
        return redirect_ok(back, "No se ha podido escribir con Claude. Se queda el texto de siempre.", "error")
    return redirect_ok(back, "Resumen escrito por Claude")
