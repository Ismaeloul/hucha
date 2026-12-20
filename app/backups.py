"""Copias de seguridad automáticas de la base de datos.

Una vez al día (al arrancar y luego cada hora se mira si toca: solo cuando la última copia
tiene más de 20 horas) se escribe una copia ENTERA y coherente con la API de copia de SQLite
en la carpeta `copias`, que está junto al fichero de la base de datos (se deduce de
`db.db_path()`, nunca de una ruta fija). Cada copia se llama `hucha-AAAA-MM-DD.db`.

Se conservan las de los últimos 14 días con copia y la primera de cada uno de los últimos
6 meses. Solo se borran ficheros que este módulo ha creado: los que se llaman exactamente
así. Cualquier otra cosa que haya en la carpeta no se toca.

Nunca tumba la app: `run()` no lanza; un fallo se apunta en el registro y se enseña en
Ajustes → Copias de seguridad. No corre en los tests (salvo que el test llame a `make`/`run`).

La copia lleva TODO lo que lleva la base de datos (también la clave de Anthropic si está
guardada): vive en la misma carpeta privada y no debe salir de ella sin cuidado.

No hay botón de restaurar: se hace a mano (docs/GUIA_HUCHA.md, sección «Daily backups»).
"""
from __future__ import annotations

import json
import logging
import os
import re
import sqlite3
import threading
from datetime import date, datetime, timedelta
from pathlib import Path

from . import db

log = logging.getLogger("hucha.copias")

FOLDER = "copias"
PATTERN = re.compile(r"^hucha-(\d{4})-(\d{2})-(\d{2})\.db$")     # lo único que este módulo crea y borra
KEEP_DAILY = 14                    # las últimas N copias diarias
KEEP_MONTHS = 6                    # y la primera de cada uno de los últimos N meses
MIN_AGE = timedelta(hours=20)      # no se hace otra copia automática antes de este tiempo
FIRST_TICK_SECONDS = 20            # la primera mirada, poco después de arrancar (no dentro del arranque)
TICK_SECONDS = 3600
ERROR_KEY = "copias_error"         # ajuste interno: {"when": iso, "text": motivo} del último fallo

_lock = threading.Lock()           # una copia a la vez (el temporizador y el botón)
_stop = threading.Event()
_thread: threading.Thread | None = None
_last_error: dict | None = None    # también en memoria: si la base de datos falla, el ajuste no se puede escribir


class BackupError(Exception):
    """No se ha podido hacer la copia; el mensaje es para el dueño (sin datos suyos)."""


def _now() -> datetime:
    return datetime.now()


def folder() -> Path:
    """Carpeta de las copias: `copias`, junto al fichero de la base de datos."""
    return db.db_path().parent / FOLDER


def _name(day: date) -> str:
    return f"hucha-{day.isoformat()}.db"


def _day_of(name: str) -> date | None:
    m = PATTERN.match(name)
    if not m:
        return None
    try:
        return date(int(m.group(1)), int(m.group(2)), int(m.group(3)))
    except ValueError:
        return None


def copies() -> list[dict]:
    """Las copias que hay (solo las de este módulo), de la más antigua a la más nueva:
    {'path', 'name', 'day', 'size', 'when' (cuándo se escribió)}."""
    out = []
    try:
        entries = list(folder().iterdir())
    except OSError:
        return out
    for path in entries:
        day = _day_of(path.name)
        if day is None:
            continue
        try:
            if not path.is_file() or path.is_symlink():
                continue
            info = path.stat()
        except OSError:
            continue
        out.append({"path": path, "name": path.name, "day": day, "size": info.st_size,
                    "when": datetime.fromtimestamp(info.st_mtime)})
    out.sort(key=lambda c: c["day"])
    return out


def keep(days: list[date], today: date) -> set[date]:
    """Qué días se conservan: los últimos KEEP_DAILY con copia y, de cada uno de los últimos
    KEEP_MONTHS meses (contando el de `today`), el primero que tenga copia."""
    days = sorted(set(days))
    kept = set(days[-KEEP_DAILY:])
    year, month = today.year, today.month
    for _ in range(KEEP_MONTHS):
        of_month = [d for d in days if (d.year, d.month) == (year, month)]
        if of_month:
            kept.add(of_month[0])
        year, month = (year, month - 1) if month > 1 else (year - 1, 12)
    return kept


