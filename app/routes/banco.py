"""Conexión con los bancos a través de Enable Banking (solo lectura).

Rutas (todas detrás de la contraseña de Hucha, como el resto):
  GET  /banco                      preparación (guía, identificador, clave, dirección de vuelta) y estado
  POST /banco/credenciales         guarda el identificador y/o el fichero .pem (multipart)
  POST /banco/clave/quitar         borra el fichero de la clave
  POST /banco/redirect             fija o quita la dirección de vuelta escrita a mano
  POST /banco/comprobar            pregunta a Enable Banking por la aplicación y enseña la respuesta real
  GET  /banco/conectar/{key}       elegir el banco (key: boursobank | revolut)
  POST /banco/conectar/{key}       pide el permiso y manda el navegador al banco (303 a una URL https)
  GET  /banco/callback             aquí devuelve el banco al navegador (code + state, o error)
  POST /banco/callback             lo mismo pegando a mano la dirección a la que devolvió el banco
  GET  /banco/cuentas/{key}        qué cuenta del banco es cuál de Hucha
  POST /banco/cuentas/{key}        guarda el reparto y hace la primera importación
  POST /banco/sincronizar/{key}    «Sincronizar ahora» (campo opcional todo=1: vuelve a pedir todo el historial)
  GET  /banco/informe/{key}        resultado de la última importación
  POST /banco/revisar/{tx_id}      decide un traspaso «por revisar» (campo decision: sumar | incluido)
  POST /banco/desconectar/{key}    cierra el permiso; los movimientos se quedan

Nada de esto escribe en ningún registro el código de autorización, la clave ni un
JWT; el filtro de abajo quita además la query (lo que va tras «?») de TODAS las rutas
del registro de accesos de uvicorn: en /banco/callback lleva el código de autorización
y en otras pantallas lo que el dueño busca (nombres de personas, p. ej.).
"""
import json
import logging
import os
import re
from typing import Annotated
from urllib.parse import parse_qs, urlsplit

from fastapi import APIRouter, Form, Path, Request
from fastapi.responses import RedirectResponse
from starlette.concurrency import run_in_threadpool
from starlette.datastructures import UploadFile

from .. import auth, bank_sync, banking, db, repo
from ..banking import BankError
from ..web import redirect_ok, render

router = APIRouter()

BankKey = Annotated[str, Path(pattern="^(boursobank|revolut)$")]

PAISES = [
    ("FR", "Francia"), ("ES", "España"), ("LT", "Lituania"), ("IE", "Irlanda"), ("DE", "Alemania"),
    ("BE", "Bélgica"), ("NL", "Países Bajos"), ("LU", "Luxemburgo"), ("IT", "Italia"), ("PT", "Portugal"),
    ("AT", "Austria"), ("GB", "Reino Unido"), ("PL", "Polonia"), ("SE", "Suecia"), ("FI", "Finlandia"),
    ("DK", "Dinamarca"), ("NO", "Noruega"), ("EE", "Estonia"), ("LV", "Letonia"), ("CZ", "Chequia"),
    ("SK", "Eslovaquia"), ("HU", "Hungría"), ("RO", "Rumanía"), ("BG", "Bulgaria"), ("GR", "Grecia"),
    ("HR", "Croacia"), ("SI", "Eslovenia"), ("CY", "Chipre"), ("MT", "Malta"), ("IS", "Islandia"),
]
PAIS_CODES = {code for code, _ in PAISES}
BUSCA = {"boursobank": ("bourso",), "revolut": ("revolut",)}
TIPOS = {"CACC": "Cuenta corriente", "SVGS": "Cuenta de ahorro", "CARD": "Tarjeta", "CASH": "Efectivo",
         "LOAN": "Préstamo", "OTHR": "Otro tipo"}
HOST_RE = re.compile(r"^[A-Za-z0-9.\-]{1,253}(:\d{1,5})?$|^\[[0-9A-Fa-f:]{2,45}\](:\d{1,5})?$")
REDIRECT_RE = re.compile(r"^https?://[^\s/?#]{1,255}(/[^\s?#]{0,300})?$")
PUBLIC_RE = re.compile(r"^https?://[A-Za-z0-9.\-\[\]:]{1,255}$")       # solo esquema y máquina (con puerto)
CALLBACK_PATH = "/banco/callback"


