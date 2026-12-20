"""Sincronizar todo desde Inicio (tirar hacia abajo, o el botón «Actualizar»).

  POST /sincronizar/todo     arranca, en segundo plano, la sincronización de todo lo conectado
  GET  /sincronizar/estado   cómo va, tarjeta a tarjeta (JSON; lo consulta la pantalla de Inicio)

Reglas:
  * Una sola tanda a la vez (`_guard` + `_run`). Dentro de la tanda las fuentes van una detrás
    de otra, en el orden de las tarjetas de Inicio (Revolut, Swile, Boursobank).
  * Entre tanda y tanda pasa un mínimo (ajuste `sincronizar_intervalo_s`, 120 segundos): antes
    de eso se contesta «Actualizado hace un momento» y no se llama a nadie.
  * Con HUCHA_OFFLINE se dice y no se llama a nadie.
  * Bancos: es la misma entrada que «Sincronizar ahora» (`bank_sync.sync`) y con el dueño
    delante: las cabeceras Psu-* salen de ESTA petición (`banco._psu_headers`), así la consulta
    no gasta las pocas desatendidas que el banco deja al día. Si no se pueden dar todas las
    que el banco exige, la consulta contaría como desatendida: entonces solo se hace si ya
    tocaba (6 horas, como el planificador). Nunca se pide el repaso de todo el historial
    (`redate=False`): esto tiene que ser una consulta corta.
  * No se insiste donde hay que mirar algo: una conexión caducada o en «error» no se llama
    (se marca en su tarjeta y se manda a Ajustes), y tampoco una a la que el banco o Swile
    pidieron esperar por exceso de consultas.
  * El fallo de una fuente no para a las demás.

El estado vive en memoria (se pierde al reiniciar: da igual, es de una pantalla). Nunca lleva
textos de movimientos, cabeceras ni nada secreto: estado, saldo, cuántos nuevos y un motivo corto.
"""
from __future__ import annotations

import logging
import os
import threading
from datetime import datetime, timedelta, timezone

from fastapi import APIRouter, Request
from fastapi.responses import JSONResponse

from .. import bank_sync, banking, repo, swile, swile_sync
from ..web import fmt, redirect_ok
from .banco import _psu_headers

router = APIRouter()
log = logging.getLogger("hucha.sincronizar")

SOURCES = ("revolut", "swile", "boursobank")     # el orden de las tarjetas de Inicio
INTERVAL_KEY = "sincronizar_intervalo_s"         # mínimo entre tandas, en segundos
INTERVAL_DEFAULT = 120
INTERVAL_MAX = 24 * 3600
LAST_KEY = "sincronizar_ultimo"                  # cuándo acabó la última tanda (ISO, UTC)
MARKS_FOR = timedelta(minutes=30)                # lo que duran en Inicio las marcas de una tanda

TXT_OFFLINE = "Hucha está en modo sin conexión: no se sincroniza nada."
TXT_RECENT = "Actualizado hace un momento"
TXT_NOTHING = "No hay ninguna cuenta conectada. Conéctalas en Ajustes."
TXT_DEMO = "Con datos de ejemplo no hay nada que sincronizar."
TXT_RUNNING = "Ya se está sincronizando"
TXT_STARTED = "Sincronizando tus cuentas. Vuelve a cargar en un momento."

R_EXPIRED_BANK = "El permiso del banco ha caducado. Renuévalo en Ajustes."
R_EXPIRED_SWILE = "La sesión ha caducado. Conéctalo otra vez."
R_ERROR = "La última vez falló. Míralo en Ajustes."
R_WAIT_BANK = "El banco ha pedido esperar. Prueba más tarde."
R_WAIT_SWILE = "Swile ha pedido esperar. Prueba más tarde."
R_SILENT_BANK = "El banco no ha contestado. Prueba más tarde."
R_SILENT_SWILE = "Swile no ha contestado. Prueba más tarde."
R_BUSY = "Ya había otra sincronización en marcha."
R_GENERIC = "No se ha podido actualizar. Míralo en Ajustes."
R_INTERNAL = "Hucha ha tenido un fallo. No se ha guardado nada a medias."

_guard = threading.Lock()
_run: dict | None = None          # la tanda en marcha o la última
_seq = 0
_thread: threading.Thread | None = None


def _now() -> datetime:
    return datetime.now(timezone.utc)


def offline() -> bool:
    return bool(os.environ.get("HUCHA_OFFLINE"))


