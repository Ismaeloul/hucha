"""Ajustes: cuentas y conexiones, saldos a mano, reparto del mes, asistente y datos.

Pantalla honesta: las conexiones con los bancos todavía no existen. Aquí nunca
se pide una contraseña de banco ni se finge que algo está conectado; lo que
funciona hoy es poner los saldos a mano.

Rutas (todas las hojas son también páginas sueltas):
  GET  /ajustes                       pantalla principal
  GET  /ajustes/conexion/{key}        hoja de una cuenta (revolut | swile | boursobank)
  POST /ajustes/conexion/{key}
  GET  /ajustes/saldos                hoja con los cinco saldos
  POST /ajustes/saldos
  GET  /ajustes/reparto               hoja del reparto del mes
  POST /ajustes/reparto
  POST /ajustes/reparto/nomina        «Esta es mi nómina»: guarda el concepto de una sugerencia
  POST /ajustes/apariencia            tema de la app: claro | oscuro | auto
  POST /ajustes/avisos                días de antelación del aviso de «Próximos pagos» (1-14)
  POST /ajustes/asistente             guarda la clave y el modelo de Claude
  POST /ajustes/asistente/quitar      borra la clave
  POST /ajustes/asistente/probar      una petición mínima real a Anthropic (resultado en un aviso)
  POST /ajustes/asistente/opciones    interruptores ai_auto_categorize y ai_weekly_summary
  (las reglas de categorías, GET /ajustes/reglas, viven en app/routes/categorias.py)
  POST /ajustes/demo/cargar | /ajustes/demo/borrar | /ajustes/cambio | /ajustes/chat/vaciar
  GET  /ajustes/seguridad/clave       hoja para cambiar la contraseña
  POST /ajustes/seguridad/clave       (pide la actual; al cambiarla se cierran las demás sesiones)
  POST /ajustes/seguridad/sesiones    cierra las demás sesiones
  POST /ajustes/seguridad/sesion/{id} cierra una de las otras sesiones (id de auth.list_sessions)
  (cerrar la sesión de este navegador: POST /salir, en app/routes/acceso.py)
"""
import re
from datetime import date, datetime, timezone

from fastapi import APIRouter, Form, HTTPException, Request

from .. import ai, auth, db, fx, proximos, repo, seed, theme
from .. import backups, bank_sync, banking, swile_sync, zona
from ..web import fecha_corta, parse_cents, parse_int, redirect_ok, render

router = APIRouter()

CONEXIONES = ("boursobank", "revolut", "swile")
# Cuentas que se editan en la hoja de cada conexión (LEP y Livret A van con Boursobank).
CUENTAS_DE = {"boursobank": ("boursobank", "lep", "livret_a"), "revolut": ("revolut",), "swile": ("swile",)}
NEGATIVO_OK = {"boursobank", "revolut"}         # descubierto posible; el resto nunca baja de 0
NOMBRES = {"boursobank": "Boursobank", "revolut": "Revolut", "swile": "Swile",
           "lep": "LEP", "livret_a": "Livret A"}
ICONOS = {"boursobank": "account_balance", "revolut": "credit_card", "swile": "restaurant",
          "lep": "savings", "livret_a": "savings"}
UPDATED_KEY = "ajustes_saldo_{}"                 # ajuste propio: cuándo se puso el saldo a mano
SEMANAS_MES = 52 / 12

REPARTO_KEYS = {
    "salary": ("salary_cents", 0), "mom": ("mom_cents", 0),
    "savings": ("savings_cents", 0), "revolut_weekly": ("revolut_weekly_cents", 0),
    "swile_monthly": ("swile_monthly_cents", 0),
}
MODEL_RE = re.compile(r"^[A-Za-z0-9._:@/\-]{1,100}$")


# ───────────────────────── utilidades ─────────────────────────

def _input(cents: int | None) -> str:
    """Céntimos -> texto para un campo: 180000 -> '1800,00', -1250 -> '-12,50'."""
    if cents is None:
        return ""
    sign = "-" if cents < 0 else ""
    c = abs(int(cents))
    return f"{sign}{c // 100},{c % 100:02d}"