class _HideQueries(logging.Filter):
    """El registro de accesos de uvicorn escribe la ruta con su query. La query puede llevar
    el código de autorización del banco (/banco/callback, también dentro de /entrar?next=…) o
    lo que el dueño busca en Movimientos: se sustituye SIEMPRE por '[oculto]' antes de
    escribirse. Los registros del contenedor se guardan en disco y a veces se comparten."""

    def filter(self, record: logging.LogRecord) -> bool:
        try:
            if isinstance(record.args, tuple):
                record.args = tuple(self._clean(a) for a in record.args)
            elif isinstance(record.msg, str):
                record.msg = self._clean(record.msg)
        except Exception:
            pass
        return True

    @classmethod
    def _clean(cls, value):
        if isinstance(value, str) and "?" in value and value.startswith(("/", "http://", "https://", "GET ", "POST ")):
            return value.split("?", 1)[0] + "?[oculto]"
        return value


_access_log = logging.getLogger("uvicorn.access")
if not any(isinstance(f, _HideQueries) for f in _access_log.filters):
    _access_log.addFilter(_HideQueries())


# ───────────────────────── utilidades ─────────────────────────

def derived_redirect_url(request: Request) -> str:
    """La dirección de vuelta que sale de cómo está entrando el dueño ahora mismo. Si el
    despliegue dice cuál es su dirección pública (HUCHA_PUBLIC_URL=https://hucha.ejemplo.org),
    manda esa: detrás de un proxy o un túnel el nombre que llega puede no ser el de fuera."""
    public = os.environ.get("HUCHA_PUBLIC_URL", "").strip().rstrip("/")
    if PUBLIC_RE.match(public):
        return public + CALLBACK_PATH
    scheme = "https" if auth.is_https(request) else "http"
    host = (request.headers.get("x-forwarded-host") or request.headers.get("host") or "").split(",")[0].strip()
    if not HOST_RE.match(host):
        host = "localhost"
    return f"{scheme}://{host}{CALLBACK_PATH}"


def redirect_url(request: Request) -> str:
    """La que se usa de verdad: la escrita a mano en Ajustes si la hay; si no, la derivada."""
    override = repo.get_setting("eb_redirect_url", "").strip()
    return override if REDIRECT_RE.match(override) else derived_redirect_url(request)


def _psu_headers(request: Request, conn: dict | None) -> dict[str, str] | None:
    """Cabeceras Psu-* para una consulta con el dueño delante: TODAS las que el banco exige
    (más IP y navegador) o ninguna. None = no se manda ninguna."""
    try:
        required = [str(h) for h in json.loads((conn or {}).get("psu_headers") or "[]")]
    except ValueError:
        required = []
    ip = auth.client_ip(request)        # detrás de un proxy de confianza, la del navegador y no la del proxy
    available = {
        "psu-ip-address": ip,
        "psu-user-agent": request.headers.get("user-agent", ""),
        "psu-accept": request.headers.get("accept", ""),
        "psu-accept-charset": "utf-8",
        "psu-accept-encoding": request.headers.get("accept-encoding", ""),
        "psu-accept-language": request.headers.get("accept-language", ""),
        "psu-referer": "",
        "psu-geo-location": "",
    }
    out: dict[str, str] = {}
    for name in ["Psu-Ip-Address", "Psu-User-Agent", *required]:
        value = available.get(name.strip().lower(), "")
        if not value:
            if name in required:
                return None           # falta una obligatoria: mejor ninguna que una parte
            continue
        out["-".join(p.capitalize() for p in name.strip().split("-"))] = value
    return out or None


def _banks() -> list[dict]:
    conns = bank_sync.connections()
    out = []
    for key in bank_sync.BANKS:
        view = bank_sync.status_view(key, conns.get(key))
        view["accounts"] = bank_sync.bank_accounts(key) if view["connected"] else []
        out.append(view)
    return out


