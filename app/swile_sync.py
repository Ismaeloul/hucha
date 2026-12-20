"""Swile conectado: guardar la sesión, importar saldo y operaciones, y sincronizar sola.

La parte que habla con Swile (direcciones, cabeceras, nombres de campos) está en
app/swile.py; las pantallas, en app/routes/swile.py. No es una conexión oficial: si
Swile cambia su web, esto falla con un error claro y Swile vuelve a llevarse a mano.

Dónde se guarda cada cosa:
  * Los tokens de la sesión (acceso y renovación), y NADA más, en el FICHERO
    `swile-sesion.json` junto a la base de datos (`token_path()`), como la clave del
    banco: nunca en la base de datos, ni en git, ni en una página, ni en un registro.
    La contraseña de Swile no se guarda en ningún sitio.
  * El estado de la conexión (sin secretos) en el ajuste `swile_estado` (JSON) y el
    último informe en `swile_informe` (JSON).

Reglas de la importación (ver `sync`):
  * Solo lectura. Idempotente: cada operación asentada tiene `external_id`
    'sw:<id de la operación>'; lo que ya existe en `transactions` o en `bank_ignored`
    (lo que el dueño borró) se salta entero y nunca se pisa.
  * Solo entra la parte pagada con la cartera de COMIDA. La parte de la tarjeta bancaria
    enlazada llega por la importación del banco; aquí solo se anota en la nota del movimiento.
  * Pagos -> 'gasto' en la categoría comida (category_source 'regla'); la recarga de la
    empresa -> 'ingreso'; lo que devuelve un comercio -> 'reembolso'. Rechazados: fuera.
  * Operaciones aún sin capturar -> `pending = 1` con id 'swp:<id>'; se borran y se
    vuelven a poner en cada sincronización, como los pendientes del banco.
  * Las filas entran SIN tocar saldos (`balance_applied = 0`); al final el saldo de la
    cuenta 'swile' se FIJA con el que dice Swile. Si ese saldo no se puede leer con
    seguridad, no se toca y el dueño lo sigue poniendo a mano.
  * Un movimiento que el dueño ya había apuntado a mano (misma cuenta, mismo importe,
    3 días) se enlaza, no se duplica: lo decide `bank_sync._adopt` (la misma regla del banco).
  * Mientras haya datos de ejemplo no se conecta ni se importa nada.
"""
from __future__ import annotations

import json
import logging
import os
import threading
import time
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from . import bank_sync, db, repo, swile
from .swile import SwileError

log = logging.getLogger("hucha.swile")

ACCOUNT = "swile"
TOKEN_FILE = "swile-sesion.json"
STATE_KEY = "swile_estado"
REPORT_KEY = "swile_informe"
HISTORY_DAYS = 730            # como mucho dos años atrás
OVERLAP_DAYS = 10             # las sincronizaciones siguientes vuelven a mirar los últimos días
MAX_PAGES = 40
PAGE_PAUSE = 1.0              # segundos entre página y página: no más de una consulta por segundo
ACCESS_MARGIN = 120           # el token de acceso se renueva si le quedan menos segundos que esto
SYNC_EVERY = timedelta(hours=6)
RATE_LIMIT_WAIT = timedelta(hours=6)
RETRY_WAIT = timedelta(hours=2)
DEMO_TEXT = "Hay datos de ejemplo cargados: bórralos antes de importar los de Swile."
SKIP_REASONS = ("rechazado", "otra_cartera", "moneda", "estado", "invalido", "cero", "antiguo")

_lock = threading.Lock()          # una sola sincronización a la vez
_token_lock = threading.Lock()    # una sola renovación de tokens a la vez


def _now() -> datetime:
    """Ahora, en UTC. Los tests lo sustituyen."""
    return datetime.now(timezone.utc)


def _today() -> date:
    return _now().astimezone().date()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _local_iso(dt: datetime) -> str:
    return dt.astimezone().replace(tzinfo=None, microsecond=0).isoformat()


def _eur(cents: int) -> str:
    whole = f"{abs(cents) // 100:,}".replace(",", ".")
    return f"{'-' if cents < 0 else ''}{whole},{abs(cents) % 100:02d} €"


# ───────────────────────── fichero de tokens ─────────────────────────