def _cuando(iso: str | None) -> str:
    """ISO 8601 -> 'hoy, 14:30' / 'ayer, 09:10' / '20 dic' ('' si no hay)."""
    if not iso:
        return ""
    try:
        dt = datetime.fromisoformat(str(iso))
    except ValueError:
        return ""
    hoy = date.today()
    if dt.date() == hoy:
        return f"hoy, {dt:%H:%M}"
    if (hoy - dt.date()).days == 1:
        return f"ayer, {dt:%H:%M}"
    texto = fecha_corta(dt.date())
    return texto if dt.year == hoy.year else f"{texto} {dt.year}"


def _estado(acc: dict) -> tuple[str, str]:
    """(texto, tono) del estado REAL de la conexión de una cuenta."""
    status = acc.get("connection_status") or "sin_conectar"
    conn = acc.get("connection") or "manual"
    if status == "conectada":
        return "Conectada", "mint"
    if status == "caducada":
        return "Permiso caducado", "warning"
    if conn in ("manual", "swile"):
        return "Manual", "neutral"
    if conn == "csv":
        return "Por CSV", "neutral"
    return "Sin conectar", "neutral"


def _actualizado(acc: dict, settings: dict) -> str:
    """Texto de la última actualización: saldo puesto a mano o sincronización real."""
    manual = settings.get(UPDATED_KEY.format(acc["key"]), "")
    sync = acc.get("last_sync") or ""
    if sync and sync > manual:
        # Sin conexión viva (se desconectó), esa fecha es solo la del último saldo que dio el banco.
        if acc.get("connection") == "enable_banking":
            return "Sincronizado " + _cuando(sync)
        return "Último saldo del banco: " + _cuando(sync)
    if manual:
        return "Puesto " + _cuando(manual)
    return "Aún no lo has actualizado"


def _cuentas() -> dict[str, dict]:
    """Las cinco cuentas decoradas (siempre existen; si faltara alguna, se crea)."""
    accs = repo.accounts_by_key()
    if any(k not in accs for k in repo.ACCOUNT_KEYS):
        seed.ensure_accounts()
        accs = repo.accounts_by_key()
    settings = repo.all_settings()
    out = {}
    for key in repo.ACCOUNT_KEYS:
        a = dict(accs[key])
        a["estado"], a["estado_tono"] = _estado(a)
        a["actualizado"] = _actualizado(a, settings)
        a["icono"] = ICONOS.get(key, "account_balance_wallet")
        out[key] = a
    # Conexión con el banco (app/bank_sync.py): el estado REAL manda sobre lo que diga la cuenta.
    fed = bank_sync.fed_keys()
    con_saldo = bank_sync.balance_keys()
    for key, a in out.items():
        a["fed"] = key in fed                       # sus movimientos llegan del banco
        a["saldo_banco"] = key in con_saldo         # y además su saldo lo fija el banco en cada sincronización
        if key in bank_sync.BANKS:
            banco = bank_sync.status_view(key)
            a["banco"] = banco
            if banco["connected"]:
                a["estado"], a["estado_tono"] = banco["label"], banco["tone"]
                partes = ["Sincronizado " + banco["last_sync_text"] if banco["last_sync_text"]
                          else "Sin sincronizar todavía"]
                if banco["valid_text"]:
                    partes.append(banco["valid_text"])
                a["actualizado"] = " · ".join(partes)
    # Swile (app/swile_sync.py): igual, manda el estado real de su conexión.
    sw = swile_sync.status_view()
    out["swile"]["swile"] = sw
    out["swile"]["saldo_banco"] = "swile" in swile_sync.balance_keys()   # su saldo lo fija Swile
    if sw["connected"]:
        out["swile"]["estado"], out["swile"]["estado_tono"] = sw["label"], sw["tone"]
        if sw["state"] == "conectada":
            out["swile"]["fed"] = True
            out["swile"]["actualizado"] = ("Sincronizado " + sw["last_sync_text"] if sw["last_sync_text"]
                                           else "Sin sincronizar todavía")
    return out


def _reparto_actual() -> dict:
    vals = {name: repo.get_cents(key, default) for name, (key, default) in REPARTO_KEYS.items()}
    vals["payday"] = max(1, min(31, repo.get_int("payday", 1)))
    return vals