def _page(request: Request, check: dict | None = None, error: str = "", app_id_value: str | None = None,
          redirect_value: str | None = None, status_code: int = 200):
    override = repo.get_setting("eb_redirect_url", "").strip()
    return render(request, "banco.html", {
        "app_id": banking.app_id() if app_id_value is None else app_id_value,
        "app_id_saved": banking.valid_app_id(banking.app_id()),
        "has_key": banking.has_key(), "configured": banking.configured(),
        "derived_url": derived_redirect_url(request), "redirect_url": redirect_url(request),
        "override": override if redirect_value is None else redirect_value,
        "override_saved": bool(override),
        "banks": _banks(), "demo": repo.has_demo(), "check": check, "error": error,
        "offline": banking.offline(), "reviews": bank_sync.pending_reviews(),
    }, status_code=status_code)


# ───────────────────────── preparación ─────────────────────────

@router.get("/banco")
def banco(request: Request):
    return _page(request)


@router.post("/banco/credenciales")
async def credenciales(request: Request):
    form = await request.form(max_files=2, max_fields=20)
    app_id = str(form.get("app_id") or "").strip()
    upload = form.get("pem")
    data = b""
    if isinstance(upload, UploadFile):
        data = await upload.read(banking.PEM_MAX_BYTES + 1)
        await upload.close()
    elif isinstance(upload, str):
        data = upload.encode("utf-8", "ignore")
    current = banking.app_id()
    if app_id and not banking.valid_app_id(app_id):
        return _page(request, error="El identificador de la aplicación es un código como "
                     "1a2b3c4d-0000-1111-2222-333344445555. Cópialo entero del panel de Enable Banking.",
                     app_id_value=app_id, status_code=422)
    if not app_id and not banking.valid_app_id(current):
        return _page(request, error="Pon el identificador de la aplicación.", app_id_value=app_id, status_code=422)
    if len(data) > banking.PEM_MAX_BYTES:
        return _page(request, error="Ese fichero es demasiado grande para ser la clave (la de Enable Banking ocupa unos 2 kB).",
                     app_id_value=app_id or current, status_code=422)
    if not data and not banking.has_key():
        return _page(request, error="Falta el fichero de la clave (.pem) que descargaste al crear la aplicación.",
                     app_id_value=app_id or current, status_code=422)
    if data:
        try:
            banking.save_pem(data)
        except ValueError as exc:
            return _page(request, error=str(exc), app_id_value=app_id or current, status_code=422)
        except OSError:
            return _page(request, error="No se ha podido guardar el fichero de la clave en este ordenador.",
                         app_id_value=app_id or current, status_code=422)
    changed_id = bool(app_id) and app_id.lower() != current.lower()
    if changed_id:
        repo.set_setting("eb_app_id", app_id.lower())
    if not data and not changed_id:
        return redirect_ok("/banco", "Sin cambios")
    return redirect_ok("/banco", "Datos de Enable Banking guardados. Pulsa Comprobar.")


@router.post("/banco/clave/quitar")
def clave_quitar():
    if not banking.remove_pem():
        return redirect_ok("/banco", "No había ninguna clave guardada", "aviso")
    return redirect_ok("/banco", "Clave borrada de este ordenador")


@router.post("/banco/redirect")
def redirect_guardar(request: Request, url: str = Form("")):
    url = url.strip()
    if not url:
        repo.set_setting("eb_redirect_url", "")
        return redirect_ok("/banco", "Se usará la dirección que calcula Hucha")
    if not REDIRECT_RE.match(url):
        return _page(request, error="La dirección de vuelta tiene que empezar por http:// o https:// y no llevar "
                     "espacios, «?» ni «#».", redirect_value=url[:400], status_code=422)
    repo.set_setting("eb_redirect_url", url)
    return redirect_ok("/banco", "Dirección de vuelta guardada")


@router.post("/banco/comprobar")
def comprobar(request: Request):
    if not banking.configured():
        return _page(request, error="Antes de comprobar, guarda el identificador y el fichero de la clave.",
                     status_code=422)
    try:
        data = banking.get_application()
    except BankError as exc:
        return _page(request, check={"ok": False, "error": exc.message})
    urls = [str(u)[:300] for u in data.get("redirect_urls") or [] if isinstance(u, str)][:20]
    mine = redirect_url(request)
    return _page(request, check={
        "ok": True, "name": str(data.get("name") or "")[:120],
        "environment": str(data.get("environment") or "")[:40],
        "active": data.get("active") if isinstance(data.get("active"), bool) else None,
        "redirect_urls": urls, "mine": mine, "registered": mine in urls,
        "countries": [str(c)[:2] for c in data.get("countries") or [] if isinstance(c, str)][:60],
    })