def token_path() -> Path:
    return db.db_path().parent / TOKEN_FILE


def _read_tokens() -> dict | None:
    """Los tokens guardados, o None si no hay fichero o no se entiende."""
    try:
        path = token_path()
        if not path.is_file() or path.stat().st_size > 50_000:
            return None
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict) or not isinstance(data.get("refresh_token"), str) or not data["refresh_token"]:
        return None
    return data


def _write_tokens(tokens: dict) -> None:
    """Escribe el fichero de una vez (temporal + sustitución), con permisos de solo dueño donde
    el sistema lo permite (en Windows manda la carpeta)."""
    path = token_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            json.dump(tokens, fh)
        try:
            os.chmod(tmp, 0o600)
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass


def _delete_tokens() -> bool:
    try:
        token_path().unlink()
        return True
    except FileNotFoundError:
        return False
    except OSError:
        return False


def has_tokens() -> bool:
    return _read_tokens() is not None


def _store(tokens: dict, previous_refresh: str = "") -> dict:
    """Guarda lo que devolvió Swile. Si no trae token de renovación nuevo se conserva el anterior."""
    refresh = tokens.get("refresh_token") or previous_refresh
    if not refresh:
        raise SwileError("NO_TOKENS", 200)
    data = {"access_token": tokens["access_token"], "refresh_token": refresh,
            "expires_at": _iso(_now() + timedelta(seconds=int(tokens.get("expires_in") or swile.DEFAULT_EXPIRES))),
            "saved_at": _iso(_now())}
    _write_tokens(data)
    return data


def _refresh() -> str:
    """Renueva los tokens (uno a la vez) y devuelve el de acceso nuevo. El de renovación nuevo
    queda escrito en el fichero ANTES de usarse nada. SwileError si no se puede."""
    with _token_lock:
        saved = _read_tokens()
        if saved is None:
            raise SwileError("INVALID_GRANT", 0)
        fresh = swile.refresh_grant(saved["refresh_token"])
        return _store(fresh, saved["refresh_token"])["access_token"]


def _access_token() -> str:
    saved = _read_tokens()
    if saved is None:
        raise SwileError("INVALID_GRANT", 0)
    until = bank_sync.parse_dt(saved.get("expires_at"))
    access = saved.get("access_token")
    if isinstance(access, str) and access and until is not None \
            and until - _now() > timedelta(seconds=ACCESS_MARGIN):
        return access
    return _refresh()


def _call(fn, *args):
    """Llama a una lectura de Swile con el token de acceso; si Swile lo rechaza (401), lo
    renueva UNA vez y repite."""
    try:
        return fn(_access_token(), *args)
    except SwileError as exc:
        if exc.code != "UNAUTHORIZED" or exc.status != 401:
            raise
    return fn(_refresh(), *args)


# ───────────────────────── estado ─────────────────────────

def state() -> dict:
    """Estado guardado de la conexión ({} si nunca se conectó). Sin secretos."""
    try:
        data = json.loads(repo.get_setting(STATE_KEY, "") or "{}")
    except ValueError:
        return {}
    return data if isinstance(data, dict) else {}


def _save_state(**changes: Any) -> dict:
    data = state()
    data.update(changes)
    repo.set_setting(STATE_KEY, json.dumps(data, ensure_ascii=False))
    return data


def _set_account(status: str, last_sync: str | None = None) -> None:
    """Deja en `accounts` la verdad de la cuenta swile: 'conectada' | 'caducada' | 'sin_conectar'."""
    with db.connect() as con:
        if last_sync:
            con.execute("UPDATE accounts SET connection = 'swile', connection_status = ?, last_sync = ?"
                        " WHERE key = ?", (status, last_sync, ACCOUNT))
        else:
            con.execute("UPDATE accounts SET connection = 'swile', connection_status = ? WHERE key = ?",
                        (status, ACCOUNT))


def connected() -> bool:
    """¿Hay una sesión de Swile guardada y viva (no caducada)?"""
    return state().get("status") in ("conectada", "error") and has_tokens()


def balance_keys() -> set[str]:
    """{'swile'} si el SALDO de Swile lo fija Swile de verdad: conectada y con un saldo leído
    en la última sincronización. En cualquier otro caso (caducada, con error, sin saldo
    legible) el saldo lo pone el dueño a mano."""
    st = state()
    return {ACCOUNT} if st.get("status") == "conectada" and st.get("balance_ok") and has_tokens() else set()