def _colchon(r: dict) -> int:
    return r["salary"] - r["mom"] - r["savings"] - round(r["revolut_weekly"] * SEMANAS_MES)


def _guardar_saldo(key: str, cents: int) -> bool:
    """Fija el saldo solo si cambia (así no se «fija» una cuenta de ejemplo sin motivo)."""
    acc = repo.account(key)
    if acc is not None and acc["balance_cents"] == cents:
        return False
    repo.set_balance(key, cents)
    repo.set_setting(UPDATED_KEY.format(key), datetime.now().replace(microsecond=0).isoformat())
    return True


def _leer_saldo(key: str, text: str) -> tuple[int | None, str]:
    """(céntimos o None si el campo está vacío, error)."""
    if not (text or "").strip():
        return None, ""
    try:
        cents = parse_cents(text)
    except ValueError:
        return None, f"Revisa el saldo de {NOMBRES[key]}: usa un número como 1.234,56."
    acc = repo.account(key)
    if acc is not None and acc["balance_cents"] == cents:
        return cents, ""      # campo sin tocar (ya puede ser negativo por gastos o retiradas): no se valida ni se escribe
    if cents < 0 and key not in NEGATIVO_OK:
        return None, f"El saldo de {NOMBRES[key]} no puede ser negativo."
    return cents, ""


def _num_mensajes() -> int:
    with db.connect() as con:
        return con.execute("SELECT COUNT(*) FROM chat_messages").fetchone()[0]


# ───────────────────────── pantalla principal ─────────────────────────

def _pagina(request: Request, asistente_error: str = "", model_value: str | None = None, status_code: int = 200,
            tema_error: str = "", aviso_error: str = "", aviso_value: str | None = None):
    cuentas = _cuentas()
    reparto = _reparto_actual()
    key = repo.get_setting("anthropic_api_key", "")
    model = repo.get_setting("anthropic_model", "")
    rates, fetched = fx.get_rates()
    return render(request, "ajustes.html", {
        "cuentas": cuentas,
        "total": sum(a["balance_cents"] for a in cuentas.values()),
        "reparto": reparto, "colchon": _colchon(reparto),
        "revolut_mes": round(reparto["revolut_weekly"] * SEMANAS_MES),
        "key_saved": bool(key), "key_tail": key[-4:] if len(key) >= 8 else "",
        "model": model if model_value is None else model_value,
        "model_options": ai.model_options(model if model_value is None else model_value),
        "asistente_error": asistente_error,
        **_asistente_extra(),
        "demo": repo.has_demo(),
        "fx_fetched": fetched, "fx_count": max(0, len(rates) - 1) if fetched else 0,
        "mensajes": _num_mensajes(),
        "sesiones": auth.count_sessions(),
        "sesiones_lista": _sesiones(request),
        "intentos": _intentos(),
        "zona_problema": zona.problem(),
        "tema": theme.current(), "tema_error": tema_error,
        "aviso_dias": str(proximos.aviso_dias()) if aviso_value is None else aviso_value, "aviso_error": aviso_error,
        "aviso_min": proximos.AVISO_MIN, "aviso_max": proximos.AVISO_MAX,
        "tema_opciones": [(t, theme.LABELS[t]) for t in theme.THEMES],
        "copias": backups.status(),
    }, status_code=status_code)


@router.get("/ajustes")
def ajustes(request: Request):
    return _pagina(request)


# ───────────────────────── conexiones ─────────────────────────

def _conexion_form(request: Request, key: str, values: dict | None = None, error: str = "",
                   status_code: int = 200):
    cuentas = _cuentas()
    acc = cuentas[key]
    if values is None:
        values = {k: _input(cuentas[k]["balance_cents"]) for k in CUENTAS_DE[key]}
        values["manual"] = acc["connection"] == "manual"
        values["allowance"] = _input(repo.get_cents("swile_monthly_cents",
                                                    acc.get("monthly_allowance_cents") or 0))
    return render(request, "ajustes_conexion.html", {
        "key": key, "acc": acc, "cuentas": cuentas, "form": values, "error": error,
        "nombres": NOMBRES,
        "banco": acc.get("banco"), "eb_configured": banking.configured(), "demo": repo.has_demo(),
    }, status_code=status_code)