# ───────────────────────── elegir banco y pedir permiso ─────────────────────────

def _pick(account_key: str, banks: list[dict]) -> str:
    """Nombre del banco preseleccionado (el que coincide con bourso… / revolut), '' si ninguno."""
    hits = [b["name"] for b in banks if any(w in db.norm_text(b["name"]) for w in BUSCA[account_key])]
    return min(hits, key=len) if hits else ""


def _conectar_page(request: Request, key: str, pais: str, error: str = "", chosen: str = "",
                   status_code: int = 200):
    pais = pais if pais in PAIS_CODES else "FR"
    ctx = {"key": key, "bank": bank_sync.status_view(key), "pais": pais, "paises": PAISES,
           "demo": repo.has_demo(), "configured": banking.configured(), "error": error,
           "aspsps": [], "selected": "", "redirect_url": redirect_url(request), "list_error": ""}
    if ctx["configured"] and not ctx["demo"]:
        try:
            banks = banking.get_aspsps(pais)
        except BankError as exc:
            ctx["list_error"] = exc.message
        else:
            ctx["aspsps"] = sorted(
                ({"name": str(b["name"])[:120], "beta": bool(b.get("beta")), "search": db.norm_text(b["name"])}
                 for b in banks), key=lambda b: b["search"])
            names = {b["name"] for b in ctx["aspsps"]}
            ctx["selected"] = chosen if chosen in names else _pick(key, ctx["aspsps"])
    return render(request, "banco_conectar.html", ctx, status_code=status_code)


@router.get("/banco/conectar/{key}")
def conectar(request: Request, key: BankKey, pais: str = "FR"):
    return _conectar_page(request, key, pais.strip().upper())


@router.post("/banco/conectar/{key}")
def conectar_ir(request: Request, key: BankKey, aspsp: str = Form(""), pais: str = Form("FR")):
    pais = pais.strip().upper()
    aspsp = aspsp.strip()
    if repo.has_demo() or not banking.configured():
        return _conectar_page(request, key, pais, status_code=422)
    if pais not in PAIS_CODES:
        return _conectar_page(request, key, "FR", "Elige un país de la lista.", status_code=422)
    if not aspsp:
        return _conectar_page(request, key, pais, "Elige tu banco en la lista.", status_code=422)
    try:
        banks = banking.get_aspsps(pais)
    except BankError as exc:
        return _conectar_page(request, key, pais, exc.message, aspsp, status_code=422)
    entry = next((b for b in banks if str(b.get("name")) == aspsp), None)
    if entry is None:
        return _conectar_page(request, key, pais, "Ese banco no está en la lista de Enable Banking para ese país.",
                              status_code=422)
    back = redirect_url(request)
    state = bank_sync.new_state(key, aspsp, pais, back)
    try:
        data = banking.start_auth(aspsp, pais, state, back,
                                  banking.consent_valid_until(entry.get("maximum_consent_validity"), bank_sync._now()))
    except BankError as exc:
        bank_sync.discard_state(state)
        return _conectar_page(request, key, pais, exc.message, aspsp, status_code=422)
    bank_sync.set_state_authorization(state, str(data.get("authorization_id") or ""))
    # Navegación normal del navegador hacia el banco (start_auth garantiza que es https).
    return RedirectResponse(str(data["url"]), status_code=303)


# ───────────────────────── vuelta del banco ─────────────────────────

ERRORES_BANCO = {
    "access_denied": "Has cancelado el permiso en el banco, o el banco lo ha rechazado. No se ha conectado nada.",
}


def _callback_page(request: Request, message: str = "", tone: str = "error", status_code: int = 200):
    return render(request, "banco_callback.html", {
        "message": message, "tone": tone, "redirect_url": redirect_url(request), "demo": repo.has_demo(),
    }, status_code=status_code)