def status_view() -> dict:
    """Estado REAL de la conexión, listo para pintar.
    `state`: 'sin_conectar' | 'conectada' | 'caducada' | 'error'."""
    st = state()
    status = st.get("status") if st.get("status") in ("conectada", "caducada", "error") else "sin_conectar"
    if status in ("conectada", "error") and not has_tokens():
        status = "caducada"            # alguien borró el fichero: sin tokens no hay conexión
    last = bank_sync.parse_dt(st.get("last_sync"))
    view = {
        "state": status, "connected": status != "sin_conectar",
        "label": {"conectada": "Conectada", "caducada": "Sesión caducada", "error": "Error",
                  "sin_conectar": "Manual"}[status],
        "tone": {"conectada": "mint", "caducada": "warning", "error": "error", "sin_conectar": "neutral"}[status],
        "last_sync": last, "last_sync_text": bank_sync.when_text(last),
        "last_error": st.get("last_error") or None, "last_error_ref": st.get("last_error_ref") or None,
        "history_from": st.get("history_from") or None, "balance_ok": bool(st.get("balance_ok")),
        "via": st.get("via") or "",
    }
    if status == "conectada" and view["last_error"]:
        view["soft_error"] = True      # fallo pasajero: sigue conectada, se reintentará
    return view


def home_warning() -> dict | None:
    """Aviso para Inicio: sesión caducada o última sincronización fallida. None si todo va bien."""
    try:
        view = status_view()
    except Exception:
        return None
    if view["state"] == "caducada":
        return {"href": "/ajustes/conexion/swile", "tone": "warning",
                "text": "La sesión de Swile ha caducado: su saldo y sus movimientos ya no se actualizan solos "
                        "y vuelve a llevarse a mano. Conéctalo otra vez."}
    if view["state"] == "error":
        return {"href": "/ajustes/conexion/swile", "tone": "warning",
                "text": "La última sincronización con Swile ha fallado y vuelve a llevarse a mano. Mira qué ha pasado."}
    return None


# ───────────────────────── conectar y desconectar ─────────────────────────

def connect(tokens: dict, via: str, pasted_refresh: str = "") -> None:
    """Guarda una sesión recién obtenida y marca Swile como conectado. `via`: 'token' | 'clave'.
    ValueError (texto para el dueño) si hay datos de ejemplo; SwileError si faltan los tokens."""
    if repo.has_demo():
        raise ValueError(DEMO_TEXT)
    with _token_lock:
        _store(tokens, pasted_refresh)
    old = state()
    repo.set_setting(STATE_KEY, json.dumps({
        "status": "conectada", "via": via if via in ("token", "clave") else "", "connected_at": _iso(_now()),
        "last_sync": None, "last_error": None, "last_error_ref": None, "next_sync_after": None,
        "history_from": old.get("history_from"), "balance_ok": False}))
    _set_account("conectada")


def connect_with_refresh_token(refresh_token: str) -> None:
    """Conecta con el token de renovación que el dueño copia de su sesión en la web de Swile.
    Hace UNA renovación para comprobar que vale (y Swile devuelve otro, que es el que se guarda)."""
    if repo.has_demo():
        raise ValueError(DEMO_TEXT)
    fresh = swile.refresh_grant(refresh_token)
    connect(fresh, "token", refresh_token)


def disconnect() -> bool:
    """Borra el fichero de tokens y vuelve a dejar Swile a mano. Los movimientos importados se
    quedan (los pendientes, que ya no se renovarían, se quitan). False si no había conexión."""
    existed = bool(state()) or token_path().exists()
    with _lock:
        _delete_tokens()
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            con.execute("DELETE FROM transactions WHERE pending = 1 AND substr(external_id, 1, 4) = 'swp:'")
            con.execute("DELETE FROM settings WHERE key IN (?, ?)", (STATE_KEY, REPORT_KEY))
            con.execute("UPDATE accounts SET connection = 'swile', connection_status = 'sin_conectar' WHERE key = ?",
                        (ACCOUNT,))
    return existed


# ───────────────────────── importación ─────────────────────────