def prune(today: date | None = None) -> int:
    """Borra las copias propias que ya no toca conservar. Devuelve cuántas. No lanza."""
    today = today or _now().date()
    found = copies()
    kept = keep([c["day"] for c in found], today)
    removed = 0
    for c in found:
        if c["day"] in kept or c["day"] > today:      # una copia «del futuro» (reloj cambiado) no se borra
            continue
        try:
            c["path"].unlink()
            removed += 1
        except OSError:
            log.warning("no se ha podido borrar una copia antigua: %s", c["name"])
    return removed


def last() -> dict | None:
    """La copia escrita más recientemente (None si no hay ninguna)."""
    found = copies()
    return max(found, key=lambda c: c["when"]) if found else None


def due(now: datetime | None = None) -> bool:
    """¿Toca copia automática? Sí cuando no hay ninguna o la del día más reciente se escribió
    hace MIN_AGE o más. Una copia «del futuro» (su nombre o su hora de escritura son posteriores
    a ahora: reloj cambiado, fichero traído de otro sitio) no cuenta: si contara, no se haría
    ninguna copia hasta que el reloj la alcanzase. Tampoco manda una copia vieja devuelta a la
    carpeta con la hora de hoy: decide la del día más reciente, no la última escrita."""
    now = now or _now()
    valid = [c for c in copies() if c["day"] <= now.date() and c["when"] <= now]
    if not valid:
        return True
    newest = max(valid, key=lambda c: (c["day"], c["when"]))
    return now - newest["when"] >= MIN_AGE


def _drop(path: Path) -> None:
    for extra in (path, path.with_name(path.name + "-wal"), path.with_name(path.name + "-shm"),
                  path.with_name(path.name + "-journal")):
        try:
            extra.unlink()
        except OSError:
            pass


def make(now: datetime | None = None) -> dict:
    """Escribe la copia de hoy (sustituye la de hoy si ya había una) y limpia las que sobran.
    Devuelve la copia como en `copies()`. Lanza BackupError si no se puede."""
    now = now or _now()
    source = db.db_path()
    with _lock:
        if not source.is_file():
            raise BackupError("Todavía no hay base de datos que copiar.")
        target = folder() / _name(now.date())
        tmp = target.with_name(target.name + ".tmp")
        try:
            target.parent.mkdir(parents=True, exist_ok=True)
            _drop(tmp)
            src = sqlite3.connect(source, timeout=10)
            try:
                dst = sqlite3.connect(tmp)
                try:
                    src.backup(dst)
                    # La copia se abre y se comprueba ANTES de ponerla en su sitio: una copia rota
                    # nunca sustituye a una buena.
                    check = dst.execute("PRAGMA quick_check").fetchone()
                finally:
                    dst.close()
            finally:
                src.close()
            if not check or check[0] != "ok":
                raise BackupError("La copia no ha pasado la comprobación de SQLite.")
            os.replace(tmp, target)
            os.utime(target, (now.timestamp(), now.timestamp()))
        except BackupError:
            _drop(tmp)
            raise
        except (OSError, sqlite3.Error) as exc:
            _drop(tmp)
            log.exception("no se ha podido hacer la copia de seguridad")
            raise BackupError(_reason(exc)) from exc
        _drop(tmp)                                   # por si SQLite dejó ficheros auxiliares del temporal
        prune(now.date())
        info = target.stat()
        return {"path": target, "name": target.name, "day": now.date(), "size": info.st_size,
                "when": datetime.fromtimestamp(info.st_mtime)}


def _reason(exc: Exception) -> str:
    """Motivo en palabras sencillas. Nunca el texto de la excepción (puede llevar rutas)."""
    if isinstance(exc, PermissionError):
        return "No hay permiso para escribir en la carpeta de copias."
    if isinstance(exc, OSError) and getattr(exc, "errno", None) == 28:
        return "No queda sitio en el disco."
    if isinstance(exc, sqlite3.Error):
        return "SQLite no ha podido leer la base de datos o escribir la copia."
    return "No se ha podido escribir el fichero de la copia."