@router.get("/ajustes/conexion/{key}")
def conexion(request: Request, key: str):
    if key not in CONEXIONES:
        raise HTTPException(404, "Cuenta no encontrada")
    return _conexion_form(request, key)


@router.post("/ajustes/conexion/{key}")
def conexion_guardar(
    request: Request, key: str,
    boursobank: str = Form(""), lep: str = Form(""), livret_a: str = Form(""),
    revolut: str = Form(""), swile: str = Form(""),
    manual: str = Form(""), allowance: str = Form(""),
):
    if key not in CONEXIONES:
        raise HTTPException(404, "Cuenta no encontrada")
    textos = {"boursobank": boursobank, "lep": lep, "livret_a": livret_a, "revolut": revolut, "swile": swile}
    values = {k: textos[k] for k in CUENTAS_DE[key]}
    values["manual"] = bool(manual)
    values["allowance"] = allowance
    nuevos = {}
    alimentadas = bank_sync.balance_keys() | swile_sync.balance_keys()   # su saldo lo fija el banco o Swile: aquí no se toca
    for k in CUENTAS_DE[key]:
        if k in alimentadas:
            continue
        cents, error = _leer_saldo(k, textos[k])
        if error:
            return _conexion_form(request, key, values, error, status_code=422)
        if cents is not None:
            nuevos[k] = cents
    allowance_cents = None
    if key == "swile":
        try:
            allowance_cents = parse_cents(allowance)
        except ValueError:
            return _conexion_form(request, key, values, "Revisa la recarga mensual: usa un número como 240,00.",
                                  status_code=422)
        if allowance_cents < 0:
            return _conexion_form(request, key, values, "La recarga mensual no puede ser negativa.",
                                  status_code=422)
    try:
        for k, cents in nuevos.items():
            _guardar_saldo(k, cents)
        if key == "swile":
            repo.update_account("swile", monthly_allowance_cents=allowance_cents)
            repo.set_cents("swile_monthly_cents", allowance_cents)
        elif not bank_sync.status_view(key)["connected"]:
            acc = repo.account(key) or {}
            if manual and acc.get("connection") != "manual":
                repo.update_account(key, connection="manual")
            elif not manual and acc.get("connection") == "manual":
                # Vuelve a quedar a la espera de la conexión automática: sin conectar, que es la verdad.
                repo.update_account(key, connection="enable_banking", connection_status="sin_conectar")
    except ValueError:
        return _conexion_form(request, key, values, "No se ha podido guardar. Revisa los datos.", status_code=422)
    return redirect_ok("/ajustes", f"{NOMBRES[key]} guardado")


# ───────────────────────── saldos ─────────────────────────

def _saldos_form(request: Request, values: dict | None = None, error: str = "", status_code: int = 200):
    cuentas = _cuentas()
    if values is None:
        values = {k: _input(a["balance_cents"]) for k, a in cuentas.items()}
    return render(request, "ajustes_saldos.html", {
        "cuentas": cuentas, "form": values, "error": error, "nombres": NOMBRES,
        "orden": ("boursobank", "revolut", "swile", "lep", "livret_a"),
    }, status_code=status_code)


@router.get("/ajustes/saldos")
def saldos(request: Request):
    return _saldos_form(request)


@router.post("/ajustes/saldos")
def saldos_guardar(
    request: Request,
    boursobank: str = Form(""), lep: str = Form(""), livret_a: str = Form(""),
    revolut: str = Form(""), swile: str = Form(""),
):
    values = {"boursobank": boursobank, "lep": lep, "livret_a": livret_a, "revolut": revolut, "swile": swile}
    nuevos = {}
    del_banco = bank_sync.balance_keys() | swile_sync.balance_keys()   # lo fija el banco o Swile: lo escrito aquí se ignora
    for k in repo.ACCOUNT_KEYS:
        if k in del_banco:
            continue
        cents, error = _leer_saldo(k, values[k])
        if error:
            return _saldos_form(request, values, error, status_code=422)
        if cents is not None:
            nuevos[k] = cents
    try:
        cambiados = sum(1 for k, c in nuevos.items() if _guardar_saldo(k, c))
    except ValueError:
        return _saldos_form(request, values, "No se ha podido guardar. Revisa los saldos.", status_code=422)
    if not cambiados:
        return redirect_ok("/ajustes", "Sin cambios en los saldos")
    return redirect_ok("/ajustes", "Saldos guardados" if cambiados > 1 else "Saldo guardado")