def _empty_report(first: bool) -> dict:
    return {"ok": False, "error": None, "error_code": None, "error_ref": None, "first": first,
            "when": _local_iso(_now()), "new": 0, "pending": 0, "known": 0, "adopted": 0, "split": 0,
            "refund_hints": 0, "skipped": {k: 0 for k in SKIP_REASONS}, "skipped_statuses": [],
            "earliest": None, "history_from": None, "incomplete": False, "pages": 0,
            "balance_cents": None, "balance_problem": ""}


def _latest_imported() -> date | None:
    with db.connect() as con:
        row = con.execute("SELECT MAX(date) FROM transactions WHERE pending = 0"
                          " AND substr(external_id, 1, 3) = 'sw:'").fetchone()
    try:
        return date.fromisoformat(row[0]) if row and row[0] else None
    except ValueError:
        return None


def _fetch(first: bool, today: date, report: dict) -> tuple[dict, list[dict]]:
    """Saldo y operaciones, sin tocar la base de datos. Devuelve (cartera, filas leídas)."""
    wallet = _call(swile.get_wallets)
    floor = swile.history_floor(today, HISTORY_DAYS)
    latest = None if first else _latest_imported()
    stop_at = floor if latest is None else max(floor, min(latest, today) - timedelta(days=OVERLAP_DAYS))
    rows: list[dict] = []
    seen_ids: set[str] = set()
    cursors: set[str] = set()
    before = ""
    complete = False
    for page in range(MAX_PAGES):
        if page:
            time.sleep(PAGE_PAUSE)
        items, cursor, more = _call(swile.get_operations_page, before)
        report["pages"] += 1
        oldest = None
        for item in items:
            row, why = swile.parse_operation(item)
            day = swile.parse_day(item.get("date")) if isinstance(item, dict) else None
            if day is not None and (oldest is None or day < oldest):
                oldest = day
            if row is None:
                report["skipped"][why] += 1
                if why == "estado" and isinstance(item, dict):
                    for part in item.get("transactions") or []:
                        name = swile._upper(part.get("status")) if isinstance(part, dict) else ""
                        if name and name not in swile.BOOKED_STATUSES | swile.DECLINED_STATUSES \
                                | swile.PENDING_STATUSES and name not in report["skipped_statuses"] \
                                and len(report["skipped_statuses"]) < 8:
                            report["skipped_statuses"].append(name)
                continue
            if row["id"] in seen_ids:
                continue
            seen_ids.add(row["id"])
            if date.fromisoformat(row["date"]) < floor:
                report["skipped"]["antiguo"] += 1
                continue
            rows.append(row)
        if not items or not more or (oldest is not None and oldest < stop_at):
            complete = True
            break
        if not cursor or cursor in cursors:
            break                          # sin cursor o repetido: se corta para no dar vueltas
        cursors.add(cursor)
        before = cursor
    report["incomplete"] = not complete
    swile.check_units(rows)
    return wallet, rows


def _known(con, ext: str) -> bool:
    return bool(con.execute(
        "SELECT EXISTS(SELECT 1 FROM transactions WHERE external_id = ?)"
        " OR EXISTS(SELECT 1 FROM bank_ignored WHERE external_id = ?)", (ext, ext)).fetchone()[0])


def _adopt(con, row: dict, acc_id: int, ext: str) -> bool:
    """¿El dueño ya había apuntado esto a mano? Se decide con la MISMA regla que la importación
    del banco, llamando a su función (`bank_sync._adopt`, privada: si cambia de firma o
    desaparece, aquí no se adopta nada y los tests de Swile lo delatan).

    Esa regla enlaza igual lo apuntado con el formulario de Hucha (`external_id`
    'manual:<token>') que lo que no lleva id: aquí no hay ninguna regla propia."""
    helper = getattr(bank_sync, "_adopt", None)
    shaped = {"date": row["date"], "debit": row["debit"], "cents": row["cents"], "ext": ext,
              "raw": row["raw"], "code": row["code"]}
    if callable(helper):
        try:
            if helper(con, shaped, acc_id, ACCOUNT):
                return True
        except (TypeError, KeyError):
            log.warning("bank_sync._adopt ha cambiado: Swile no puede reutilizarla")
    return False


