"""Tipos de cambio frente al euro, guardados en la base de datos y refrescados cada 12 h.

`get_rates()` NUNCA sale a la red: devuelve al momento lo que hay guardado y,
si está caducado, lanza la descarga en un hilo aparte (como mucho una a la
vez). Así ninguna pantalla se queda esperando a un servidor externo. El
arranque de la app (main.py) pide un primer refresco con `refresh_in_background()`.
"""
import os
import threading
from datetime import datetime, timedelta

import httpx

from . import db

RATES_URL = "https://open.er-api.com/v6/latest/EUR"
MAX_AGE = timedelta(hours=12)
RETRY_AFTER_FAILURE = 600  # segundos sin reintentar tras un fallo de red
TIMEOUT = httpx.Timeout(6.0, connect=3.0)
FAILURE_KEY = "fx_last_failure"   # ajuste interno: cuándo falló la última descarga (ISO 8601)

_lock = threading.Lock()
_refreshing = False


def _stored() -> tuple[dict[str, float], datetime | None]:
    with db.connect() as con:
        rows = con.execute("SELECT currency, per_eur, fetched_at FROM fx_rates").fetchall()
    if not rows:
        return {}, None
    rates = {r["currency"]: r["per_eur"] for r in rows}
    try:
        return rates, datetime.fromisoformat(rows[0]["fetched_at"])
    except (TypeError, ValueError):
        return rates, None


def _recently_failed() -> bool:
    """¿Falló la descarga hace poco? Se guarda en la base de datos para que un
    reinicio (o --reload) no vuelva a intentarlo enseguida."""
    with db.connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (FAILURE_KEY,)).fetchone()
    if row is None or not row["value"]:
        return False
    try:
        seconds = (datetime.now() - datetime.fromisoformat(row["value"])).total_seconds()
    except (TypeError, ValueError):
        return False
    return 0 <= seconds < RETRY_AFTER_FAILURE


def _set_failure(when: datetime | None) -> None:
    with db.connect() as con:
        if when is None:
            con.execute("DELETE FROM settings WHERE key = ?", (FAILURE_KEY,))
        else:
            con.execute(
                "INSERT INTO settings (key, value) VALUES (?, ?)"
                " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
                (FAILURE_KEY, when.replace(microsecond=0).isoformat()))


def is_stale(fetched: datetime | None) -> bool:
    return not (fetched and datetime.now() - fetched < MAX_AGE)


def get_rates() -> tuple[dict[str, float], datetime | None]:
    """Devuelve ({moneda: unidades por 1 EUR}, cuándo se actualizó), sin esperar a la red.

    Si los tipos guardados están caducados se devuelven igualmente y se pide
    un refresco en segundo plano (la siguiente pantalla ya verá los nuevos); si
    nunca los hubo, solo EUR. Con HUCHA_OFFLINE=1 (tests) nunca se sale a la red.
    """
    rates, fetched = _stored()
    if is_stale(fetched):
        refresh_in_background()
    return (rates or {"EUR": 1.0}), fetched


def refresh_now() -> bool:
    """Descarga los tipos y los guarda. Bloquea hasta TIMEOUT: no lo llames desde
    una petición web. Devuelve True si se actualizaron."""
    try:
        data = httpx.get(RATES_URL, timeout=TIMEOUT).json()
        fresh = {str(k): float(v) for k, v in data["rates"].items() if float(v) > 0}
        if not fresh:
            raise ValueError("respuesta sin tipos")
    except Exception:
        try:
            _set_failure(datetime.now())
        except Exception:
            pass
        return False
    now = datetime.now().replace(microsecond=0)
    with db.connect() as con:
        con.execute("DELETE FROM fx_rates")
        con.executemany(
            "INSERT INTO fx_rates (currency, per_eur, fetched_at) VALUES (?, ?, ?)",
            [(c, r, now.isoformat()) for c, r in fresh.items()],
        )
        con.execute("DELETE FROM settings WHERE key = ?", (FAILURE_KEY,))
    return True


def _job() -> None:
    global _refreshing
    try:
        refresh_now()
    finally:
        with _lock:
            _refreshing = False


def refresh_in_background(force: bool = False) -> bool:
    """Lanza la descarga en un hilo si hace falta. No bloquea. Devuelve True si
    arrancó una (False: sin red permitida, fallo reciente, ya hay una en marcha
    o los tipos están al día). `force=True` ignora la antigüedad y el último fallo."""
    global _refreshing
    if os.environ.get("HUCHA_OFFLINE"):
        return False
    if not force:
        try:
            if not is_stale(_stored()[1]) or _recently_failed():
                return False
        except Exception:
            return False
    with _lock:
        if _refreshing:
            return False
        _refreshing = True
    threading.Thread(target=_job, name="hucha-fx", daemon=True).start()
    return True


def to_eur_cents(amount_cents: int, currency: str, rates: dict[str, float]) -> int | None:
    if currency == "EUR":
        return amount_cents
    rate = rates.get(currency)
    if not rate:
        return None
    return round(amount_cents / rate)