# ───────────────────────── reparto ─────────────────────────

def _nomina_info(payday: int) -> dict:
    """Lo que la hoja del reparto enseña sobre cómo se reconoce la nómina (repo.is_salary):
    el modo, las frases guardadas y las sugerencias calculadas aquí con los datos."""
    phrases = repo.salary_phrases()
    candidatos = repo.salary_candidates()
    # Si la nómina reconocida suele llegar lejos del día de cobro guardado, se dice.
    dia = next((c["typical_day"] for c in candidatos if c["matched"]), None)
    lejos = dia is not None and min((dia - payday) % 31, (payday - dia) % 31) > repo.SALARY_GRACE_DAYS
    return {"mode": repo.salary_mode(phrases), "phrases": phrases, "candidatos": candidatos,
            "dia_sugerido": dia if lejos else None}


def _reparto_form(request: Request, values: dict | None = None, error: str = "", status_code: int = 200):
    r = _reparto_actual()
    if values is None:
        values = {k: _input(r[k]) for k in REPARTO_KEYS}
        values["payday"] = str(r["payday"])
    if values.get("salary_match") is None:
        values["salary_match"] = "\n".join(repo.salary_phrases())
    return render(request, "ajustes_reparto.html", {
        "form": values, "error": error, "semanas_mes": SEMANAS_MES, "nomina": _nomina_info(r["payday"]),
    }, status_code=status_code)


@router.get("/ajustes/reparto")
def reparto(request: Request):
    return _reparto_form(request)


@router.post("/ajustes/reparto")
def reparto_guardar(
    request: Request,
    salary: str = Form(""), payday: str = Form(""), mom: str = Form(""), savings: str = Form(""),
    revolut_weekly: str = Form(""), swile_monthly: str = Form(""),
    salary_match: str | None = Form(None), salary_match_sent: str = Form(""),
):
    if salary_match is None and salary_match_sent:      # un campo vacío llega como «no enviado»: la marca dice que sí estaba
        salary_match = ""
    values = {"salary": salary, "payday": payday, "mom": mom, "savings": savings,
              "revolut_weekly": revolut_weekly, "swile_monthly": swile_monthly, "salary_match": salary_match}
    etiquetas = {"salary": "la nómina", "mom": "lo de mamá", "savings": "el ahorro",
                 "revolut_weekly": "lo de Revolut", "swile_monthly": "la recarga de Swile"}
    cents = {}
    for k in REPARTO_KEYS:
        text = values[k]
        if not text.strip():
            cents[k] = 0
            continue
        try:
            cents[k] = parse_cents(text)
        except ValueError:
            return _reparto_form(request, values, f"Revisa {etiquetas[k]}: usa un número como 1.800,00.",
                                 status_code=422)
        if cents[k] < 0:
            return _reparto_form(request, values, f"{etiquetas[k].capitalize()} no puede ser negativo.",
                                 status_code=422)
    if cents["salary"] <= 0:
        return _reparto_form(request, values, "Pon cuánto cobras al mes.", status_code=422)
    day = parse_int(payday, 0)
    if not 1 <= day <= 31:
        return _reparto_form(request, values, "El día de cobro tiene que estar entre 1 y 31.", status_code=422)
    if salary_match is not None:        # el campo no viene en un formulario antiguo: entonces no se toca
        problema = _concepto_error(salary_match)
        if problema:
            return _reparto_form(request, values, problema, status_code=422)
    for k, (setting, _default) in REPARTO_KEYS.items():
        repo.set_cents(setting, cents[k])
    repo.set_setting("payday", day)
    aviso = ""
    if salary_match is not None:
        aviso = _concepto_aviso(repo.set_salary_phrases(salary_match))
    try:
        repo.update_account("swile", monthly_allowance_cents=cents["swile_monthly"])
    except ValueError:
        pass
    if aviso:
        return redirect_ok("/ajustes", "Reparto guardado. " + aviso, "aviso")
    return redirect_ok("/ajustes", "Reparto guardado")