def _split_note(row: dict) -> str | None:
    if not row["card_cents"]:
        return None
    return (f"Pedido de {_eur(row['cents'] + row['card_cents'])}: {_eur(row['cents'])} con Swile y "
            f"{_eur(row['card_cents'])} con tu tarjeta (esa parte llega por el banco).")


def _insert(con, acc_id: int, food_id: int | None, row: dict, ext: str) -> None:
    amount = -row["cents"] if row["kind"] == "gasto" else row["cents"]
    category = food_id if row["food"] else None
    con.execute(
        "INSERT OR IGNORE INTO transactions (account_id, date, description, amount_cents, category_id, kind,"
        " note, external_id, is_demo, category_source, raw_description, pending, balance_applied, bank_code)"
        " VALUES (?,?,?,?,?,?,?,?,0,?,?,?,0,?)",
        (acc_id, row["date"], row["name"] or ("Recarga de Swile" if row["kind"] == "ingreso" else "Swile"),
         amount, category, row["kind"], _split_note(row), ext, "regla" if category else None,
         row["raw"] or None, 1 if row["pending"] else 0, row["code"]))


def _apply(rows: list[dict], wallet: dict, report: dict, now: datetime) -> None:
    """Escribe todo en UNA transacción: o entra entero o no entra nada."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        acc = con.execute("SELECT id FROM accounts WHERE key = ?", (ACCOUNT,)).fetchone()
        if acc is None:
            raise SwileError("SHAPE", 0, "Falta la cuenta Swile en Hucha.")
        food = con.execute("SELECT id FROM categories WHERE key = 'comida'").fetchone()
        food_id = food["id"] if food else None
        con.execute("DELETE FROM transactions WHERE pending = 1 AND substr(external_id, 1, 4) = 'swp:'")
        for row in sorted((r for r in rows if not r["pending"]), key=lambda r: r["date"]):
            ext = f"sw:{row['id']}"
            if report["earliest"] is None or row["date"] < report["earliest"]:
                report["earliest"] = row["date"]
            if _known(con, ext):
                report["known"] += 1
                continue
            if row["refund_hint"]:
                report["refund_hints"] += 1
            if _adopt(con, row, acc["id"], ext):
                report["adopted"] += 1
                continue
            _insert(con, acc["id"], food_id, row, ext)
            report["new"] += 1
            if row["card_cents"]:
                report["split"] += 1
        for row in (r for r in rows if r["pending"]):
            if _known(con, f"swp:{row['id']}") or _known(con, f"sw:{row['id']}"):
                continue
            _insert(con, acc["id"], food_id, row, f"swp:{row['id']}")
            report["pending"] += 1
        # Orden dentro del día: Swile da las operaciones de la más reciente a la más antigua.
        total = len(rows)
        con.executemany("UPDATE transactions SET day_order = ? WHERE external_id IN (?, ?)",
                        [(total - i, f"sw:{r['id']}", f"swp:{r['id']}") for i, r in enumerate(rows)])
        report["balance_cents"], report["balance_problem"] = wallet["cents"], wallet["problem"]
        if wallet["cents"] is not None:
            con.execute("UPDATE accounts SET balance_cents = ? WHERE key = ?", (wallet["cents"], ACCOUNT))
        con.execute("UPDATE accounts SET connection = 'swile', connection_status = 'conectada', last_sync = ?"
                    " WHERE key = ?", (_local_iso(now), ACCOUNT))
        old = state()
        history = min([d for d in (old.get("history_from"), report["earliest"]) if d], default=None)
        report["history_from"] = history
        old.update(status="conectada", last_sync=_iso(now), last_error=None, last_error_ref=None,
                   next_sync_after=None, history_from=history, balance_ok=wallet["cents"] is not None)
        con.execute("INSERT INTO settings (key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                    (STATE_KEY, json.dumps(old, ensure_ascii=False)))


def _fail(report: dict, exc: SwileError) -> dict:
    """Apunta un fallo. Sesión perdida -> 'caducada' (y se borran los tokens, que ya no valen);
    pasajero -> sigue conectada y se reintenta más tarde; cualquier otro -> 'error' (Swile
    vuelve a llevarse a mano hasta que el dueño sincronice con éxito)."""
    report.update(ok=False, error=exc.message, error_code=exc.code, error_ref=exc.ref)
    changes: dict[str, Any] = {"last_error": exc.message[:300], "last_error_ref": exc.ref}
    if exc.session_gone:
        changes.update(status="caducada", balance_ok=False)
        _delete_tokens()
        _save_state(**changes)
        _set_account("caducada")
    elif exc.transient:
        changes["next_sync_after"] = _iso(_now() + (RATE_LIMIT_WAIT if exc.rate_limited else RETRY_WAIT))
        _save_state(**changes)
    else:
        changes.update(status="error", balance_ok=False)
        _save_state(**changes)
    return report


def sync(*, first: bool = False, blocking: bool = True) -> dict:
    """Importa el saldo y las operaciones de Swile y devuelve el informe. Nunca lanza: los fallos
    van en el informe (`ok`, `error`, `error_code`, `error_ref`) y quedan apuntados en el estado.
    `first=True`: recorre todo el historial que dé Swile (hasta dos años)."""
    report = _empty_report(first)
    if not _lock.acquire(blocking=blocking, timeout=240 if blocking else -1):
        report.update(error="Ya hay otra sincronización en marcha. Espera a que termine.", error_code="OCUPADO")
        return report
    try:
        report = _sync_locked(report, first)
    except Exception:                                # nunca se cae la app por una importación
        log.exception("fallo inesperado al sincronizar Swile")
        try:
            report = _fail(report, SwileError("INTERNO", 0, "Hucha ha tenido un fallo al importar Swile. "
                                              "No se ha guardado nada a medias."))
        except Exception:
            report.update(ok=False, error="Hucha ha tenido un fallo al importar Swile.", error_code="INTERNO")
    finally:
        _lock.release()
    try:
        if report["error_code"] not in ("SIN_CONEXION", "OCUPADO"):
            repo.set_setting(REPORT_KEY, json.dumps(report, ensure_ascii=False))
    except Exception:
        log.exception("no se ha podido guardar el informe de Swile")
    return report


def _sync_locked(report: dict, first: bool) -> dict:
    st = state()
    if st.get("status") not in ("conectada", "error") or not has_tokens():
        report.update(error="Swile no está conectado.", error_code="SIN_CONEXION")
        return report
    if repo.has_demo():
        report.update(error=DEMO_TEXT, error_code="DEMO")
        return report
    first = first or not st.get("last_sync")
    report["first"] = first
    try:
        wallet, rows = _fetch(first, _today(), report)
        _apply(rows, wallet, report, _now())
    except SwileError as exc:
        return _fail(report, exc)
    report["ok"] = True
    return report


def last_report() -> dict | None:
    try:
        data = json.loads(repo.get_setting(REPORT_KEY, "") or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ───────────────────────── sincronización automática ─────────────────────────

_stop = threading.Event()
_thread: threading.Thread | None = None
TICK_SECONDS = 15 * 60
FIRST_TICK_SECONDS = 150


def due(now: datetime | None = None) -> bool:
    """¿Toca sincronizar? Solo si está conectada (no caducada ni con error), han pasado 6 horas
    desde la última y no hay una espera pendiente por un fallo."""
    now = now or _now()
    st = state()
    if st.get("status") != "conectada" or not has_tokens():
        return False
    after = bank_sync.parse_dt(st.get("next_sync_after"))
    if after is not None and after > now:
        return False
    last = bank_sync.parse_dt(st.get("last_sync"))
    return last is None or now - last >= SYNC_EVERY


def run_due() -> dict | None:
    """Una pasada del planificador. No lanza."""
    try:
        if repo.has_demo() or not due():
            return None
        return sync(blocking=False)
    except Exception:
        log.exception("fallo en la sincronización automática de Swile")
        return None


def _loop() -> None:
    wait = FIRST_TICK_SECONDS
    while not _stop.wait(wait):
        wait = TICK_SECONDS
        run_due()


def scheduler_allowed() -> bool:
    return not os.environ.get("HUCHA_OFFLINE") and "PYTEST_CURRENT_TEST" not in os.environ


def start_scheduler() -> bool:
    """Arranca el hilo (daemon) de sincronización. False si no debe correr (tests, sin red) o ya corre."""
    global _thread
    if not scheduler_allowed():
        return False
    if _thread is not None and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="hucha-swile", daemon=True)
    _thread.start()
    return True


def stop_scheduler() -> None:
    _stop.set()