def interval_seconds() -> int:
    """Mínimo entre tandas. Un valor roto o negativo cuenta como el de fábrica; 0 = sin mínimo."""
    value = repo.get_int(INTERVAL_KEY, INTERVAL_DEFAULT)
    return value if 0 <= value <= INTERVAL_MAX else INTERVAL_DEFAULT


def reset() -> None:
    """Olvida la tanda guardada en memoria (tests)."""
    global _run, _thread, _seq
    wait()
    with _guard:
        _run, _thread, _seq = None, None, 0


def wait(timeout: float = 30) -> bool:
    """Espera a que termine la tanda en marcha. True si no queda ninguna."""
    thread = _thread
    if thread is not None and thread.is_alive():
        thread.join(timeout)
        return not thread.is_alive()
    return True


# ───────────────────────── qué se va a sincronizar ─────────────────────────

def _item(state: str, connected: bool, reason: str = "", **extra) -> dict:
    return {"state": state, "connected": connected, "reason": reason, "new": 0, "balance_cents": None, **extra}


def _plan_bank(key: str, request: Request | None) -> dict:
    conn = bank_sync.connection(key)
    if conn is None or not conn.get("session_id"):
        return _item("skipped", False)
    view = bank_sync.status_view(key, conn)
    if not view["fed"]:                                   # conectado pero sin ninguna cuenta elegida
        return _item("skipped", False)
    if view["state"] == "caducada":
        return _item("failed", True, R_EXPIRED_BANK)
    if conn["status"] != "conectada":
        return _item("failed", True, R_ERROR)
    now = _now()
    after = bank_sync.parse_dt(conn.get("next_sync_after"))
    if after is not None and after > now and _bank_rate_limited((bank_sync.last_report(key) or {}).get("error_code")):
        return _item("failed", True, R_WAIT_BANK)
    psu = _psu_headers(request, conn) if request is not None else None
    if psu is None:
        # Sin las cabeceras del dueño la consulta cuenta como desatendida: solo si ya tocaba, con
        # la misma regla que el planificador (bank_sync.due). Tras un fallo el banco queda en
        # espera (`next_sync_after`) sea cual sea el motivo: no se gasta otra consulta desatendida
        # en cada gesto mientras dure.
        if after is not None and after > now:
            return _item("skipped", True, "Consultado hace poco.")
        last = bank_sync.parse_dt(conn.get("last_sync"))
        if last is not None and now - last < bank_sync.SYNC_EVERY:
            return _item("skipped", True, "Consultado hace poco.")
    return _item("waiting", True, psu=psu)


def _plan_swile() -> dict:
    view = swile_sync.status_view()
    if view["state"] == "sin_conectar":
        return _item("skipped", False)
    if view["state"] == "caducada":
        return _item("failed", True, R_EXPIRED_SWILE)
    if view["state"] == "error":
        return _item("failed", True, R_ERROR)
    after = bank_sync.parse_dt(swile_sync.state().get("next_sync_after"))
    if after is not None and after > _now() and (swile_sync.last_report() or {}).get("error_code") == "RATE_LIMIT":
        return _item("failed", True, R_WAIT_SWILE)
    return _item("waiting", True)


def _plan(request: Request | None) -> dict[str, dict]:
    plan = {}
    for key in SOURCES:
        try:
            plan[key] = _plan_swile() if key == "swile" else _plan_bank(key, request)
        except Exception:
            log.exception("no se ha podido mirar el estado de %s", key)
            plan[key] = _item("skipped", False)
    return plan


def _bank_rate_limited(code) -> bool:
    code = str(code or "")
    return code in banking.RATE_LIMITED or code == "HTTP_429"


# ───────────────────────── la tanda ─────────────────────────

def _set(run: dict, key: str, **changes) -> None:
    with _guard:
        run["accounts"][key].update(changes)


def _balance(key: str) -> int:
    return int((repo.account(key) or {}).get("balance_cents") or 0)


def _sync_bank(key: str, psu: dict | None) -> dict:
    report = bank_sync.sync(key, psu_headers=psu, redate=False)
    if report.get("ok"):
        return {"state": "done", "new": int(report.get("new") or 0), "balance_cents": _balance(key)}
    code = str(report.get("error_code") or "")
    if code == "OCUPADO":
        reason = R_BUSY
    elif code in banking.SESSION_GONE or bank_sync.status_view(key)["state"] == "caducada":
        reason = R_EXPIRED_BANK
    elif _bank_rate_limited(code):
        reason = R_WAIT_BANK
    elif code in banking.TRANSIENT:
        reason = R_SILENT_BANK
    elif code == "INTERNO":
        reason = R_INTERNAL
    else:
        reason = R_GENERIC
    return {"state": "failed", "reason": reason}