def _required_headers(name: str, country: str) -> list[str] | None:
    """Cabeceras Psu-* que exige ese banco, de la lista (en memoria casi siempre). None si no se sabe."""
    try:
        for bank in banking.get_aspsps(country):
            if str(bank.get("name")) == name:
                headers = bank.get("required_psu_headers")
                return [str(h) for h in headers if isinstance(h, str)] if isinstance(headers, list) else []
    except BankError:
        pass
    return None


def _finish(request: Request, code: str, state: str, error: str, description: str, bad_status: int):
    """Termina una autorización: valida el `state`, cambia el código por la sesión y guarda la conexión."""
    code, state, error = code.strip(), state.strip(), error.strip()
    if error:
        # El detalle que viene en la dirección solo se enseña si esta vuelta salió de verdad de
        # esta Hucha (su `state` existe): si no, cualquiera podría poner su propio texto en una
        # pantalla de Hucha con un simple enlace.
        known = bool(state) and bank_sync.consume_state(state)[0] is not None
        text = ERRORES_BANCO.get(error.lower())
        if not text:
            detail = " ".join(description.split())[:200] if known else ""
            text = "El banco no ha dado el permiso" + (f": «{detail}»." if detail else ".") + " No se ha conectado nada."
        return _callback_page(request, text, status_code=bad_status)
    if not code or not state or len(code) > 4000:
        return _callback_page(request, "A esa dirección le falta el código o la referencia que pone el banco al volver. "
                              "Empieza la conexión otra vez desde Hucha.", status_code=bad_status)
    if repo.has_demo():
        return _callback_page(request, "Hay datos de ejemplo cargados y no se puede conectar un banco encima. "
                              "Bórralos y vuelve a empezar la conexión.", status_code=bad_status)
    row, why = bank_sync.consume_state(state)
    if row is None:
        text = ("Han pasado más de 30 minutos desde que saliste hacia el banco. Empieza la conexión otra vez."
                if why == "caducado" else
                "Esta vuelta del banco no vale: no salió de esta Hucha o ya se había usado. No se ha guardado nada. "
                "Empieza la conexión otra vez.")
        return _callback_page(request, text, status_code=bad_status)
    try:
        session = banking.create_session(code)
    except BankError as exc:
        return _callback_page(request, exc.message + " No se ha guardado nada.", status_code=bad_status)
    key = row["account_key"]
    try:
        count = bank_sync.store_session(key, row["aspsp_name"], row["aspsp_country"], session,
                                        _required_headers(row["aspsp_name"], row["aspsp_country"]))
    except ValueError:
        return _callback_page(request, "Enable Banking ha contestado sin los datos del permiso. No se ha guardado nada.",
                              status_code=bad_status)
    name = bank_sync.BANK_NAMES[key]
    if count == 0:
        return redirect_ok(f"/banco/cuentas/{key}", f"{name} ha dado el permiso, pero no ha devuelto ninguna cuenta", "aviso")
    return redirect_ok(f"/banco/cuentas/{key}", f"Permiso de {name} concedido")


@router.get("/banco/callback")
def callback(request: Request, code: str = "", state: str = "", error: str = "", error_description: str = ""):
    if not (code or state or error):
        return _callback_page(request, tone="neutral")
    return _finish(request, code, state, error, error_description, 400)


@router.post("/banco/callback")
def callback_pegado(request: Request, address: str = Form("")):
    address = address.strip()
    if not address or len(address) > 6000:
        return _callback_page(request, "Pega la dirección completa que quedó en el navegador al volver del banco.",
                              status_code=422)
    try:
        parts = urlsplit(address)
        query = parse_qs(parts.query, keep_blank_values=True)
        if not query and parts.fragment:
            query = parse_qs(parts.fragment, keep_blank_values=True)
    except ValueError:
        query = {}

    def one(name: str) -> str:
        return (query.get(name) or [""])[0]

    if not (one("code") or one("error")):
        return _callback_page(request, "Esa dirección no lleva el código del banco. Tiene que ser la dirección entera, "
                              "con lo que va detrás del signo «?».", status_code=422)
    return _finish(request, one("code"), one("state"), one("error"), one("error_description"), 422)