def _concepto_aviso(phrases: list[str]) -> str:
    """Aviso (no error) sobre los conceptos recién guardados: el que no coincide con ningún
    ingreso de Boursobank, o el que lleva números que suelen cambiar cada mes. '' si todo bien
    o si aún no hay ingresos con los que comparar."""
    if not phrases or not repo.salary_matches_any():
        return ""
    for phrase in phrases:
        if not repo.salary_matches([phrase]):
            texto = f"Ojo: «{phrase}» no coincide con ningún ingreso de Boursobank."
            if any(ch.isdigit() for ch in phrase):
                texto += " Quítale los números (fechas, referencias): cambian cada mes."
            else:
                texto += " Escríbelo como sale en la transferencia."
            return texto
    con_numeros = next((p for p in phrases if any(ch.isdigit() for ch in p)), None)
    if con_numeros:
        return (f"Ojo: «{con_numeros}» lleva números. Si son una fecha o una referencia, el mes que viene "
                "no coincidirá: deja solo el nombre de la empresa.")
    return ""


def _concepto_error(text: str) -> str:
    """Por qué no vale lo escrito en «Concepto de tu nómina» ('' si vale)."""
    lineas = [" ".join(l.split()) for l in (text or "").replace("\r", "\n").split("\n") if l.strip()]
    if len(text or "") > 2000 or len(lineas) > repo.MAX_SALARY_PHRASES:
        return f"Pon como mucho {repo.MAX_SALARY_PHRASES} conceptos de nómina, uno por línea."
    for linea in lineas:
        if len(linea) > repo.MAX_SALARY_PHRASE:
            return f"El concepto de la nómina es demasiado largo: como mucho {repo.MAX_SALARY_PHRASE} letras por línea."
        if len(repo.salary_norm(linea)) < repo.MIN_SALARY_PHRASE:
            return (f"«{linea}» no sirve como concepto de la nómina: coincidiría con casi todo. "
                    "Escribe el nombre de tu empresa tal como sale en la transferencia.")
    return ""


@router.post("/ajustes/reparto/nomina")
def reparto_nomina(request: Request, phrase: str = Form("")):
    """«Esta es mi nómina»: añade el concepto de una sugerencia a los que ya hubiera."""
    phrase = " ".join((phrase or "").split())
    problema = _concepto_error(phrase) if phrase else "Elige una de las transferencias de la lista."
    actuales = repo.salary_phrases()
    if not problema and len(actuales) >= repo.MAX_SALARY_PHRASES \
            and not repo.salary_phrase_in([phrase], actuales):
        problema = f"Ya tienes {repo.MAX_SALARY_PHRASES} conceptos de nómina: quita alguno antes de añadir otro."
    if problema:
        return _reparto_form(request, None, problema, status_code=422)
    repo.set_salary_phrases(actuales + [phrase])
    # Vuelve a la misma hoja: así el dueño ve la transferencia marcada y sigue con el resto.
    return redirect_ok("/ajustes/reparto", "Listo: ya sé cuál es tu nómina")


# ───────────────────────── apariencia ─────────────────────────

@router.post("/ajustes/apariencia")
def apariencia(request: Request, theme_value: str = Form("", alias="theme")):
    """Guarda el tema. La página que vuelve ya sale con él en <html>; app.js lo aplica
    sin recargar (Hucha.theme) y sin JavaScript el navegador recarga la página entera."""
    value = theme_value.strip().lower()
    if value not in theme.THEMES:
        return _pagina(request, tema_error="Elige claro, oscuro o automático.", status_code=422)
    repo.set_setting(theme.SETTING, value)
    mensajes = {"claro": "Tema claro", "oscuro": "Tema oscuro", "auto": "Tema automático: sigue el de tu dispositivo"}
    return redirect_ok("/ajustes", mensajes[value])


# ───────────────────────── avisos de pagos ─────────────────────────