def _sync_swile() -> dict:
    report = swile_sync.sync()
    if report.get("ok"):
        return {"state": "done", "new": int(report.get("new") or 0), "balance_cents": _balance("swile")}
    code = str(report.get("error_code") or "")
    if code == "OCUPADO":
        reason = R_BUSY
    elif swile_sync.status_view()["state"] == "caducada":
        reason = R_EXPIRED_SWILE
    elif code == "RATE_LIMIT":
        reason = R_WAIT_SWILE
    elif code in swile.TRANSIENT:
        reason = R_SILENT_SWILE
    elif code == "INTERNO":
        reason = R_INTERNAL
    else:
        reason = R_GENERIC
    return {"state": "failed", "reason": reason}


def _work(run: dict) -> None:
    try:
        for key in SOURCES:
            item = run["accounts"][key]
            if item["state"] != "waiting":
                continue
            _set(run, key, state="syncing")
            try:
                result = _sync_swile() if key == "swile" else _sync_bank(key, item.get("psu"))
            except Exception:                      # una fuente rota no para a las demás
                log.exception("fallo inesperado al sincronizar %s desde Inicio", key)
                result = {"state": "failed", "reason": R_INTERNAL}
            _set(run, key, **result)
    finally:
        with _guard:
            for item in run["accounts"].values():  # nada se queda «esperando» para siempre
                if item["state"] in ("waiting", "syncing"):
                    item.update(state="failed", reason=R_INTERNAL)
                item.pop("psu", None)
            run["finished"] = _now()
        # La hora se apunta ANTES de dar la tanda por terminada: mientras se escribe (la base de
        # datos puede estar ocupada con el categorizador o una copia) nadie puede arrancar otra.
        # Y si no se puede escribir, el mínimo se sigue midiendo con `run["finished"]` (_too_soon).
        try:
            repo.set_setting(LAST_KEY, run["finished"].isoformat(timespec="seconds"))
        except Exception:
            log.exception("no se ha podido apuntar la hora de la última sincronización")
        finally:
            with _guard:
                run["running"] = False


def _spawn(run: dict) -> None:
    global _thread
    _thread = threading.Thread(target=_work, args=(run,), name="hucha-sincronizar", daemon=True)
    _thread.start()


def _too_soon() -> bool:
    seconds = interval_seconds()
    if seconds <= 0:
        return False
    # La última tanda: la apuntada en los ajustes (sobrevive a un reinicio) o la que hay en
    # memoria, la más reciente de las dos (el ajuste puede no haberse podido escribir).
    moments = [bank_sync.parse_dt(repo.get_setting(LAST_KEY, ""))]
    with _guard:
        moments.append(_run["finished"] if _run is not None else None)
    now = _now()
    return any(m is not None and timedelta(0) <= now - m < timedelta(seconds=seconds) for m in moments)


def start(request: Request | None = None) -> dict:
    """Arranca una tanda si procede. Devuelve {'started', 'reason', 'message', 'kind', …estado}.
    `reason`: '' (arrancada) | 'offline' | 'en_marcha' | 'reciente' | 'demo' | 'nada'."""
    global _run, _seq

    def answer(reason: str, message: str, kind: str = "aviso") -> dict:
        return {**status(), "started": False, "reason": reason, "message": message, "kind": kind}

    if offline():
        return answer("offline", TXT_OFFLINE)
    with _guard:
        running = _run is not None and _run["running"]
    if running:
        return answer("en_marcha", TXT_RUNNING, "ok")
    if _too_soon():
        return answer("reciente", TXT_RECENT, "ok")
    if repo.has_demo():
        return answer("demo", TXT_DEMO)
    plan = _plan(request)
    if not any(item["connected"] for item in plan.values()):
        return answer("nada", TXT_NOTHING)
    with _guard:
        if _run is not None and _run["running"]:          # otra petición llegó a la vez
            run = None
        else:
            _seq += 1
            run = _run = {"id": _seq, "running": True, "started": _now(), "finished": None, "accounts": plan}
    if run is None:
        return answer("en_marcha", TXT_RUNNING, "ok")
    _spawn(run)
    return {**status(), "started": True, "reason": "", "message": TXT_STARTED, "kind": "ok"}