def _set_error(text: str | None, now: datetime) -> None:
    global _last_error
    _last_error = {"when": now.isoformat(timespec="seconds"), "text": text} if text else None
    if not db.db_path().is_file():                   # sin base de datos no hay dónde apuntarlo (y abrirla la crearía)
        return
    try:
        with db.connect() as con:
            if text:
                con.execute("INSERT INTO settings (key, value) VALUES (?, ?)"
                            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                            (ERROR_KEY, json.dumps(_last_error, ensure_ascii=False)))
            else:
                con.execute("DELETE FROM settings WHERE key = ?", (ERROR_KEY,))
    except Exception:
        log.warning("no se ha podido apuntar el estado de la copia de seguridad")


def last_error() -> dict | None:
    """El último fallo, si la última vez falló: {'when': datetime | None, 'text'}."""
    data = _last_error
    if data is None and db.db_path().is_file():
        try:
            with db.connect() as con:
                row = con.execute("SELECT value FROM settings WHERE key = ?", (ERROR_KEY,)).fetchone()
            data = json.loads(row[0]) if row and row[0] else None
        except Exception:
            data = None
    if not isinstance(data, dict) or not data.get("text"):
        return None
    try:
        when = datetime.fromisoformat(str(data.get("when")))
    except ValueError:
        when = None
    return {"when": when, "text": str(data["text"])[:200]}


def run(force: bool = False, now: datetime | None = None) -> dict:
    """Hace la copia si toca (o siempre con `force`: el botón de Ajustes). NUNCA lanza.
    Devuelve {'made': bool, 'ok': bool, 'error': texto o '', 'copy': dict o None}."""
    now = now or _now()
    try:
        if not force and not due(now):
            return {"made": False, "ok": True, "error": "", "copy": None}
        copy = make(now)
        _set_error(None, now)
        return {"made": True, "ok": True, "error": "", "copy": copy}
    except BackupError as exc:
        _set_error(str(exc), now)
        return {"made": False, "ok": False, "error": str(exc), "copy": None}
    except Exception:
        log.exception("fallo inesperado en la copia de seguridad")
        text = "No se ha podido hacer la copia."
        _set_error(text, now)
        return {"made": False, "ok": False, "error": text, "copy": None}


def size_text(size: int) -> str:
    """'812 kB', '1,4 MB'."""
    if size < 1000:
        return f"{size} B"
    if size < 1_000_000:
        return f"{round(size / 1000)} kB"
    return f"{size / 1_000_000:.1f} MB".replace(".", ",")


def status() -> dict:
    """Lo que enseña la tarjeta de Ajustes. No lanza."""
    found = copies()
    newest = max(found, key=lambda c: c["when"]) if found else None
    return {
        "folder": str(folder()),
        "count": len(found),
        "last": ({"when": newest["when"], "day": newest["day"], "size_text": size_text(newest["size"])}
                 if newest else None),
        "total_text": size_text(sum(c["size"] for c in found)),
        "oldest": found[0]["day"] if found else None,
        "error": last_error(),
        "keep_daily": KEEP_DAILY, "keep_months": KEEP_MONTHS,
    }


# ───────────────────────── temporizador ─────────────────────────

def _loop() -> None:
    wait = FIRST_TICK_SECONDS
    while not _stop.wait(wait):
        wait = TICK_SECONDS
        run()


def scheduler_allowed() -> bool:
    """En los tests no hay copias automáticas. Sin red sí: la copia no sale del ordenador."""
    return "PYTEST_CURRENT_TEST" not in os.environ


def start_scheduler(force: bool = False) -> bool:
    """Arranca el hilo (daemon) que mira cada hora si toca copia; la primera vez, a los pocos
    segundos de arrancar. False si no debe correr (tests) o ya corre."""
    global _thread
    if not force and not scheduler_allowed():
        return False
    if _thread is not None and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="hucha-copias", daemon=True)
    _thread.start()
    return True


def stop_scheduler() -> None:
    _stop.set()
