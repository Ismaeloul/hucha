"""Consejo: las cuentas que hace Hucha para el asistente que ayuda a ahorrar.

Todo aquí es DETERMINISTA: sale de los datos guardados y de reglas escritas abajo, nunca de un
modelo. El asistente (app/assistant.py, app/assistant_actions.py) solo enseña estas cifras, con
los supuestos y los avisos que cada función devuelve junto a ellas.

Funciones que leen la base de datos (todas aceptan `today`):

* `situacion`            saldos, lo que falta por cobrarse este mes y el que viene, la nómina
                         que se espera, el reparto y el ahorro del periodo.
* `puedo_permitirmelo`   proyecta día a día el dinero disponible (Boursobank + Revolut) hasta
                         el final del mes que viene, con y sin una compra: ahora, el mes que
                         viene o en cuotas.
* `gasto_habitual`       gasto típico al mes por categoría (mediana de los últimos meses
                         completos), con y sin las transferencias a otras personas.
* `propuesta_reparto`    un reparto de la nómina razonado con esas cifras.
* `objetivo_lep`         cuánto falta para llenar el LEP y cuándo se llena a este ritmo.

Funciones puras (no leen nada; son las que prueban los tests de aritmética): `mediana`,
`proyectar`, `punto_mas_bajo`, `repartir_cuotas`, `recorte_necesario`, `evaluar`, `mes_de_llenado`.

AVISO DE HONRADEZ (regla del proyecto): las transferencias a otras personas que llegan del banco
se cuentan como gasto mientras el dueño no las revise, así que el «gastado» histórico está
inflado. `transferencias_a_otros` las mide y toda cifra que depende de ellas lleva su aviso
(`aviso_transferencias`); `gasto_habitual` da cada cifra con y sin ellas.

Importes: siempre céntimos enteros (claves `*_cents`). Fechas: `date`.
"""
from __future__ import annotations

from datetime import date, timedelta
from typing import Any

from . import bank_sync, categorizer, db, proximos, repo
from .web import eur

COLCHON_KEY = "consejo_colchon_cents"       # ajuste: por debajo de esto, el asistente avisa
COLCHON_DEFECTO = 10000                     # 100 €
LEP_TECHO_KEY = "lep_techo_cents"           # ajuste: tope legal del LEP (puede cambiar)
LEP_TECHO_DEFECTO = 1000000                 # 10.000 €

CUENTAS_DE_PAGO = ("boursobank", "revolut")  # el «dinero disponible»: de aquí sale lo que se paga
MESES_MIN, MESES_MAX = 3, 6                 # meses completos para el gasto habitual
DIAS_MES = 30                               # el gasto habitual de un mes se reparte en 30 días
MARGEN_PCT = 5                              # propuesta de reparto: margen para imprevistos (% de la nómina)
NOMINA_RETRASO_DIAS = 10                    # nómina sin llegar: hasta aquí se supone que llega mañana
CUOTAS_MIN, CUOTAS_MAX = 2, 24
SEMANAS_POR_MES = 52 / 12
ETIQUETAS_APP = ("Spliiit", "Sharesub", "Efectivo en cajero")   # descripciones que pone la importación


# ───────────────────────── aritmética (puro) ─────────────────────────

def mediana(values: list[int]) -> int:
    """Mediana entera (con número par de valores, la media de los dos centrales hacia abajo)."""
    if not values:
        return 0
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) // 2


def proyectar(today: date, saldo_cents: int, eventos: list[dict], gasto_mensual_cents: int,
              hasta: date) -> list[dict]:
    """Saldo al final de cada día, de hoy a `hasta` (los dos incluidos).

    `eventos`: [{'day': date, 'cents': int}] con signo (negativo = sale). Los de fecha anterior a
    hoy se aplican hoy (algo vencido que aún no se ha pagado); los posteriores a `hasta` no cuentan.
    `gasto_mensual_cents`: gasto del día a día de un mes; se resta a partir de MAÑANA a razón de
    un treintavo por día (acumulado, para no perder céntimos por redondeo)."""
    por_dia: dict[date, int] = {}
    for e in eventos:
        day = max(e["day"], today)
        if day <= hasta:
            por_dia[day] = por_dia.get(day, 0) + int(e["cents"])
    out = []
    saldo = int(saldo_cents)
    gastado = 0
    dias = max(0, (hasta - today).days)
    for k in range(dias + 1):
        day = today + timedelta(days=k)
        saldo += por_dia.get(day, 0)
        if k > 0 and gasto_mensual_cents > 0:
            acumulado = gasto_mensual_cents * k // DIAS_MES
            saldo -= acumulado - gastado
            gastado = acumulado
        out.append({"day": day, "saldo_cents": saldo})
    return out


def punto_mas_bajo(curva: list[dict]) -> dict:
    """{'cents', 'day'} del día con menos saldo (el primero si se repite)."""
    low = min(curva, key=lambda p: (p["saldo_cents"], p["day"]))
    return {"cents": low["saldo_cents"], "day": low["day"]}


def repartir_cuotas(importe_cents: int, n: int, inicio: date) -> list[dict]:
    """`n` pagos mensuales sin intereses, el primero el día `inicio`; la última cuota lleva el resto."""
    base = importe_cents // n
    importes = [base] * (n - 1) + [importe_cents - base * (n - 1)]
    return [{"day": repo.add_months(inicio, k), "cents": -c, "tipo": "compra", "nombre": f"Cuota {k + 1} de {n}"}
            for k, c in enumerate(importes)]


def recorte_necesario(today: date, saldo_cents: int, eventos: list[dict], gasto_mensual_cents: int,
                      hasta: date, colchon_cents: int) -> int | None:
    """Cuánto ahorro previsto (eventos de tipo 'ahorro') habría que dejar de apartar para que el
    saldo no baje del colchón en ningún día. 0 = no hace falta recortar; None = ni dejando de
    ahorrar se llega. Se recorta primero la aportación más cercana (por delante) al día más bajo."""
    evs = [dict(e) for e in eventos]
    total = 0
    for _ in range(4 * len(evs) + 4):
        low = punto_mas_bajo(proyectar(today, saldo_cents, evs, gasto_mensual_cents, hasta))
        falta = colchon_cents - low["cents"]
        if falta <= 0:
            return total
        antes = [e for e in evs if e.get("tipo") == "ahorro" and e["cents"] < 0 and max(e["day"], today) <= low["day"]]
        if not antes:
            return None
        e = max(antes, key=lambda x: x["day"])
        cut = min(falta, -e["cents"])
        e["cents"] += cut
        total += cut
    return None


def evaluar(today: date, saldo_cents: int, eventos: list[dict], pagos: list[dict],
            gasto_mensual_cents: int, hasta: date, colchon_cents: int) -> dict:
    """El resultado de una opción (los `eventos` de siempre más los `pagos` de la compra):
    {'minimo_cents', 'dia_minimo', 'baja_de_cero', 'baja_del_colchon', 'margen_cents' (mínimo menos
    colchón), 'recorte_ahorro_cents' (None = ni recortando), 'veredicto'}.
    Veredicto: 'cabe' | 'cabe_recortando_ahorro' | 'no_cabe'."""
    todos = list(eventos) + list(pagos)
    low = punto_mas_bajo(proyectar(today, saldo_cents, todos, gasto_mensual_cents, hasta))
    recorte = recorte_necesario(today, saldo_cents, todos, gasto_mensual_cents, hasta, colchon_cents)
    veredicto = "cabe" if recorte == 0 else ("no_cabe" if recorte is None else "cabe_recortando_ahorro")
    return {"minimo_cents": low["cents"], "dia_minimo": low["day"], "baja_de_cero": low["cents"] < 0,
            "baja_del_colchon": low["cents"] < colchon_cents, "margen_cents": low["cents"] - colchon_cents,
            "recorte_ahorro_cents": recorte, "veredicto": veredicto}