# ───────────────────────── qué cuenta es cuál ─────────────────────────

def _cuentas_page(request: Request, key: str, values: dict | None = None, error: str = "", status_code: int = 200):
    accounts = bank_sync.bank_accounts(key)
    suggested = bank_sync.suggest_mapping(key, accounts)
    for acc in accounts:
        acc["tipo"] = TIPOS.get(acc["cash_account_type"], "Tipo sin indicar")
        acc["value"] = (values or {}).get(acc["id"], suggested.get(acc["id"])) or ""
        acc["usable"] = bank_sync.euro_account(acc["currency"])
    options = [("", "No usar")] + [(k, bank_sync.ACCOUNT_NAMES[k]) for k in bank_sync.GROUPS[key]]
    offered = {acc["value"] for acc in accounts} | {
        bank_sync.named_target(f"{a['name']} {a['product']}", False) for a in accounts}
    savings_seen = any(a["cash_account_type"] == "SVGS" for a in accounts) or bool(offered & {"lep", "livret_a"})
    return render(request, "banco_cuentas.html", {
        "key": key, "bank": bank_sync.status_view(key), "accounts": accounts, "options": options, "error": error,
        "savings_missing": key == "boursobank" and bool(accounts) and not savings_seen,
        "missing": [bank_sync.ACCOUNT_NAMES[k] for k in ("lep", "livret_a") if k not in offered]
                   if key == "boursobank" else [],
    }, status_code=status_code)


@router.get("/banco/cuentas/{key}")
def cuentas(request: Request, key: BankKey):
    if not bank_sync.status_view(key)["connected"]:
        return redirect_ok("/banco", f"{bank_sync.BANK_NAMES[key]} todavía no está conectado", "aviso")
    return _cuentas_page(request, key)


@router.post("/banco/cuentas/{key}")
async def cuentas_guardar(request: Request, key: BankKey):
    form = await request.form(max_files=1, max_fields=200)

    def work():
        conn = bank_sync.connection(key)
        if conn is None or not conn.get("session_id"):
            return redirect_ok("/banco", f"{bank_sync.BANK_NAMES[key]} todavía no está conectado", "aviso")
        mapping, values = {}, {}
        for acc in bank_sync.bank_accounts(key):
            value = str(form.get(f"cuenta_{acc['id']}") or "").strip()
            values[acc["id"]] = value
            mapping[acc["id"]] = value or None
        try:
            used = bank_sync.save_mapping(key, mapping)
        except ValueError as exc:
            return _cuentas_page(request, key, values, str(exc), status_code=422)
        if not used:
            return redirect_ok("/banco", "No se usa ninguna cuenta de ese banco: todo sigue a mano", "aviso")
        report = bank_sync.sync(key, first=True, psu_headers=_psu_headers(request, conn))
        return _informe_redirect(key, report)

    return await run_in_threadpool(work)


def _informe_redirect(key: str, report: dict):
    if report["ok"]:
        nuevos = report["new"]
        text = "Sincronizado: sin movimientos nuevos" if not nuevos else (
            "Sincronizado: 1 movimiento nuevo" if nuevos == 1 else f"Sincronizado: {nuevos} movimientos nuevos")
        return redirect_ok(f"/banco/informe/{key}", text)
    return redirect_ok(f"/banco/informe/{key}", "No se ha podido sincronizar", "error")


@router.post("/banco/sincronizar/{key}")
def sincronizar(request: Request, key: BankKey, todo: str = Form("")):
    conn = bank_sync.connection(key)
    if conn is None or not conn.get("session_id"):
        return redirect_ok("/banco", f"{bank_sync.BANK_NAMES[key]} no está conectado", "aviso")
    # todo=1: pide otra vez los dos años de historial (lo ya importado no se duplica). Sirve
    # cuando una descarga anterior se quedó a medias.
    report = bank_sync.sync(key, psu_headers=_psu_headers(request, conn), full=todo.strip() == "1")
    return _informe_redirect(key, report)


def _n(n: int, one: str, many: str) -> str:
    return f"{n} {one if n == 1 else many}"