@router.post("/ajustes/avisos")
def avisos(request: Request, dias: str = Form("")):
    """Con cuántos días de antelación se resalta un pago en «Próximos pagos» de Inicio."""
    text = dias.strip()
    n = parse_int(text, 0) if text.isdigit() else 0
    if not proximos.AVISO_MIN <= n <= proximos.AVISO_MAX:
        return _pagina(request, status_code=422, aviso_value=dias[:20],
                       aviso_error=f"Pon un número de días entre {proximos.AVISO_MIN} y {proximos.AVISO_MAX}.")
    repo.set_setting(proximos.AVISO_KEY, n)
    return redirect_ok("/ajustes", "Te avisaré con 1 día de antelación" if n == 1
                       else f"Te avisaré con {n} días de antelación")


# ───────────────────────── asistente ─────────────────────────

@router.post("/ajustes/asistente")
def asistente_guardar(request: Request, api_key: str = Form(""), model: str = Form("")):
    api_key = api_key.strip()
    model = model.strip()
    if api_key and (len(api_key) < 20 or len(api_key) > 300 or any(c.isspace() for c in api_key)):
        return _pagina(request, "Esa clave no parece completa. Cópiala entera desde la consola de Anthropic.",
                       model_value=model, status_code=422)
    if model and not MODEL_RE.match(model):
        return _pagina(request, "El nombre del modelo solo puede tener letras, números, puntos y guiones.",
                       model_value=model, status_code=422)
    if not api_key and model == repo.get_setting("anthropic_model", ""):
        return redirect_ok("/ajustes", "Sin cambios")
    if api_key:
        repo.set_setting("anthropic_api_key", api_key)
    repo.set_setting("anthropic_model", model)
    repo.set_setting(PRUEBA_KEY, "")        # la última prueba era con otra clave u otro modelo
    return redirect_ok("/ajustes", "Clave guardada" if api_key else "Modelo guardado")


@router.post("/ajustes/asistente/quitar")
def asistente_quitar():
    repo.set_setting("anthropic_api_key", "")
    repo.set_setting(PRUEBA_KEY, "")
    return redirect_ok("/ajustes", "Clave quitada")


PRUEBA_KEY = "ai_ultima_prueba"      # resultado de la última «Probar conexión» (JSON: ok, texto, cuándo)


def _asistente_extra() -> dict:
    """Interruptores de Claude y la última prueba de conexión, para la sección Asistente."""
    import json
    prueba = None
    try:
        data = json.loads(repo.get_setting(PRUEBA_KEY, "") or "null")
        if isinstance(data, dict) and isinstance(data.get("texto"), str):
            prueba = {"ok": bool(data.get("ok")), "texto": data["texto"], "cuando": _cuando(data.get("at"))}
    except ValueError:
        prueba = None
    return {
        "ai_auto_categorize": repo.get_setting("ai_auto_categorize", "1") == "1",
        "ai_weekly_summary": repo.get_setting("ai_weekly_summary", "1") == "1",
        "ai_prueba": prueba,
        "ai_offline": ai.offline(),
    }


@router.post("/ajustes/asistente/probar")
def asistente_probar():
    import json
    ok, texto = ai.probe()
    if repo.get_setting("anthropic_api_key", "") and not ai.offline():
        repo.set_setting(PRUEBA_KEY, json.dumps(
            {"ok": ok, "texto": texto, "at": datetime.now().replace(microsecond=0).isoformat()}, ensure_ascii=False))
    return redirect_ok("/ajustes", texto, "ok" if ok else "error")


@router.post("/ajustes/asistente/opciones")
def asistente_opciones(ai_auto_categorize: str = Form(""), ai_weekly_summary: str = Form("")):
    repo.set_setting("ai_auto_categorize", "1" if ai_auto_categorize else "0")
    repo.set_setting("ai_weekly_summary", "1" if ai_weekly_summary else "0")
    return redirect_ok("/ajustes", "Opciones de Claude guardadas")


# ───────────────────────── datos ─────────────────────────

@router.post("/ajustes/demo/cargar")
def demo_cargar():
    if repo.has_demo():
        return redirect_ok("/ajustes", "Los datos de ejemplo ya están cargados", "aviso")
    seed.load_demo()
    return redirect_ok("/ajustes", "Datos de ejemplo cargados")