def mes_de_llenado(today: date, falta_cents: int, ritmo_cents: int) -> date | None:
    """Primer día del mes en que se llena algo a lo que le faltan `falta_cents` aportando
    `ritmo_cents` al mes desde el mes que viene. None si el ritmo no es positivo. Con 0 de falta,
    el mes en curso."""
    if falta_cents <= 0:
        return today.replace(day=1)
    if ritmo_cents <= 0:
        return None
    meses = -(-falta_cents // ritmo_cents)
    if meses > 1200:
        return None
    return repo.add_months(today.replace(day=1), meses)


# ───────────────────────── ajustes ─────────────────────────

def colchon_seguridad() -> int:
    return max(0, repo.get_cents(COLCHON_KEY, COLCHON_DEFECTO))


def lep_techo() -> int:
    techo = repo.get_cents(LEP_TECHO_KEY, LEP_TECHO_DEFECTO)
    return techo if techo > 0 else LEP_TECHO_DEFECTO


# ───────────────────────── transferencias a otras personas ─────────────────────────

def _es_transferencia_a_otro(row: Any) -> bool:
    """¿Es un GASTO llegado del banco que en realidad es una transferencia a otra parte (no un
    pago con tarjeta ni un recibo)? Solo filas importadas que el dueño no ha adoptado a mano; las
    etiquetas que pone la propia importación (cajero, plataformas de compartir) no cuentan."""
    if not str(row["external_id"] or "").startswith("eb:") or row["bank_auto"] == "manual":
        return False
    description = str(row["description"] or "")
    if description.startswith(ETIQUETAS_APP):
        return False
    raw, code = str(row["raw_description"] or ""), str(row["bank_code"] or "")
    if categorizer.is_card_text(f"{raw} {code}"):
        return False                # el banco lo marca como pago con tarjeta o recibo: es un gasto
    return any(categorizer.is_transfer_text(t) for t in (description, raw, code) if t.strip())


def transferencias_a_otros(start: date, end: date, accounts: tuple[str, ...] | None = None) -> dict:
    """Gastos asentados del rango que son transferencias a otras partes:
    {'cents', 'count', 'por_categoria': {clave o 'sin_categoria': céntimos}}."""
    sql = ("SELECT t.amount_cents, t.description, t.raw_description, t.bank_code, t.external_id, t.bank_auto,"
           " c.key AS category_key, a.key AS account_key FROM transactions t"
           " JOIN accounts a ON a.id = t.account_id LEFT JOIN categories c ON c.id = t.category_id"
           " WHERE t.kind = 'gasto' AND t.pending = 0 AND t.external_id LIKE 'eb:%'"
           " AND t.date >= ? AND t.date <= ?")
    with db.connect() as con:
        rows = con.execute(sql, (start.isoformat(), end.isoformat())).fetchall()
    total, count, cats = 0, 0, {}
    for r in rows:
        if accounts is not None and r["account_key"] not in accounts:
            continue
        if not _es_transferencia_a_otro(r):
            continue
        cents = abs(r["amount_cents"])
        total += cents
        count += 1
        key = r["category_key"] or repo.NO_CATEGORY
        cats[key] = cats.get(key, 0) + cents
    return {"cents": total, "count": count, "por_categoria": cats}


def aviso_transferencias(start: date, end: date, cuando: str = "este mes") -> dict | None:
    """El aviso que acompaña a un «gastado» del rango, o None si no hay nada que avisar:
    {'cents', 'count', 'pct' (sobre el gastado del rango), 'texto'}."""
    t = transferencias_a_otros(start, end)
    if t["cents"] <= 0:
        return None
    gastado = repo.spend_total(start, end)
    pct = min(100, round(100 * t["cents"] / gastado)) if gastado > 0 else 100
    texto = (f"{cuando.capitalize()} el gasto incluye {eur(t['cents'])} en transferencias a otras personas "
             f"({t['count']}) que quizá no son gasto: están contadas como gasto hasta que las revises.")
    return {"cents": t["cents"], "count": t["count"], "pct": pct, "texto": texto}


# ───────────────────────── gasto habitual ─────────────────────────

def _meses_completos(today: date) -> list[date]:
    """Primer día de cada mes natural COMPLETO con datos, del más antiguo al más reciente
    (como mucho MESES_MAX): desde el primer mes entero tras el primer gasto hasta el mes pasado."""
    with db.connect() as con:
        first = con.execute("SELECT MIN(date) FROM transactions WHERE kind = 'gasto' AND pending = 0").fetchone()[0]
    primero = repo._try_date(first)
    if primero is None:
        return []
    inicio = primero if primero.day == 1 else repo.add_months(primero.replace(day=1), 1)
    ultimo = repo.add_months(today.replace(day=1), -1)
    out = []
    mes = ultimo
    while mes >= inicio.replace(day=1) and len(out) < MESES_MAX:
        out.append(mes)
        mes = repo.add_months(mes, -1)
    return out[::-1]


def _dia_a_dia(start: date, end: date) -> tuple[int, int]:
    """(con, sin) transferencias: gasto de las cuentas de pago en el rango SIN la categoría
    «suscripciones» (esas se proyectan aparte, una a una)."""
    con_t = 0
    for key in CUENTAS_DE_PAGO:
        con_t += max(0, repo.spend_total(start, end, account=key)
                     - repo.spend_total(start, end, account=key, category="suscripciones"))
    t = transferencias_a_otros(start, end, CUENTAS_DE_PAGO)
    fuera = t["cents"] - t["por_categoria"].get("suscripciones", 0)
    return con_t, max(0, con_t - fuera)


def gasto_habitual(today: date | None = None) -> dict:
    """Gasto típico al mes: la mediana de los últimos meses naturales completos (de 3 a 6; con
    menos se usa lo que haya y se dice).

    {'meses': ['2026-09', …], 'n', 'total_cents', 'total_sin_transferencias_cents',
     'transferencias_cents' (mediana mensual), 'pct_transferencias',
     'categorias': [{'key', 'name', 'cents', 'sin_transferencias_cents'}] (de mayor a menor),
     'dia_a_dia_cents', 'dia_a_dia_sin_transferencias_cents' (cuentas de pago, sin suscripciones:
     lo que usa la proyección), 'base' ('meses_completos' | 'mes_en_curso' | 'sin_datos'),
     'fiabilidad' ('alta' | 'media' | 'baja'), 'avisos': [texto]}."""
    today = today or date.today()
    meses = _meses_completos(today)
    avisos: list[str] = []
    base = "meses_completos"
    rangos = [repo.month_range(m) for m in meses]
    factor = None                   # para estimar con el mes en curso: (días del mes) / (días pasados)
    if not rangos:
        start = today.replace(day=1)
        dias = (today - start).days + 1
        if dias >= 10 and repo.spend_breakdown(start, today)["gross_cents"] > 0:
            base, rangos, factor = "mes_en_curso", [(start, today)], (DIAS_MES, dias)
            avisos.append(f"Aún no hay ningún mes completo guardado: la cifra es una estimación con los "
                          f"{dias} días de este mes, poco fiable.")
        else:
            return {"meses": [], "n": 0, "total_cents": 0, "total_sin_transferencias_cents": 0,
                    "transferencias_cents": 0, "pct_transferencias": 0, "categorias": [],
                    "dia_a_dia_cents": 0, "dia_a_dia_sin_transferencias_cents": 0, "base": "sin_datos",
                    "fiabilidad": "baja", "fiabilidad_dia_a_dia": "baja",
                    "avisos": ["No hay historia suficiente para saber cuánto sueles gastar: hace falta al menos "
                               "un mes completo de movimientos."]}

    def escala(cents: int) -> int:
        return cents * factor[0] // factor[1] if factor else cents

    totales, totales_sin, transfer, dia, dia_sin = [], [], [], [], []
    por_cat: dict[str, list[tuple[int, int]]] = {}
    nombres: dict[str, str] = {c["key"]: c["name"] for c in repo.categories()}
    nombres[repo.NO_CATEGORY] = "Sin categoría"
    for start, end in rangos:
        total = repo.spend_total(start, end)
        t = transferencias_a_otros(start, end)
        totales.append(escala(total))
        totales_sin.append(escala(max(0, total - t["cents"])))
        transfer.append(escala(t["cents"]))
        d_con, d_sin = _dia_a_dia(start, end)
        dia.append(escala(d_con))
        dia_sin.append(escala(d_sin))
        vistos = set()
        for c in repo.spend_by_category(start, end):
            vistos.add(c["key"])
            nombres.setdefault(c["key"], c["name"])
            fuera = t["por_categoria"].get(c["key"], 0)
            por_cat.setdefault(c["key"], []).append((escala(c["spent_cents"]), escala(max(0, c["spent_cents"] - fuera))))
        for key in por_cat:
            if key not in vistos:
                por_cat[key].append((0, 0))
    n = len(rangos)
    categorias = []
    for key, valores in por_cat.items():
        valores = valores + [(0, 0)] * (n - len(valores))       # categoría que no existía en algún mes
        con_t, sin_t = mediana([v[0] for v in valores]), mediana([v[1] for v in valores])
        if con_t or sin_t:
            categorias.append({"key": key, "name": nombres.get(key, key), "cents": con_t,
                               "sin_transferencias_cents": sin_t})
    categorias.sort(key=lambda c: (-c["cents"], c["name"]))
    total = mediana(totales)
    total_transfer = mediana(transfer)
    pct = min(100, round(100 * sum(transfer) / sum(totales))) if sum(totales) > 0 else 0
    if base == "meses_completos" and n < MESES_MIN:
        avisos.append(f"Solo hay {n} mes{'es' if n != 1 else ''} completo{'s' if n != 1 else ''} guardado"
                      f"{'s' if n != 1 else ''}: la cifra es orientativa (lo normal es mirar de {MESES_MIN} a {MESES_MAX}).")
    if sum(transfer) > 0:
        avisos.append(f"El gasto de esos meses incluye transferencias a otras personas (alrededor de "
                      f"{eur(total_transfer)} al mes, el {pct} % del gasto) que quizá no son gasto: están contadas "
                      "como gasto hasta que las revises. Por eso cada cifra va con y sin ellas.")
    if base != "meses_completos" or n < 2 or pct > 40:
        fiabilidad = "baja"
    elif n < MESES_MIN or pct > 15:
        fiabilidad = "media"
    else:
        fiabilidad = "alta"
    # El día a día SIN transferencias sale de pagos con tarjeta y recibos: su fiabilidad solo
    # depende de cuánta historia hay, no de cuánto pesan las transferencias.
    if base != "meses_completos" or n < 2:
        fiabilidad_dia = "baja"
    else:
        fiabilidad_dia = "media" if n < MESES_MIN else "alta"
    return {"meses": [m.strftime("%Y-%m") for m in meses], "n": n if base == "meses_completos" else 0,
            "fiabilidad_dia_a_dia": fiabilidad_dia,
            "total_cents": total, "total_sin_transferencias_cents": mediana(totales_sin),
            "transferencias_cents": total_transfer, "pct_transferencias": pct, "categorias": categorias,
            "dia_a_dia_cents": mediana(dia), "dia_a_dia_sin_transferencias_cents": mediana(dia_sin),
            "base": base, "fiabilidad": fiabilidad, "avisos": avisos}


# ───────────────────────── lo que entra y lo que sale ─────────────────────────

def disponible() -> dict:
    """El dinero del que salen los pagos: {'cents' (Boursobank + Revolut), 'cuentas': {clave: céntimos},
    'dudosos': [nombres de cuentas cuyo saldo Hucha no lleva al día]}."""
    cuentas = repo.accounts_by_key()
    conocidos = proximos.saldos_conocidos()
    saldos = {k: (cuentas.get(k) or {}).get("balance_cents") or 0 for k in CUENTAS_DE_PAGO}
    dudosos = [(cuentas.get(k) or {}).get("name") or k for k in CUENTAS_DE_PAGO if k not in conocidos]
    return {"cents": sum(saldos.values()), "cuentas": saldos, "dudosos": dudosos}


def ingreso_esperado(today: date | None = None, hasta: date | None = None) -> dict:
    """La nómina que se espera, por el concepto guardado y lo que suele llegar.

    {'modo' (repo.salary_mode), 'importe_cents', 'base' ('nominas' | 'reparto'), 'n' (nóminas
    usadas), 'dia_habitual' (día del mes en que suele llegar, o None), 'dia_de_cobro' (ajuste),
    'periodo': (inicio, fin), 'llegada_este_periodo' (bool), 'llegada_cents', 'llegada_el',
    'fechas': [date] (días en que se cuenta una nómina de hoy a `hasta`), 'avisos': [texto]}."""
    today = today or date.today()
    hasta = hasta or repo.month_range(repo.add_months(today.replace(day=1), 1))[1]
    modo = repo.salary_mode()
    start, end = repo.pay_period(today)
    avisos: list[str] = []
    previsto = repo.get_cents("salary_cents")
    importe, base, n, dia_habitual = previsto, "reparto", 0, None
    if modo == "concepto":
        rows = repo.salary_rows(today - timedelta(days=200), today)[-MESES_MAX:]
        if rows:
            importe, base, n = mediana([r["amount_cents"] for r in rows]), "nominas", len(rows)
            dia_habitual = mediana([int(r["date"][8:10]) for r in rows])
    actual = repo.salary_received(start, end)
    llegada = actual["cents"] > 0
    fechas: list[date] = []
    if modo == "falta":
        avisos.append("Hucha aún no sabe cuál de tus ingresos es la nómina: uso el importe y el día de cobro del "
                      "reparto y doy por llegada la de este periodo.")
    elif not llegada:
        if (today - start).days <= NOMINA_RETRASO_DIAS:
            if today + timedelta(days=1) <= hasta:
                fechas.append(today + timedelta(days=1))
            avisos.append(f"La nómina de este periodo (día de cobro {start.day}) aún no ha llegado: supongo que "
                          "entra mañana.")
        else:
            avisos.append(f"No encuentro la nómina del periodo que empezó el {start.day} de "
                          f"{repo.MESES_LARGOS[start.month - 1]}: no la cuento. Si ya llegó, revisa el concepto "
                          "de tu nómina en el reparto.")
    if importe <= 0:
        avisos.append("No hay importe de nómina (ni nóminas reconocidas ni cifra en el reparto): la proyección "
                      "no cuenta ningún ingreso.")
    siguiente = end + timedelta(days=1)
    for _ in range(6):
        if siguiente > hasta:
            break
        p_start, p_end = repo.pay_period(siguiente)
        if modo == "falta" or repo.salary_received(p_start, p_end)["cents"] <= 0:
            fechas.append(siguiente)                # si ya llegó por adelantado, no se cuenta otra vez
        siguiente = p_end + timedelta(days=1)
    return {"modo": modo, "importe_cents": max(0, importe), "base": base, "n": n,
            "dia_habitual": dia_habitual, "dia_de_cobro": repo.get_int("payday", 1),
            "periodo": (start, end), "llegada_este_periodo": llegada or modo == "falta",
            "llegada_cents": actual["cents"], "llegada_el": actual["date"],
            "fechas": fechas if importe > 0 else [], "avisos": avisos}


def otros_ingresos_habituales(today: date | None = None) -> int:
    """Mediana mensual de lo que entra en las cuentas de pago y NO es la nómina (ingresos de otras
    personas, devoluciones apuntadas como ingreso…), en los meses completos del gasto habitual.
    Es solo informativo: la proyección no lo cuenta, porque nada dice que vaya a repetirse."""
    today = today or date.today()
    valores = []
    for mes in _meses_completos(today):
        start, end = repo.month_range(mes)
        total = sum(repo.income_total(start, end, account=key) for key in CUENTAS_DE_PAGO)
        nomina = sum(r["amount_cents"] for r in repo.salary_rows(start, end))
        valores.append(max(0, total - nomina))
    return mediana(valores)


def cargos(today: date, hasta: date) -> tuple[list[dict], list[str]]:
    """(eventos, avisos) de lo que se va a cobrar de hoy a `hasta`: cada cargo de cada suscripción
    (el importe íntegro que sale de la cuenta) y cada cuota aplazada sin pagar (las vencidas, hoy)."""
    eventos: list[dict] = []
    avisos: list[str] = []
    subs = repo.load_subscriptions(today)[0]
    limite = max(repo.month_range(today)[1], proximos.ventana(today, proximos.aviso_dias())["fin"])
    cobradas = repo.subscriptions_charged([s for s in subs if s["next"] <= limite], today)
    sin_cambio = []
    for s in subs:
        dia_cobro = max(1, min(31, int(s.get("billing_day") or 1)))
        day, primero = s["next"], True
        while day <= hasta:
            if not (primero and s["id"] in cobradas):
                if s["eur_cents"] is None:
                    sin_cambio.append(s["name"])
                eventos.append({"day": day, "cents": -(s["eur_cents"] or 0), "tipo": "suscripcion",
                                "nombre": s["name"], "cuenta": s["account"]})
            primero = False
            day = repo.next_billing(dia_cobro, day + timedelta(days=1))
    if sin_cambio:
        avisos.append("Sin tipo de cambio y por tanto sin restar: " + ", ".join(sorted(set(sin_cambio))) + ".")
    vencidas = 0
    for p in repo.load_plans():
        total = len(p["installments"])
        for k, c in enumerate(p["installments"], 1):
            if c["paid"] or c["due"] > hasta:
                continue
            vencidas += 1 if c["due"] < today else 0
            eventos.append({"day": c["due"], "cents": -c["amount_cents"], "tipo": "cuota",
                            "nombre": f"{p['name']} ({k} de {total})", "cuenta": p["account"],
                            "vencida": c["due"] < today})
    if vencidas:
        avisos.append(f"Hay {vencidas} cuota{'s' if vencidas != 1 else ''} vencida{'s' if vencidas != 1 else ''} "
                      "sin marcar como pagada: la cuento como si se cobrara hoy.")
    eventos.sort(key=lambda e: (e["day"], e["nombre"]))
    return eventos, avisos


def liquidacion_tarjeta(today: date | None = None) -> dict:
    """La tarjeta de débito diferido de Boursobank: las compras de un mes no salen de la cuenta
    una a una, sino todas juntas en un solo cargo a primeros del mes siguiente («Liquidación de la
    tarjeta de débito diferido»). {'cents': la mediana de ese cargo en los últimos meses completos
    seguidos que lo tienen (0 si no hay al menos 2: no es una costumbre), 'dia': el día del mes
    en que suele llegar, 'n'}. Sirve para restarlo de golpe en su día y no a trocitos."""
    today = today or date.today()
    primero = repo.add_months(today.replace(day=1), -MESES_MAX)
    por_mes: dict[str, int] = {}
    dias: list[int] = []
    with db.connect() as con:
        rows = con.execute(
            "SELECT t.date, t.amount_cents, t.raw_description FROM transactions t JOIN accounts a ON a.id = t.account_id"
            " WHERE a.key = 'boursobank' AND t.kind = 'gasto' AND t.pending = 0 AND t.is_demo = 0"
            " AND t.external_id LIKE 'eb:%' AND t.date >= ? AND t.date < ?",
            (primero.isoformat(), today.replace(day=1).isoformat())).fetchall()
    for r in rows:
        first = str(r["raw_description"] or "").split(" | ")[0]
        if not bank_sync._RE_SETTLEMENT.match(bank_sync._words(first).strip()):
            continue
        por_mes[r["date"][:7]] = por_mes.get(r["date"][:7], 0) + abs(r["amount_cents"])
        dias.append(int(r["date"][8:10]))
    seguidos = []
    mes = repo.add_months(today.replace(day=1), -1)
    while mes.strftime("%Y-%m") in por_mes:
        seguidos.append(por_mes[mes.strftime("%Y-%m")])
        mes = repo.add_months(mes, -1)
    if len(seguidos) < 2:
        return {"cents": 0, "dia": 1, "n": len(seguidos)}
    return {"cents": mediana(seguidos), "dia": min(28, max(1, mediana(dias))), "n": len(seguidos)}


_ORDEN_FIABILIDAD = ("baja", "media", "alta")
PESO_TRANSFERENCIAS_MEDIA, PESO_TRANSFERENCIAS_BAJA = 15, 40     # % del día a día que son transferencias


def fiabilidad_con_transferencias(habitual: dict, dudoso: bool = False) -> dict:
    """La fiabilidad de una respuesta que usa el día a día SIN transferencias a otras personas.

    Esa cifra supone que ninguna de esas transferencias es gasto. Si pesan mucho (más del 15 % del
    día a día con ellas: media; más del 40 %: baja), la respuesta depende de una suposición que el
    dueño aún no ha revisado, y se dice. Nunca sube la fiabilidad que da la historia.
    {'fiabilidad', 'transferencias_cents' (al mes), 'pct', 'aviso' (texto o None)}."""
    con_t, sin_t = habitual["dia_a_dia_cents"], habitual["dia_a_dia_sin_transferencias_cents"]
    extra = max(0, con_t - sin_t)
    pct = round(100 * extra / con_t) if con_t > 0 else 0
    nivel = habitual["fiabilidad_dia_a_dia"]
    if pct > PESO_TRANSFERENCIAS_BAJA:
        tope = "baja"
    elif pct > PESO_TRANSFERENCIAS_MEDIA:
        tope = "media"
    else:
        tope = "alta"
    nivel = min(nivel, tope, key=_ORDEN_FIABILIDAD.index)
    if dudoso:
        nivel = "baja"
    aviso = None
    if extra > 0:
        aviso = (f"Esta cuenta no trata como gasto tus transferencias a otras personas (unos {eur(extra)} al mes, "
                 f"el {pct} % de tu día a día). Si sí son gasto, te quedan {eur(extra)} menos cada mes de lo que "
                 "sale aquí.")
    return {"fiabilidad": nivel, "transferencias_cents": extra, "pct": pct, "aviso": aviso}


def _plan(today: date, hasta: date) -> dict:
    """Todo lo que la proyección da por hecho: saldo, eventos (cargos, nóminas y lo que el reparto
    manda apartar para el ahorro y para mamá), gasto del día a día y avisos."""
    saldo = disponible()
    ingreso = ingreso_esperado(today, hasta)
    eventos, avisos = cargos(today, hasta)
    avisos = list(ingreso["avisos"]) + avisos
    if saldo["dudosos"]:
        avisos.insert(0, "El saldo de " + " y ".join(saldo["dudosos"]) + " no está al día en Hucha (ni lo da el "
                      "banco ahora ni lo has puesto a mano): la proyección parte de una cifra que puede no ser real.")
    for day in ingreso["fechas"]:
        eventos.append({"day": day, "cents": ingreso["importe_cents"], "tipo": "nomina", "nombre": "Nómina"})
    rep = repo.reparto(today)
    ahorro_mes, mama_mes = repo.get_cents("savings_cents"), repo.get_cents("mom_cents")
    falta_ahorro = max(0, rep["savings"]["expected_cents"] - rep["savings"]["done_cents"])
    falta_mama = max(0, rep["mom"]["expected_cents"] - rep["mom"]["done_cents"])
    if falta_ahorro:
        eventos.append({"day": today, "cents": -falta_ahorro, "tipo": "ahorro", "nombre": "Ahorro de este periodo"})
    if falta_mama:
        eventos.append({"day": today, "cents": -falta_mama, "tipo": "mama", "nombre": "A mamá, este periodo"})
    siguiente = rep["end"] + timedelta(days=1)
    for _ in range(6):
        if siguiente > hasta:
            break
        if ahorro_mes > 0:
            eventos.append({"day": siguiente, "cents": -ahorro_mes, "tipo": "ahorro", "nombre": "Ahorro del periodo siguiente"})
        if mama_mes > 0:
            eventos.append({"day": siguiente, "cents": -mama_mes, "tipo": "mama", "nombre": "A mamá, periodo siguiente"})
        siguiente = repo.pay_period(siguiente)[1] + timedelta(days=1)
    habitual = gasto_habitual(today)
    avisos += habitual["avisos"]
    dia = habitual["dia_a_dia_sin_transferencias_cents"]
    if 0 < ingreso["importe_cents"] < dia:
        otros = otros_ingresos_habituales(today)
        avisos.append(f"Tu gasto habitual del día a día ({eur(dia)} al mes, sin transferencias) es mayor que tu "
                      f"nómina ({eur(ingreso['importe_cents'])}). Hucha solo cuenta la nómina como ingreso seguro"
                      + (f"; además suelen entrarte unos {eur(otros)} al mes que no son nómina y que aquí no se cuentan"
                         if otros > 0 else "")
                      + ", así que la proyección sale más negativa de lo que quizá sea.")
    # La tarjeta de débito diferido: su parte del día a día no sale poco a poco sino de golpe a
    # primeros de mes. Se quita del goteo diario y se pone como un cargo en su día.
    tarjeta = liquidacion_tarjeta(today)
    lote = min(tarjeta["cents"], dia)
    if lote > 0:
        mes = today.replace(day=1)
        for _ in range(4):
            cuando = mes.replace(day=tarjeta["dia"])
            if cuando > hasta:
                break
            # Este mes: solo si aún no ha llegado (si ya pasó su día, se resta hoy). Los siguientes, siempre.
            if mes > today or not _liquidada(mes, today):
                eventos.append({"day": cuando, "cents": -lote, "tipo": "tarjeta", "cuenta": "boursobank",
                                "nombre": "Tarjeta de débito diferido (lo comprado el mes anterior)"})
            mes = repo.add_months(mes, 1)
    return {"saldo": saldo, "ingreso": ingreso, "eventos": eventos, "avisos": avisos, "reparto": rep,
            "habitual": habitual, "gasto_mensual_cents": dia - lote, "tarjeta_diferida_cents": lote,
            "tarjeta_diferida_dia": tarjeta["dia"],
            "falta_ahorro_cents": falta_ahorro,
            "ahorro_en_horizonte_cents": -sum(e["cents"] for e in eventos if e["tipo"] == "ahorro")}


def _liquidada(mes: date, today: date) -> bool:
    """¿Ya ha llegado este mes el cargo de la tarjeta de débito diferido?"""
    with db.connect() as con:
        rows = con.execute(
            "SELECT t.raw_description FROM transactions t JOIN accounts a ON a.id = t.account_id"
            " WHERE a.key = 'boursobank' AND t.kind = 'gasto' AND t.is_demo = 0 AND t.external_id LIKE 'eb%'"
            " AND t.date >= ? AND t.date <= ?", (mes.isoformat(), today.isoformat())).fetchall()
    return any(bank_sync._RE_SETTLEMENT.match(bank_sync._words(str(r["raw_description"] or "").split(" | ")[0]).strip())
               for r in rows)


def _horizonte(today: date) -> date:
    """Último día del mes natural que viene."""
    return repo.month_range(repo.add_months(today.replace(day=1), 1))[1]


def _dia_mes_que_viene(today: date, nominas: list[date]) -> date:
    """Día en que se haría una compra «el mes que viene»: el 1, o el día de la nómina si esta
    llega en los diez primeros días de ese mes."""
    primero = repo.add_months(today.replace(day=1), 1)
    cerca = [d for d in nominas if primero <= d <= primero + timedelta(days=9)]
    return cerca[0] if cerca else primero


# ───────────────────────── situación ─────────────────────────

def situacion(today: date | None = None) -> dict:
    """Foto de hoy para aconsejar. Claves: 'saldos' [{key, name, cents}], 'disponible_cents'
    (Boursobank + Revolut), 'ahorro_total_cents', 'por_cobrar_este_mes' y 'por_cobrar_mes_que_viene'
    ({'total_cents', 'cargos': [{day, nombre, tipo, cuenta, cents}]}), 'nomina' (ver
    `ingreso_esperado`), 'reparto' (lo previsto y lo hecho en el periodo), 'ahorro'
    (periodo y mes natural), 'colchon_seguridad_cents', 'gastado_este_mes_cents', 'supuestos', 'avisos'."""
    today = today or date.today()
    hasta = _horizonte(today)
    fin_mes = repo.month_range(today)[1]
    eventos, avisos = cargos(today, hasta)
    ingreso = ingreso_esperado(today, hasta)
    avisos = list(ingreso["avisos"]) + avisos
    saldo = disponible()
    if saldo["dudosos"]:
        avisos.insert(0, "El saldo de " + " y ".join(saldo["dudosos"]) + " no está al día en Hucha.")

    def bloque(desde: date, fin: date) -> dict:
        filas = [e for e in eventos if desde <= max(e["day"], today) <= fin]
        return {"total_cents": -sum(e["cents"] for e in filas),
                "cargos": [{"day": e["day"], "nombre": e["nombre"], "tipo": e["tipo"], "cuenta": e["cuenta"],
                            "cents": -e["cents"]} for e in filas]}

    rep = repo.reparto(today)
    mes_ini = today.replace(day=1)
    flujo = repo.savings_flow(mes_ini, fin_mes)
    aviso = aviso_transferencias(mes_ini, fin_mes)
    if aviso:
        avisos.append(aviso["texto"])
    pieza = lambda p: {"previsto_cents": p["expected_cents"], "hecho_cents": p["done_cents"]}   # noqa: E731
    return {
        "hoy": today,
        "saldos": [{"key": a["key"], "name": a["name"], "cents": a["balance_cents"] or 0} for a in repo.accounts()],
        "disponible_cents": saldo["cents"], "ahorro_total_cents": repo.savings_total(),
        "por_cobrar_este_mes": bloque(today, fin_mes),
        "por_cobrar_mes_que_viene": bloque(fin_mes + timedelta(days=1), hasta),
        "nomina": ingreso,
        "reparto": {"periodo": (rep["start"], rep["end"]), "nomina": pieza(rep["salary"]),
                    "mama": pieza(rep["mom"]), "ahorro": pieza(rep["savings"]),
                    "revolut": pieza(rep["revolut"]) | {"semanal_cents": rep["revolut"]["weekly_cents"]},
                    "swile_mensual_cents": repo.get_cents("swile_monthly_cents")},
        "ahorro": {"aportado_periodo_cents": rep["savings"]["done_cents"],
                   "previsto_periodo_cents": rep["savings"]["expected_cents"],
                   "aportado_mes_cents": flujo["in_cents"], "sacado_mes_cents": flujo["out_cents"]},
        "colchon_seguridad_cents": colchon_seguridad(),
        "otros_ingresos_habituales_cents": otros_ingresos_habituales(today),
        "gastado_este_mes_cents": repo.spend_total(mes_ini, fin_mes),
        "transferencias_este_mes_cents": aviso["cents"] if aviso else 0,
        "supuestos": ["«Disponible» es Boursobank más Revolut: Swile solo sirve para comida y el ahorro no se toca.",
                      "Los cargos son el importe íntegro que sale de la cuenta, sin restar lo que recibes por "
                      "compartir una suscripción.",
                      "«otros_ingresos_habituales» es lo que suele entrar al mes sin ser nómina: es un dato, no "
                      "se cuenta como ingreso seguro."],
        "avisos": avisos,
    }


# ───────────────────────── ¿puedo permitírmelo? ─────────────────────────

ETIQUETAS_OPCION = {"ahora": "Comprarlo ahora", "mes_que_viene": "Comprarlo el mes que viene",
                    "cuotas": "Comprarlo ahora en cuotas"}
VEREDICTOS = {"cabe": "cabe", "cabe_recortando_ahorro": "solo cabe ahorrando menos", "no_cabe": "no cabe"}


def puedo_permitirmelo(importe_cents: int, cuando: str = "ahora", cuotas: int | None = None,
                       today: date | None = None) -> dict:
    """¿Cabe una compra de `importe_cents`? Proyecta día a día el dinero disponible (Boursobank +
    Revolut) de hoy al final del mes que viene y compara: sin la compra, comprándolo ahora, el mes
    que viene y, si se pide `cuotas` (2-24, mensuales, sin intereses, la primera hoy), a plazos.

    {'importe_cents', 'pedida' (clave de la opción por la que se pregunta), 'desde', 'hasta',
     'disponible_hoy_cents', 'colchon_seguridad_cents', 'gasto_dia_a_dia_mes_cents',
     'sin_compra': evaluar(...), 'opciones': [{'clave', 'etiqueta', 'pagos': [{day, cents}], ...evaluar,
     'ahorro_posible_cents' (de lo previsto en el horizonte, lo que aún se podría apartar)}],
     'ahorro': {'previsto_periodo_cents', 'hecho_periodo_cents', 'falta_periodo_cents',
     'previsto_en_horizonte_cents'}, 'nominas': [{day, cents}], 'supuestos', 'avisos'}.
    Lanza ValueError si el importe no es positivo o las cuotas están fuera de rango."""
    today = today or date.today()
    if importe_cents <= 0:
        raise ValueError("El importe tiene que ser mayor que cero.")
    if cuando not in ("ahora", "mes_que_viene"):
        raise ValueError("«cuando» tiene que ser ahora o mes_que_viene.")
    if cuotas is not None and not CUOTAS_MIN <= cuotas <= CUOTAS_MAX:
        raise ValueError(f"Las cuotas tienen que estar entre {CUOTAS_MIN} y {CUOTAS_MAX}.")
    hasta = _horizonte(today)
    plan = _plan(today, hasta)
    saldo, eventos, gasto = plan["saldo"]["cents"], plan["eventos"], plan["gasto_mensual_cents"]
    colchon = colchon_seguridad()
    previsto = plan["ahorro_en_horizonte_cents"]

    def opcion(clave: str, pagos: list[dict]) -> dict:
        r = evaluar(today, saldo, eventos, pagos, gasto, hasta, colchon)
        recorte = r["recorte_ahorro_cents"]
        return {"clave": clave, "etiqueta": ETIQUETAS_OPCION[clave],
                "pagos": [{"day": p["day"], "cents": -p["cents"]} for p in pagos if p["day"] <= hasta],
                "pagos_despues_cents": -sum(p["cents"] for p in pagos if p["day"] > hasta), **r,
                "ahorro_posible_cents": 0 if recorte is None else max(0, previsto - recorte)}

    compra = lambda day: [{"day": day, "cents": -importe_cents, "tipo": "compra", "nombre": "Compra"}]   # noqa: E731
    opciones = [opcion("ahora", compra(today)),
                opcion("mes_que_viene", compra(_dia_mes_que_viene(today, plan["ingreso"]["fechas"])))]
    if cuotas:
        op = opcion("cuotas", repartir_cuotas(importe_cents, cuotas, today))
        op["etiqueta"] = f"Comprarlo ahora en {cuotas} cuotas"
        op["cuotas"] = cuotas
        opciones.append(op)
    sin = evaluar(today, saldo, eventos, [], gasto, hasta, colchon)
    sin["ahorro_posible_cents"] = 0 if sin["recorte_ahorro_cents"] is None else max(0, previsto - sin["recorte_ahorro_cents"])
    avisos = list(plan["avisos"])
    if sin["veredicto"] != "cabe":
        avisos.insert(0, "Ojo: incluso sin la compra, con el reparto previsto el dinero disponible baja de tu colchón "
                         f"de seguridad ({eur(colchon)}) el {sin['dia_minimo'].day} de "
                         f"{repo.MESES_LARGOS[sin['dia_minimo'].month - 1]}.")
    rep = plan["reparto"]["savings"]
    habitual = plan["habitual"]
    fiable = fiabilidad_con_transferencias(habitual, bool(plan["saldo"]["dudosos"]))
    if fiable["aviso"]:
        avisos.append(fiable["aviso"])
    supuestos = [
        "Disponible = saldo de Boursobank más Revolut (pasar dinero de una a otra no cambia nada). Swile y el "
        "ahorro no se usan.",
        f"Horizonte: de hoy al {hasta.day} de {repo.MESES_LARGOS[hasta.month - 1]} (fin del mes que viene).",
        "Se restan en su día cada cargo de suscripción y cada cuota aplazada sin pagar, lo que falta por apartar "
        "este periodo para el ahorro y para mamá (hoy) y lo del periodo siguiente (el día de cobro).",
    ]
    if plan["ingreso"]["fechas"]:
        origen = (f"la mediana de tus últimas {plan['ingreso']['n']} nóminas" if plan["ingreso"]["base"] == "nominas"
                  else "la cifra de tu reparto")
        supuestos.append(f"Nómina: {eur(plan['ingreso']['importe_cents'])} ({origen}) el "
                         + ", ".join(f"{d.day} de {repo.MESES_LARGOS[d.month - 1]}" for d in plan["ingreso"]["fechas"]) + ".")
    else:
        supuestos.append("No se cuenta ninguna nómina dentro del horizonte.")
    if gasto > 0:
        supuestos.append(f"Gasto del día a día: {eur(gasto)} al mes desde mañana (tu gasto habitual con tarjeta y "
                         "recibos, sin suscripciones y sin transferencias a otras personas).")
    if plan["tarjeta_diferida_cents"]:
        supuestos.append(f"Tarjeta de débito diferido de Boursobank: lo que compras con ella no sale al momento, "
                         f"sino de golpe hacia el día {plan['tarjeta_diferida_dia']} del mes siguiente. Se restan "
                         f"{eur(plan['tarjeta_diferida_cents'])} ese día (la mediana de los últimos cargos) y no "
                         "poco a poco.")
    else:
        supuestos.append("No se resta gasto del día a día porque no hay historia para estimarlo: el resultado "
                         "es más optimista de lo real.")
    if cuotas:
        supuestos.append("Las cuotas son mensuales, sin intereses, y la primera se paga hoy.")
    return {"importe_cents": importe_cents, "pedida": "cuotas" if cuotas else cuando, "desde": today, "hasta": hasta,
            "disponible_hoy_cents": saldo, "colchon_seguridad_cents": colchon,
            "gasto_dia_a_dia_mes_cents": gasto,
            "tarjeta_diferida_mes_cents": plan["tarjeta_diferida_cents"],
            "gasto_dia_a_dia_con_transferencias_cents": habitual["dia_a_dia_cents"],
            "sin_compra": sin, "opciones": opciones,
            "ahorro": {"previsto_periodo_cents": rep["expected_cents"], "hecho_periodo_cents": rep["done_cents"],
                       "falta_periodo_cents": plan["falta_ahorro_cents"], "previsto_en_horizonte_cents": previsto},
            "nominas": [{"day": d, "cents": plan["ingreso"]["importe_cents"]} for d in plan["ingreso"]["fechas"]],
            "fiabilidad": fiable["fiabilidad"],
            "transferencias_dia_a_dia_mes_cents": fiable["transferencias_cents"],
            "supuestos": supuestos, "avisos": avisos}


# ───────────────────────── objetivo: llenar el LEP ─────────────────────────

def _lep_neto_mensual(today: date) -> list[int]:
    """Aportación neta al LEP (lo que entra por traspasos menos lo que sale) de cada mes natural
    completo desde su primer traspaso, como mucho MESES_MAX, del más antiguo al más reciente.
    Los intereses (un ingreso) no cuentan como aportación."""
    lep = repo.account("lep")
    if not lep:
        return []
    with db.connect() as con:
        rows = con.execute(
            "SELECT substr(date, 1, 7) AS mes, MIN(date) AS primero,"
            " SUM(CASE WHEN counterpart_account_id = ? THEN -amount_cents"      # entra desde otra cuenta
            "          WHEN account_id = ? THEN amount_cents ELSE 0 END) AS neto"  # sale (negativo) o entra de fuera (positivo)
            " FROM transactions WHERE kind = 'traspaso' AND pending = 0"
            " AND (account_id = ? OR counterpart_account_id = ?) GROUP BY mes ORDER BY mes",
            (lep["id"],) * 4).fetchall()
    if not rows:
        return []
    por_mes = {r["mes"]: r["neto"] for r in rows}
    primero = date.fromisoformat(rows[0]["primero"])
    inicio = primero if primero.day == 1 else repo.add_months(primero.replace(day=1), 1)
    mes = repo.add_months(today.replace(day=1), -1)
    out = []
    while mes >= inicio.replace(day=1) and len(out) < MESES_MAX:
        out.append(por_mes.get(mes.strftime("%Y-%m"), 0))
        mes = repo.add_months(mes, -1)
    return out[::-1]


def objetivo_lep(today: date | None = None) -> dict:
    """Llenar el LEP (primero el LEP; el Livret A, después).

    {'techo_cents', 'saldo_cents', 'falta_cents', 'lleno', 'pct', 'ritmo_cents' (al mes),
     'base' ('aportaciones' = media de los últimos meses completos | 'reparto' = lo que el reparto
     manda apartar, cuando no hay historia | 'sin_ritmo'), 'meses' (meses de la media),
     'mes_lleno' (date del día 1, o None), 'livret_a_cents', 'texto' (la línea de la tarjeta de
     Ahorro), 'avisos'}."""
    today = today or date.today()
    techo = lep_techo()
    cuentas = repo.accounts_by_key()
    saldo = (cuentas.get("lep") or {}).get("balance_cents") or 0
    falta = max(0, techo - saldo)
    netos = _lep_neto_mensual(today)
    avisos: list[str] = []
    if netos:
        ritmo, base = sum(netos) // len(netos), "aportaciones"
        if len(netos) < MESES_MIN:
            avisos.append(f"El ritmo sale de solo {len(netos)} mes{'es' if len(netos) != 1 else ''} completo"
                          f"{'s' if len(netos) != 1 else ''}: es orientativo.")
    else:
        ritmo, base = repo.get_cents("savings_cents"), "reparto"
        if ritmo > 0:
            avisos.append("Aún no hay meses completos con aportaciones al LEP: el ritmo es lo que tu reparto manda "
                          "apartar cada mes, suponiendo que todo va al LEP.")
    if ritmo <= 0:
        base = "sin_ritmo" if not netos else base
    mes = mes_de_llenado(today, falta, ritmo) if falta > 0 else None
    nombre_mes = (f"{repo.MESES_LARGOS[mes.month - 1]}" + (f" de {mes.year}" if mes.year != today.year else "")) if mes else ""
    if falta <= 0:
        texto = "El LEP está lleno: lo siguiente que ahorres, al Livret A."
    elif mes:
        texto = f"Te faltan {eur(falta)} para llenar el LEP · a este ritmo, en {nombre_mes}"
    else:
        texto = f"Te faltan {eur(falta)} para llenar el LEP"
    if falta > 0 and not mes:
        avisos.append("En los últimos meses no has aportado al LEP más de lo que has sacado: a este ritmo no se llena.")
    return {"techo_cents": techo, "saldo_cents": saldo, "falta_cents": falta, "lleno": falta <= 0,
            "pct": min(100, max(0, round(100 * saldo / techo))) if techo > 0 else 0,
            "ritmo_cents": ritmo, "base": base, "meses": len(netos), "mes_lleno": mes, "mes_lleno_texto": nombre_mes,
            "livret_a_cents": (cuentas.get("livret_a") or {}).get("balance_cents") or 0,
            "texto": texto, "avisos": avisos}


def repartir_aportacion(importe_cents: int) -> list[tuple[str, int]]:
    """A qué libreta va una aportación: primero el LEP hasta su techo y el resto al Livret A."""
    hueco = objetivo_lep()["falta_cents"]
    al_lep = min(importe_cents, hueco)
    out = []
    if al_lep > 0:
        out.append(("lep", al_lep))
    if importe_cents - al_lep > 0:
        out.append(("livret_a", importe_cents - al_lep))
    return out


# ───────────────────────── propuesta de reparto ─────────────────────────

def _redondea(cents: int, paso: int, arriba: bool) -> int:
    if cents <= 0:
        return 0
    return -(-cents // paso) * paso if arriba else cents // paso * paso


def propuesta_reparto(today: date | None = None) -> dict:
    """Un reparto de la nómina con sus cuentas a la vista.

    ahorro = nómina − a mamá − suscripciones (coste neto al mes) − cuotas aplazadas del mes que
    viene − gasto habitual del día a día (sin suscripciones ni transferencias a otras personas)
    − margen para imprevistos (MARGEN_PCT % de la nómina), redondeado hacia abajo a 10 €.
    Revolut cada semana = lo que sueles gastar desde Revolut al mes (más sus suscripciones)
    repartido en semanas, redondeado hacia arriba a 5 €.

    {'nomina_cents', 'base_nomina', 'mama_cents', 'suscripciones_cents', 'cuotas_cents',
     'dia_a_dia_cents', 'dia_a_dia_con_transferencias_cents', 'margen_cents', 'sobrante_cents',
     'revolut_semana_real_cents' (lo que gasta de verdad desde Revolut, por semana),
     'propuesta': {'ahorro_cents', 'revolut_semanal_cents'} o None, 'actual': {…mismas claves},
     'cambios': {'ahorro': céntimos, …} (solo lo que cambia; vacío si no hay base para proponer),
     'se_puede_proponer' (bool: hay nómina, al menos dos meses completos de historia y las cuentas
     cierran), 'destino_ahorro' (texto: primero LEP), 'fiabilidad', 'supuestos', 'avisos'}."""
    today = today or date.today()
    hasta = _horizonte(today)
    ingreso = ingreso_esperado(today, hasta)
    habitual = gasto_habitual(today)
    nomina = ingreso["importe_cents"]
    mama = repo.get_cents("mom_cents")
    subs = repo.load_subscriptions(today)
    suscripciones = max(0, subs[1])
    fin_mes = repo.month_range(today)[1]
    cuotas = sum(c["amount_cents"] for p in repo.load_plans() for c in p["installments"]
                 if not c["paid"] and fin_mes < c["due"] <= hasta)
    dia = habitual["dia_a_dia_sin_transferencias_cents"]
    margen = nomina * MARGEN_PCT // 100
    sobrante = nomina - mama - suscripciones - cuotas - dia - margen
    # Revolut: lo que sale de Revolut en un mes típico.
    revolut_mes = 0
    if habitual["base"] != "sin_datos":
        rangos = [repo.month_range(date.fromisoformat(m + "-01")) for m in habitual["meses"]] or \
                 [(today.replace(day=1), today)]
        valores = []
        for start, end in rangos:
            con_t = max(0, repo.spend_total(start, end, account="revolut")
                        - repo.spend_total(start, end, account="revolut", category="suscripciones"))
            t = transferencias_a_otros(start, end, ("revolut",))
            sin_t = max(0, con_t - (t["cents"] - t["por_categoria"].get("suscripciones", 0)))
            if habitual["base"] == "mes_en_curso":
                sin_t = sin_t * DIAS_MES // max(1, (today - today.replace(day=1)).days + 1)
            valores.append(sin_t)
        revolut_mes = mediana(valores)
    revolut_subs = sum(s["eur_cents"] or 0 for s in subs[0] if s["account"].lower() == "revolut" and not s["trial"])
    semanal = _redondea(round((revolut_mes + revolut_subs) / SEMANAS_POR_MES), 500, arriba=True)
    actual = {"ahorro_cents": repo.get_cents("savings_cents"), "revolut_semanal_cents": repo.get_cents("revolut_weekly_cents")}
    avisos = list(ingreso["avisos"]) + list(habitual["avisos"])
    # Solo se proponen cifras con base: nómina conocida, al menos dos meses completos de historia
    # y unas cuentas que cierren (que sobre algo después de lo fijo, el día a día y el margen).
    hay_base = nomina > 0 and habitual["fiabilidad_dia_a_dia"] != "baja"
    se_puede = hay_base and sobrante > 0
    propuesta = ({"ahorro_cents": _redondea(sobrante, 1000, arriba=False), "revolut_semanal_cents": semanal}
                 if se_puede else None)
    if not hay_base:
        avisos.append("Sin nómina conocida o con menos de dos meses completos de gastos no hay base para proponer "
                      "cifras: el reparto se queda como está.")
    elif not se_puede:
        otros = otros_ingresos_habituales(today)
        avisos.append("Con estas cifras las cuentas no cierran: lo fijo, el día a día y el margen suman más que la "
                      f"nómina (faltan {eur(-sobrante)} al mes), así que no propongo cifras nuevas"
                      + (f". Suelen entrarte además unos {eur(otros)} al mes que no son nómina y que no cuento"
                         if otros > 0 else "")
                      + ". Antes de fijar un ahorro, mira en qué se va el día a día.")
    cambios = {}
    if se_puede:
        if propuesta["ahorro_cents"] != actual["ahorro_cents"]:
            cambios["ahorro"] = propuesta["ahorro_cents"]
        if semanal > 0 and semanal != actual["revolut_semanal_cents"]:
            cambios["revolut_semanal"] = semanal
    fiable = fiabilidad_con_transferencias(habitual)
    if fiable["aviso"]:
        avisos.append(fiable["aviso"])
    lep = objetivo_lep(today)
    destino = ("Primero el LEP: le faltan " + eur(lep["falta_cents"]) + " para llenarse; el Livret A, después."
               if not lep["lleno"] else "El LEP ya está lleno: el ahorro va al Livret A.")
    return {"nomina_cents": nomina, "base_nomina": ingreso["base"], "mama_cents": mama,
            "suscripciones_cents": suscripciones, "cuotas_cents": cuotas, "dia_a_dia_cents": dia,
            "dia_a_dia_con_transferencias_cents": habitual["dia_a_dia_cents"],
            "margen_cents": margen, "margen_pct": MARGEN_PCT, "sobrante_cents": sobrante,
            "revolut_mes_cents": revolut_mes + revolut_subs, "revolut_semana_real_cents": semanal,
            "propuesta": propuesta, "actual": actual, "cambios": cambios, "se_puede_proponer": se_puede,
            "destino_ahorro": destino, "fiabilidad": fiable["fiabilidad"],
            "sobrante_con_transferencias_cents": sobrante - fiable["transferencias_cents"],
            "supuestos": [
                "Ahorro = nómina − a mamá − suscripciones (coste neto al mes) − cuotas aplazadas del mes que viene − "
                f"gasto habitual del día a día − margen del {MARGEN_PCT} % de la nómina; hacia abajo a 10 €.",
                "Revolut cada semana = lo que sueles gastar desde Revolut en un mes (más sus suscripciones) entre "
                "las semanas del mes; hacia arriba a 5 €.",
                "Lo de mamá no se toca: es decisión tuya.",
                "El día a día no cuenta las transferencias a otras personas (quizá no son gasto).",
            ], "avisos": avisos}