# ───────────────────────── lo que ve la pantalla ─────────────────────────

def _public(key: str, item: dict) -> dict:
    out = {"state": item["state"], "connected": bool(item["connected"]), "reason": item["reason"],
           "new": int(item["new"] or 0), "name": bank_sync.ACCOUNT_NAMES.get(key, key)}
    if item["state"] == "done" and item["balance_cents"] is not None:
        whole, dec = fmt(item["balance_cents"]).rsplit(",", 1)
        out.update(balance_cents=item["balance_cents"], whole=whole, dec=f",{dec} €")
    return out


def _n(n: int) -> str:
    return "1 movimiento nuevo" if n == 1 else f"{n} movimientos nuevos"


def _summary(accounts: dict[str, dict]) -> tuple[str, str]:
    """La frase final de la tanda y su tono ('ok' | 'aviso')."""
    done = [a for a in accounts.values() if a["state"] == "done"]
    failed = [a["name"] for a in accounts.values() if a["state"] == "failed"]
    new = sum(a["new"] for a in done)
    if failed:
        names = failed[0] if len(failed) == 1 else ", ".join(failed[:-1]) + " ni " + failed[-1]
        text = f"No se ha podido actualizar {names}."
        return (f"{_n(new).capitalize()}. {text}" if new else text), "aviso"
    if not done:
        return "Ya estaba todo consultado hace poco.", "ok"
    return (f"Sincronizado: {_n(new)}" if new else "Todo al día: sin movimientos nuevos"), "ok"


def status() -> dict:
    """La tanda en marcha o la última, sin nada privado."""
    with _guard:
        run = _run
        if run is None:
            return {"run": 0, "running": False, "accounts": {}, "summary": "", "summary_kind": "ok"}
        accounts = {key: _public(key, dict(item)) for key, item in run["accounts"].items()}
        running, run_id = run["running"], run["id"]
    summary, kind = ("", "ok") if running else _summary(accounts)
    return {"run": run_id, "running": running, "accounts": accounts, "summary": summary, "summary_kind": kind}


def _last_update(sources: list[str]) -> str:
    """Cuándo se actualizó la fuente conectada que lleva más tiempo sin hacerlo ('hoy, 14:30')."""
    seen = []
    for key in sources:
        if key == "swile":
            seen.append(bank_sync.parse_dt(swile_sync.state().get("last_sync")))
        else:
            seen.append(bank_sync.parse_dt((bank_sync.connection(key) or {}).get("last_sync")))
    if not seen or any(s is None for s in seen):
        return ""
    return bank_sync.when_text(min(seen))


def home_view() -> dict:
    """Lo que Inicio necesita para pintar sus tarjetas: {'show' (hay algo conectado: se enseña
    el botón y vale el gesto), 'running', 'run', 'cards' {cuenta: {'state', 'reason'}}, 'last'}.
    Las marcas de una tanda terminada duran `MARKS_FOR`. Nunca lanza."""
    view = {"show": False, "running": False, "run": 0, "cards": {}, "last": ""}
    try:
        if repo.has_demo():
            return view
        connected = [key for key, item in _plan(None).items() if item["connected"]]
        view["show"] = bool(connected)
        view["last"] = _last_update(connected)
        with _guard:
            run = _run
            if run is not None and (run["running"] or _now() - run["finished"] < MARKS_FOR):
                view.update(running=run["running"], run=run["id"])
                view["cards"] = {key: {"state": item["state"], "reason": item["reason"]}
                                 for key, item in run["accounts"].items()
                                 if item["connected"] and item["state"] in ("waiting", "syncing", "failed")}
    except Exception:
        log.exception("no se ha podido preparar el estado de la sincronización para Inicio")
    return view


# ───────────────────────── rutas ─────────────────────────

def _wants_json(request: Request) -> bool:
    return request.headers.get("x-requested-with") == "Hucha"


@router.post("/sincronizar/todo", include_in_schema=False)
def sincronizar_todo(request: Request):
    result = start(request)
    if _wants_json(request):
        return JSONResponse(result)
    return redirect_ok("/", result["message"], result["kind"])      # sin JavaScript


@router.get("/sincronizar/estado", include_in_schema=False)
def sincronizar_estado():
    return JSONResponse(status())