@router.post("/ajustes/demo/borrar")
def demo_borrar():
    if not repo.has_demo():
        return redirect_ok("/ajustes", "No quedaban datos de ejemplo", "aviso")
    seed.clear_demo()
    return redirect_ok("/ajustes", "Datos de ejemplo borrados")


@router.post("/ajustes/cambio")
def cambio_actualizar():
    if fx.refresh_in_background(force=True):
        return redirect_ok("/ajustes", "Pidiendo el cambio de hoy. Tarda unos segundos.")
    return redirect_ok("/ajustes", "Ahora no se puede actualizar el cambio. Prueba en un rato.", "aviso")


@router.post("/ajustes/chat/vaciar")
def chat_vaciar():
    repo.clear_chat()
    return redirect_ok("/ajustes", "Conversación vaciada")


# ───────────────────────── seguridad ─────────────────────────

def _clave_form(request: Request, error: str = "", status_code: int = 200):
    return render(request, "ajustes_clave.html", {
        "error": error, "min_length": auth.MIN_LENGTH, "max_length": auth.MAX_LENGTH,
    }, status_code=status_code)


@router.get("/ajustes/seguridad/clave")
def clave(request: Request):
    return _clave_form(request)


@router.post("/ajustes/seguridad/clave")
def clave_guardar(request: Request, current: str = Form(""), password: str = Form(""), repeat: str = Form("")):
    problem = auth.password_problem(password, repeat)
    if problem:
        return _clave_form(request, problem, status_code=422)
    # Freno propio de esta sesión: los intentos fallidos de /entrar (de cualquiera en la red)
    # no impiden cambiar la contraseña a quien ya está dentro.
    attempt = auth.try_password(current, auth.session_client(auth.current_token(request)), known=True)
    if attempt.blocked:
        return _clave_form(request, f"Demasiados intentos. Espera {auth.wait_text(attempt.wait)} y vuelve a probar.",
                           status_code=422)
    if not attempt.ok:
        return _clave_form(request, "La contraseña actual no es esa.", status_code=422)
    auth.set_password(password)
    closed = auth.close_other_sessions(auth.current_token(request))
    extra = "" if not closed else (" Se ha cerrado 1 sesión más." if closed == 1
                                   else f" Se han cerrado {closed} sesiones más.")
    return redirect_ok("/ajustes", "Contraseña cambiada." + extra)


def _hora_local(moment) -> str:
    """Un instante UTC guardado por app/auth.py -> 'hoy a las 18:05' / 'el 3 dic a las 09:12' (hora del servidor)."""
    if moment is None:
        return ""
    local = moment.replace(tzinfo=timezone.utc).astimezone()
    day = "hoy" if local.date() == date.today() else "el " + fecha_corta(local.date())
    return f"{day} a las {local.strftime('%H:%M')}"


def _sesiones(request: Request) -> list[dict]:
    """Las sesiones abiertas, para la lista de Seguridad (nunca el token)."""
    rows = auth.list_sessions(auth.current_token(request))
    for s in rows:
        s["created_text"], s["seen_text"] = _hora_local(s["created"]), _hora_local(s["last_seen"])
    return rows


def _intentos() -> dict:
    data = auth.failures_summary()
    data["ultimo_texto"] = _hora_local(data["ultimo"])
    return data


@router.post("/ajustes/seguridad/sesion/{session_id}")
def sesion_cerrar(request: Request, session_id: str):
    """Cierra UNA de las otras sesiones (la de este navegador se cierra con «Cerrar sesión»)."""
    if auth.close_session_id(session_id, keep_token=auth.current_token(request)):
        return redirect_ok("/ajustes", "Sesión cerrada")
    return redirect_ok("/ajustes", "Esa sesión ya no estaba abierta", "aviso")


@router.post("/ajustes/seguridad/sesiones")
def sesiones_cerrar(request: Request):
    closed = auth.close_other_sessions(auth.current_token(request))
    if not closed:
        return redirect_ok("/ajustes", "No había más sesiones abiertas", "aviso")
    return redirect_ok("/ajustes", "1 sesión cerrada" if closed == 1 else f"{closed} sesiones cerradas")