def _skipped_lines(report: dict) -> list[str]:
    """Lo que el banco dio y Hucha no importó, motivo a motivo y en cristiano. Los informes
    antiguos solo guardaban dos cifras juntas: para esos se dice lo que se sabe."""
    detail = report.get("skipped") if isinstance(report.get("skipped"), dict) else None
    out = []
    if detail is None:
        if report.get("skipped_currency"):
            out.append(_n(report["skipped_currency"], "movimiento en otra moneda", "movimientos en otra moneda")
                       + ", sin importe en euros.")
        if report.get("skipped_other"):
            out.append(_n(report["skipped_other"], "movimiento que el banco daba", "movimientos que el banco daba")
                       + " como cancelado, rechazado, programado, retenido, o sin fecha o importe legibles."
                       " Esta importación es anterior a que Hucha apuntara el motivo de cada uno:"
                       " en la próxima sincronización completa saldrá el desglose.")
        return out
    get = lambda k: int(detail.get(k) or 0)
    if get("rechazado"):
        out.append(_n(get("rechazado"), "pago cancelado o rechazado", "pagos cancelados o rechazados")
                   + ": no se llegó a cobrar, así que no es un movimiento.")
    if get("programado"):
        out.append(_n(get("programado"), "pago programado o retenido", "pagos programados o retenidos")
                   + ": entrará solo cuando el banco lo asiente.")
    if get("cero"):
        out.append(_n(get("cero"), "apunte de 0,00 €", "apuntes de 0,00 €")
                   + ": comprobaciones de tarjeta que no mueven dinero.")
    if get("moneda"):
        out.append(_n(get("moneda"), "movimiento en otra moneda", "movimientos en otra moneda")
                   + ", sin importe en euros: Hucha solo lleva euros.")
    if get("estado"):
        names = ", ".join(sorted(str(k) for k in (report.get("skipped_statuses") or {}))[:6])
        out.append(_n(get("estado"), "movimiento con un estado", "movimientos con un estado")
                   + " que Hucha no conoce" + (f" ({names})" if names else "") + ": no se puede saber si es dinero movido de verdad.")
    if get("invalido"):
        out.append(_n(get("invalido"), "apunte ilegible", "apuntes ilegibles")
                   + ": sin fecha, sin importe o sin saber si entra o sale.")
    return out


@router.get("/banco/informe/{key}")
def informe(request: Request, key: BankKey):
    report = bank_sync.last_report(key)
    if report is None:
        return redirect_ok("/banco", "Todavía no hay ninguna sincronización de ese banco", "aviso")
    return render(request, "banco_informe.html", {
        "key": key, "bank": bank_sync.status_view(key), "report": report,
        "when": bank_sync.parse_dt(report.get("when")), "names": bank_sync.ACCOUNT_NAMES,
        "skipped": _skipped_lines(report), "reclass": bank_sync.last_reclass(),
        "fechas": bank_sync.dates_state(key),
    })


@router.post("/banco/revisar/{tx_id}")
def revisar(tx_id: Annotated[int, Path(ge=1, le=2**63 - 1)], decision: str = Form("")):
    """Traspaso del mismo día en que se puso un saldo a mano: el dueño dice si ese saldo ya lo incluía."""
    if decision not in ("sumar", "incluido"):
        return redirect_ok("/banco", "Elige una de las dos opciones", "aviso")
    if not bank_sync.resolve_review(tx_id, apply=decision == "sumar"):
        return redirect_ok("/banco", "Ese traspaso ya estaba revisado", "aviso")
    return redirect_ok("/banco", "Saldo actualizado" if decision == "sumar" else "Hecho: el saldo se queda como estaba")


@router.post("/banco/desconectar/{key}")
def desconectar(key: BankKey):
    name = bank_sync.BANK_NAMES[key]
    existed, remote = bank_sync.disconnect(key)
    if not existed:
        return redirect_ok("/banco", f"{name} no estaba conectado", "aviso")
    if remote:
        return redirect_ok("/banco", f"{name} desconectado. Sus movimientos se quedan y vuelve a llevarse a mano.")
    return redirect_ok("/banco", f"{name} se ha desconectado en Hucha, pero no se ha podido avisar a Enable Banking: "
                       "el permiso seguirá vivo hasta su fecha. Puedes retirarlo desde tu banco.", "aviso")
