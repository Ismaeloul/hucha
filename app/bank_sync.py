"""Conexión con los bancos: guardar el permiso, importar movimientos y sincronizar sola.

Todo lo que toca las tablas bank_* vive aquí; la API está en app/banking.py y
las pantallas en app/routes/banco.py.

Reglas de la importación (ver `sync`):
  * Es idempotente: cada movimiento asentado del banco tiene un `external_id`
    estable ('eb:<16 de identification_hash>:<entry_reference>' o, si el banco no
    da referencia, un hash del contenido con contador). Lo que ya existe en
    `transactions` o en `bank_ignored` se salta entero: nunca se pisa lo que el
    dueño haya cambiado.
  * Los pendientes (PDNG) se borran y se vuelven a poner en cada sincronización
    (`pending = 1`, ids 'ebp:...'). Son solo informativos: no cuentan en ningún
    total (repo los excluye) ni mueven saldos, y solo se les puede cambiar la categoría.
  * Los movimientos entran SIN tocar saldos; al final el saldo de la cuenta se
    FIJA con el que dice el banco.
  * Un traspaso entre cuentas propias acaba siendo UNA fila 'traspaso'. Dos filas del
    banco solo se funden si, además de coincidir importe y fechas, el texto de una
    NOMBRA la cuenta de la otra, o las dos llevan el mismo nombre de la otra parte
    (el del dueño): un gasto y un ingreso del mismo importe sin más no son un traspaso.
  * Cada fila importada apunta en `balance_applied` si movió el saldo de una cuenta
    llevada a mano (0 = no; 1 / 2 = sí, el lado `account_id` / la contrapartida;
    -1 / -2 = por decidir: es del mismo día en que se puso ese saldo o se conectó el
    banco, y el dueño lo resuelve en la pantalla del banco). Con eso, borrar o
    cambiar la fila después deshace exactamente lo que se aplicó (repo._effect).
  * Un movimiento que el dueño ya había apuntado a mano (misma cuenta, mismo
    importe, 3 días) no se duplica: se enlaza con el del banco.
  * Mientras haya datos de ejemplo no se importa nada.
  * Cada fila se CLASIFICA con `classify` a partir de lo que da el banco (sentido, otra
    parte, texto y tipo de operación): devolución de una compra -> 'reembolso' con el nombre
    del comercio; dinero que va o viene de otra cuenta o bolsillo del dueño -> 'traspaso'
    (con la otra cuenta si el texto la nombra; si no, sin contrapartida: importe negativo =
    sale, positivo = entra); lo demás, 'gasto' o 'ingreso'. La descripción nunca es el nombre
    del propio dueño si hay un texto mejor.
  * `reclassify` vuelve a pasar esas reglas por lo ya importado, una vez por versión de las
    reglas (ajuste `eb_reglas_version`), sin tocar lo que el dueño cambió a mano ni el saldo de
    ninguna cuenta del banco; un saldo llevado a mano (la libreta) se mueve con la misma regla
    que al importar: solo por lo posterior al día en que el dueño lo puso.

Día de un movimiento: un cargo lleva el día del apunte (`booking_date`: el de la compra). El
dinero que LLEGA de fuera (reembolsos, ingresos) lleva el día de valor (`value_date`) cuando el
banco lo da y es posterior al del apunte: Revolut apunta el reembolso de una compra con el día
de la compra original y el dinero entra días después. Los traspasos entre cuentas del dueño
siguen con el día del apunte. Lo ya importado con la regla antigua se corrige al volver a
leerlo (`_fix_known`), salvo que el dueño le haya cambiado la fecha; ver `DATES_VERSION`.

Fechas: las de bank_connections se guardan en UTC con desfase; accounts.last_sync,
como el resto de Hucha, en hora local sin zona.
"""
from __future__ import annotations

import hashlib
import json
import logging
import os
import re
import secrets
import sqlite3
import threading
from datetime import date, datetime, timedelta, timezone
from decimal import ROUND_HALF_UP, Decimal, InvalidOperation
from typing import Any

from . import banking, db, repo
from .banking import BankError

log = logging.getLogger("hucha.banco")

BANKS = ("boursobank", "revolut")
BANK_NAMES = {"boursobank": "Boursobank", "revolut": "Revolut"}
# Qué cuentas de Hucha puede alimentar cada banco.
GROUPS = {"boursobank": ("boursobank", "lep", "livret_a"), "revolut": ("revolut",)}
ACCOUNT_NAMES = {"boursobank": "Boursobank", "revolut": "Revolut", "swile": "Swile",
                 "lep": "LEP", "livret_a": "Livret A"}

STATE_MINUTES = 30
HISTORY_DAYS = 730            # primera descarga: hasta dos años atrás
OVERLAP_DAYS = 10             # las siguientes vuelven a mirar los últimos días
FALLBACK_DAYS = 89            # si el banco rechaza el periodo
PAIR_DAYS = 3                 # margen para casar las dos mitades de un traspaso
SYNC_EVERY = timedelta(hours=6)
RATE_LIMIT_WAIT = timedelta(hours=6)
RETRY_WAIT = timedelta(hours=2)
WARN_DAYS = 14
BALANCE_PREFERENCE = ("ITAV", "XPCD", "CLAV", "ITBD", "CLBD")
BOOKED_STATUSES = {"BOOK", "BOOKED"}
PENDING_STATUSES = {"PDNG", "PENDING"}
REJECTED_STATUSES = {"CNCL", "RJCT"}           # el pago no llegó a hacerse: nunca se importa
WAITING_STATUSES = {"SCHD", "HOLD"}            # programado o retenido: entrará cuando se asiente
SKIP_STATUSES = REJECTED_STATUSES | WAITING_STATUSES
# Por qué no se importa un movimiento que da el banco (informe de la importación).
SKIP_REASONS = ("rechazado", "programado", "estado", "cero", "invalido", "moneda")
REPORT_KEY = "eb_informe_{}"
RULES_VERSION = 2                              # súbelo al cambiar `classify`: lo ya importado se repasa una vez
RULES_KEY = "eb_reglas_version"
RECLASS_REPORT_KEY = "eb_reclasificacion"      # resumen de la última reclasificación (JSON)
# Día de valor para el dinero que llega (ver «Fechas» en la cabecera). Lo ya importado se corrige
# al volver a leerlo; como una sincronización normal solo relee unos días, la primera tras
# actualizar pide TODO el historial una vez por banco. Estado en el ajuste `eb_fechas_<banco>`.
DATES_VERSION = 1
DATES_KEY = "eb_fechas_{}"
DATES_TRIES = 3                                # veces que «Sincronizar ahora» lo intenta solo; después, el botón del informe
REFUND_LOOKBACK_DAYS = 60                      # la compra que devuelve un reembolso se busca hasta 60 días atrás
MANUAL_BALANCE_KEY = "ajustes_saldo_{}"      # lo escribe Ajustes al poner un saldo a mano
MAX_DESCRIPTION = 80
MAX_RAW = 500
# Libreta de ahorro de los traspasos del banco que no dicen cuál es («Virement depuis LIVRET
# D'EPARGNE», «Virement depuis BoursoBank»): ajuste `bank_savings_default`, 'lep' o 'livret_a'.
SAVINGS_KEY = "bank_savings_default"
SAVINGS_KEYS = ("lep", "livret_a")
SETTLEMENT_DESCRIPTION = "Liquidación de la tarjeta de débito diferido"
SETTLEMENT_CREDIT = "Abono de la tarjeta de débito diferido"

_lock = threading.Lock()      # una sola importación a la vez


# ───────────────────────── fechas ─────────────────────────

def _now() -> datetime:
    """Ahora, en UTC. Los tests lo sustituyen."""
    return datetime.now(timezone.utc)


def _today() -> date:
    return _now().astimezone().date()


def _iso(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat(timespec="seconds")


def _local_iso(dt: datetime) -> str:
    return dt.astimezone().replace(tzinfo=None, microsecond=0).isoformat()


def parse_dt(text: Any) -> datetime | None:
    """ISO 8601 -> datetime con zona (sin zona se entiende hora local). None si no se entiende."""
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    return dt.astimezone() if dt.tzinfo is None else dt


def _sqlite_utc(text: Any) -> datetime | None:
    """Fecha de `datetime('now')` de SQLite (UTC sin zona)."""
    try:
        return datetime.fromisoformat(str(text)).replace(tzinfo=timezone.utc)
    except (TypeError, ValueError):
        return None


# ───────────────────────── lectura de las tablas ─────────────────────────

def connection(account_key: str) -> dict | None:
    with db.connect() as con:
        row = con.execute("SELECT * FROM bank_connections WHERE account_key = ?", (account_key,)).fetchone()
    return dict(row) if row else None


def connections() -> dict[str, dict]:
    with db.connect() as con:
        return {r["account_key"]: dict(r) for r in con.execute("SELECT * FROM bank_connections")}


def bank_accounts(account_key: str) -> list[dict]:
    """Cuentas que el banco devolvió para esa conexión, en orden estable."""
    with db.connect() as con:
        return [dict(r) for r in con.execute(
            "SELECT b.* FROM bank_accounts b JOIN bank_connections c ON c.id = b.connection_id"
            " WHERE c.account_key = ? ORDER BY b.id", (account_key,))]


def fed_keys() -> dict[str, str]:
    """{cuenta de Hucha: banco que la alimenta} para todas las conexiones guardadas."""
    with db.connect() as con:
        return {r["hucha_account"]: r["account_key"] for r in con.execute(
            "SELECT b.hucha_account, c.account_key FROM bank_accounts b"
            " JOIN bank_connections c ON c.id = b.connection_id WHERE b.hucha_account IS NOT NULL")}


def balance_keys() -> set[str]:
    """Cuentas de Hucha cuyo SALDO viene de verdad del banco: alimentadas y con un saldo en euros
    recibido alguna vez. Una cuenta alimentada de la que el banco no da saldo (puede pasar con
    un livret) sigue con el saldo que el dueño pone a mano."""
    with db.connect() as con:
        return {r["hucha_account"] for r in con.execute(
            "SELECT hucha_account FROM bank_accounts WHERE hucha_account IS NOT NULL AND balance_at IS NOT NULL")}


def hash16(identification_hash: str) -> str:
    return str(identification_hash or "")[:16]


def savings_default(con=None) -> str:
    """Libreta ('lep' o 'livret_a') a la que van, o de la que vienen, los traspasos del banco
    con el ahorro cuyo texto no dice cuál es. Ajuste `bank_savings_default`; por defecto el LEP."""
    def read(c) -> str:
        row = c.execute("SELECT value FROM settings WHERE key = ?", (SAVINGS_KEY,)).fetchone()
        return str(row["value"] or "").strip().lower() if row else ""
    if con is not None:
        value = read(con)
    else:
        with db.connect() as own:
            value = read(own)
    return value if value in SAVINGS_KEYS else "lep"


# ───────────────────────── estados de autorización ─────────────────────────

def new_state(account_key: str, aspsp_name: str, aspsp_country: str, redirect_url: str) -> str:
    """Crea un `state` aleatorio de un solo uso, válido 30 minutos."""
    state = secrets.token_urlsafe(32)
    now = _now()
    with db.connect() as con:
        con.execute("DELETE FROM bank_auth_states WHERE valid_until < ?", (_iso(now - timedelta(days=1)),))
        con.execute(
            "INSERT INTO bank_auth_states (state, account_key, aspsp_name, aspsp_country, redirect_url, valid_until)"
            " VALUES (?,?,?,?,?,?)",
            (state, account_key, aspsp_name, aspsp_country, redirect_url,
             _iso(now + timedelta(minutes=STATE_MINUTES))))
    return state


def set_state_authorization(state: str, authorization_id: str) -> None:
    with db.connect() as con:
        con.execute("UPDATE bank_auth_states SET authorization_id = ? WHERE state = ?",
                    (str(authorization_id or "")[:200] or None, state))


def discard_state(state: str) -> None:
    with db.connect() as con:
        con.execute("DELETE FROM bank_auth_states WHERE state = ?", (str(state or ""),))


def consume_state(state: str) -> tuple[dict | None, str]:
    """Gasta un `state`. Devuelve (fila, '') si vale; (None, 'desconocido' | 'caducado') si no.
    Valga o no, la fila se borra: no se puede usar dos veces."""
    state = str(state or "")
    if not state or len(state) > 200:
        return None, "desconocido"
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM bank_auth_states WHERE state = ?", (state,)).fetchone()
        if row is None:
            return None, "desconocido"
        con.execute("DELETE FROM bank_auth_states WHERE state = ?", (state,))
    until = parse_dt(row["valid_until"])
    if until is None or until < _now() or row["account_key"] not in BANKS:
        return None, "caducado"
    return dict(row), ""


# ───────────────────────── guardar el permiso y las cuentas ─────────────────────────

def _tail(value: Any) -> str:
    text = re.sub(r"[^0-9A-Za-z]", "", str(value or ""))
    return text[-4:] if len(text) >= 4 else ""


def _account_fields(acc: dict) -> dict | None:
    """Lo que Hucha guarda de una cuenta del banco. Del IBAN, solo los 4 últimos caracteres."""
    uid = str(acc.get("uid") or "").strip()
    if not uid:
        return None
    account_id = acc.get("account_id") if isinstance(acc.get("account_id"), dict) else {}
    iban = account_id.get("iban") or ""
    other = account_id.get("other") if isinstance(account_id.get("other"), dict) else {}
    tail = _tail(iban) or _tail(other.get("identification"))
    ident = str(acc.get("identification_hash") or "").strip()
    if not ident:
        # El banco no dio un identificador estable: se deriva de lo que distingue a la cuenta.
        seed = "|".join(str(x or "") for x in (iban, other.get("identification"), acc.get("name"),
                                                acc.get("product"), acc.get("currency")))
        ident = "sinhash" + hashlib.sha256(seed.encode("utf-8")).hexdigest()[:40]
    name = str(acc.get("name") or acc.get("details") or "").strip()
    return {
        "uid": uid[:200], "identification_hash": ident[:200], "iban_tail": tail,
        "name": name[:80], "product": str(acc.get("product") or "").strip()[:80],
        "cash_account_type": str(acc.get("cash_account_type") or "").strip().upper()[:8],
        "currency": (str(acc.get("currency") or "EUR").strip().upper() or "EUR")[:3],
    }


def store_session(account_key: str, aspsp_name: str, aspsp_country: str, session: dict,
                  psu_headers: list[str] | None = None) -> int:
    """Guarda (o renueva) la conexión de un banco con lo que devolvió POST /sessions.

    Al renovar, las cuentas se reconocen por `identification_hash`: conservan a qué
    cuenta de Hucha van y todo su historial; solo cambia el `uid`. Las que el banco
    ya no devuelve se quitan. Devuelve cuántas cuentas ha devuelto el banco.
    Lanza ValueError si la respuesta no trae sesión.
    """
    if account_key not in BANKS:
        raise ValueError("banco desconocido")
    session_id = str(session.get("session_id") or "").strip()
    if not session_id:
        raise ValueError("la respuesta no trae sesión")
    access = session.get("access") if isinstance(session.get("access"), dict) else {}
    until = parse_dt(access.get("valid_until"))
    raw_accounts = session.get("accounts") if isinstance(session.get("accounts"), list) else []
    accounts = [f for f in (_account_fields(a) for a in raw_accounts if isinstance(a, dict)) if f]
    now = _iso(_now())
    headers = json.dumps([str(h)[:60] for h in (psu_headers or []) if h][:12])
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM bank_connections WHERE account_key = ?", (account_key,)).fetchone()
        if row is None:
            conn_id = con.execute(
                "INSERT INTO bank_connections (account_key, aspsp_name, aspsp_country, session_id, valid_until,"
                " status, psu_headers, authorized_at) VALUES (?,?,?,?,?,'conectada',?,?)",
                (account_key, aspsp_name[:120], aspsp_country[:2], session_id[:200],
                 _iso(until) if until else None, headers, now)).lastrowid
        else:
            conn_id = row["id"]
            if psu_headers is None and row["aspsp_name"] == aspsp_name and row["aspsp_country"] == aspsp_country:
                headers = row["psu_headers"]
            con.execute(
                "UPDATE bank_connections SET aspsp_name = ?, aspsp_country = ?, session_id = ?, valid_until = ?,"
                " status = 'conectada', psu_headers = ?, authorized_at = ?, last_error = NULL,"
                " next_sync_after = NULL WHERE id = ?",
                (aspsp_name[:120], aspsp_country[:2], session_id[:200], _iso(until) if until else None,
                 headers, now, conn_id))
        seen = []
        for acc in accounts:
            if acc["identification_hash"] in seen:
                continue
            seen.append(acc["identification_hash"])
            old = con.execute("SELECT id FROM bank_accounts WHERE connection_id = ? AND identification_hash = ?",
                              (conn_id, acc["identification_hash"])).fetchone()
            if old is None:
                con.execute(
                    "INSERT INTO bank_accounts (connection_id, uid, identification_hash, iban_tail, name, product,"
                    " cash_account_type, currency) VALUES (?,?,?,?,?,?,?,?)",
                    (conn_id, acc["uid"], acc["identification_hash"], acc["iban_tail"], acc["name"],
                     acc["product"], acc["cash_account_type"], acc["currency"]))
            else:
                con.execute(
                    "UPDATE bank_accounts SET uid = ?, iban_tail = ?, name = ?, product = ?,"
                    " cash_account_type = ?, currency = ? WHERE id = ?",
                    (acc["uid"], acc["iban_tail"], acc["name"], acc["product"], acc["cash_account_type"],
                     acc["currency"], old["id"]))
        gone = [r for r in con.execute("SELECT * FROM bank_accounts WHERE connection_id = ?", (conn_id,))
                if r["identification_hash"] not in seen]
        for r in gone:
            _release_account(con, r)
            con.execute("DELETE FROM bank_accounts WHERE id = ?", (r["id"],))
        _refresh_account_flags(con, account_key)
    return len(seen)


def _release_account(con, bank_row) -> None:
    """Una cuenta del banco deja de alimentar a Hucha: sus pendientes ya no se renovarán, se quitan."""
    if not bank_row["hucha_account"]:
        return
    # Solo los de ESA cuenta de Hucha: los 16 caracteres del id pueden ser los mismos en dos
    # bancos del mismo titular (pasa con los reales) y el prefijo solo no los distingue.
    prefix = "ebp:" + hash16(bank_row["identification_hash"]) + ":"
    con.execute("DELETE FROM transactions WHERE pending = 1 AND substr(external_id, 1, ?) = ?"
                " AND account_id = (SELECT id FROM accounts WHERE key = ?)",
                (len(prefix), prefix, bank_row["hucha_account"]))


def _refresh_account_flags(con, account_key: str, status: str | None = None) -> None:
    """Pone en `accounts` la verdad sobre cada cuenta del grupo: alimentada por el banco o a mano."""
    conn = con.execute("SELECT * FROM bank_connections WHERE account_key = ?", (account_key,)).fetchone()
    fed = set()
    if conn is not None:
        fed = {r["hucha_account"] for r in con.execute(
            "SELECT hucha_account FROM bank_accounts WHERE connection_id = ? AND hucha_account IS NOT NULL",
            (conn["id"],))}
    state = status or (conn["status"] if conn is not None else "")
    shown = "caducada" if state == "caducada" else "conectada"
    for key in GROUPS[account_key]:
        if key in fed:
            con.execute("UPDATE accounts SET connection = 'enable_banking', connection_status = ? WHERE key = ?",
                        (shown, key))
        else:
            con.execute("UPDATE accounts SET connection = 'manual', connection_status = 'sin_conectar'"
                        " WHERE key = ? AND connection = 'enable_banking'", (key,))


def _words(text: Any) -> str:
    return " " + " ".join(re.sub(r"[^a-z0-9]+", " ", db.norm_text(text)).split()) + " "


def named_target(text: Any, debit: bool) -> str | None:
    """Cuenta propia que el texto del banco nombra con claridad, o None (también si nombra dos).

    Salidas (debit): 'revolut', 'lep', 'livret_a'. Entradas: solo las de ahorro
    (dinero que vuelve de un livret); un ingreso «de Revolut» puede ser de cualquiera.
    """
    t = _words(text)
    hits = set()
    if debit and " revolut" in t:
        hits.add("revolut")
    if " livret a " in t:
        hits.add("livret_a")
    if " lep " in t or " livret d epargne populaire " in t or " livret epargne populaire " in t:
        hits.add("lep")
    return hits.pop() if len(hits) == 1 else None


GENERIC_DESCRIPTION = "Movimiento del banco"


def names_account(text: Any, account_key: str) -> bool:
    """¿El texto del banco nombra esa cuenta propia? (para casar las dos mitades de un traspaso)."""
    t = _words(text)
    if account_key == "revolut":
        return " revolut" in t
    if account_key == "boursobank":
        return " boursobank" in t or " boursorama" in t or " bourso " in t
    if account_key == "livret_a":
        return " livret a " in t
    if account_key == "lep":
        return " lep " in t or " livret d epargne populaire " in t or " livret epargne populaire " in t
    return False


def euro_account(currency: Any) -> bool:
    """¿Se puede usar la cuenta? Sí si es en euros o si el banco no dice la moneda: vacío o
    «XXX», que es lo que manda Boursobank (visto el 20 dic 2026). Cada saldo y cada
    movimiento trae su propia moneda y se comprueba aparte, así que nada que no sea euros entra."""
    return str(currency or "").strip().upper() in ("", "EUR", "XXX")


def suggest_mapping(account_key: str, accounts: list[dict]) -> dict[int, str | None]:
    """Propuesta de a qué cuenta de Hucha va cada cuenta del banco (None = no usar).
    Respeta lo ya elegido; para lo demás: cuenta corriente en euros -> la principal del
    banco; ahorro con nombre reconocible -> LEP / Livret A; otra moneda -> no usar."""
    allowed = GROUPS[account_key]
    out: dict[int, str | None] = {}
    used: set[str] = set()
    for acc in accounts:
        if acc.get("hucha_account") in allowed and acc["hucha_account"] not in used:
            out[acc["id"]] = acc["hucha_account"]
            used.add(acc["hucha_account"])
    for acc in accounts:
        if acc["id"] in out:
            continue
        guess = None
        if euro_account(acc.get("currency")):
            kind = acc.get("cash_account_type") or ""
            named = named_target(f"{acc.get('name', '')} {acc.get('product', '')}", debit=False)
            if named in allowed and kind in ("SVGS", "", "OTHR", "CACC"):
                guess = named
            elif kind == "CACC" and named is None:
                guess = account_key
        if guess in used:
            guess = None
        if guess:
            used.add(guess)
        out[acc["id"]] = guess
    return out


def save_mapping(account_key: str, mapping: dict[int, str | None]) -> int:
    """Guarda a qué cuenta de Hucha va cada cuenta del banco. Devuelve cuántas se usan.
    ValueError (texto para el dueño) si una cuenta de Hucha se repite o no es de ese banco."""
    if account_key not in BANKS:
        raise ValueError("Banco desconocido.")
    allowed = GROUPS[account_key]
    chosen = [v for v in mapping.values() if v]
    if any(v not in allowed for v in chosen):
        raise ValueError("Esa cuenta de Hucha no se puede alimentar desde este banco.")
    if len(chosen) != len(set(chosen)):
        raise ValueError("Has elegido la misma cuenta de Hucha para dos cuentas del banco. Cada una solo puede venir de una.")
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        conn = con.execute("SELECT id FROM bank_connections WHERE account_key = ?", (account_key,)).fetchone()
        if conn is None:
            raise ValueError("Este banco no está conectado.")
        rows = list(con.execute("SELECT * FROM bank_accounts WHERE connection_id = ?", (conn["id"],)))
        for r in rows:
            target = mapping.get(r["id"])
            if target and not euro_account(r["currency"]):
                raise ValueError("Hucha solo lleva euros: una cuenta en otra moneda no se puede usar.")
        con.execute("UPDATE bank_accounts SET hucha_account = NULL WHERE connection_id = ?", (conn["id"],))
        for r in rows:
            target = mapping.get(r["id"]) or None
            if target:
                con.execute("UPDATE bank_accounts SET hucha_account = ? WHERE id = ?", (target, r["id"]))
            elif r["hucha_account"]:
                _release_account(con, r)
        _refresh_account_flags(con, account_key)
    return len(chosen)


def disconnect(account_key: str) -> tuple[bool, bool]:
    """Quita la conexión de un banco. Los movimientos importados se quedan; las cuentas vuelven
    a llevarse a mano. Devuelve (había conexión, Enable Banking ha confirmado el cierre)."""
    conn = connection(account_key)
    if conn is None:
        return False, False
    remote = False
    if conn.get("session_id"):
        try:
            banking.delete_session(conn["session_id"])
            remote = True
        except BankError as exc:
            remote = exc.session_gone          # ya estaba cerrada o caducada: no queda nada vivo
    with _lock:
        with db.connect() as con:
            con.execute("BEGIN IMMEDIATE")
            for r in con.execute("SELECT * FROM bank_accounts WHERE connection_id = ?", (conn["id"],)).fetchall():
                _release_account(con, r)
            con.execute("DELETE FROM bank_connections WHERE id = ?", (conn["id"],))
            for key in GROUPS[account_key]:
                con.execute("UPDATE accounts SET connection = 'manual', connection_status = 'sin_conectar'"
                            " WHERE key = ? AND connection = 'enable_banking'", (key,))
            con.execute("DELETE FROM settings WHERE key = ?", (REPORT_KEY.format(account_key),))
    return True, remote


# ───────────────────────── lectura de un movimiento del banco ─────────────────────────

def to_cents(text: Any) -> int | None:
    """'12.34' -> 1234 con Decimal (nunca float). None si no es un importe."""
    try:
        value = Decimal(str(text).strip().replace(",", "."))
    except (InvalidOperation, ValueError):
        return None
    if not value.is_finite() or abs(value) * 100 > 10 ** 11:
        return None
    return int((value * 100).quantize(Decimal(1), rounding=ROUND_HALF_UP))


def _clean(text: Any, limit: int) -> str:
    return " ".join(str(text or "").split())[:limit].strip()


def _bank_day(text: Any) -> date | None:
    try:
        return date.fromisoformat(str(text or "")[:10])
    except ValueError:
        return None


def _mcc(text: Any) -> str | None:
    """Código de tipo de comercio (4 cifras) que el banco da en los pagos con tarjeta; None si no lo da."""
    code = str(text or "").strip()
    return code if re.fullmatch(r"\d{4}", code) else None


def _party(raw: dict, field: str) -> str:
    party = raw.get(field)
    return _clean(party.get("name"), MAX_DESCRIPTION) if isinstance(party, dict) else ""


def parse_row(raw: dict, today: date | None = None) -> tuple[dict | None, str]:
    """Un movimiento de la API -> (fila, '') o (None, motivo).
    Motivos (SKIP_REASONS): 'rechazado' (cancelado o rechazado: el pago no se hizo),
    'programado' (programado o retenido: aún no es un movimiento), 'estado' (un estado que
    Hucha no conoce), 'moneda' (no está en euros), 'cero' (importe 0: una comprobación de
    tarjeta) e 'invalido' (sin fecha, sin importe legible o sin sentido de entrada/salida).
    Un movimiento asentado (BOOK, o sin estado) con fecha, sentido e importe en euros
    distinto de cero se importa siempre."""
    status = str(raw.get("status") or "BOOK").strip().upper()
    if status in REJECTED_STATUSES:
        return None, "rechazado"
    if status in WAITING_STATUSES:
        return None, "programado"
    if status not in BOOKED_STATUSES | PENDING_STATUSES:
        return None, "estado"
    indicator = str(raw.get("credit_debit_indicator") or "").strip().upper()
    if indicator not in ("DBIT", "CRDT"):
        return None, "invalido"
    amount = raw.get("transaction_amount") if isinstance(raw.get("transaction_amount"), dict) else {}
    currency = str(amount.get("currency") or "EUR").strip().upper()
    if currency != "EUR":
        return None, "moneda"
    cents = to_cents(amount.get("amount"))
    if cents is None:
        return None, "invalido"
    if cents == 0:
        return None, "cero"
    debit = indicator == "DBIT"
    booked = None
    for field in ("booking_date", "value_date", "transaction_date"):
        booked = _bank_day(raw.get(field))
        if booked is not None:
            break
    if booked is None or not 2000 <= booked.year <= 2100:
        return None, "invalido"
    # El día del movimiento (ver «Fechas» en la cabecera). Un cargo: el día del apunte (el de la
    # compra). Dinero que LLEGA: el día de valor si el banco lo da y es posterior al del apunte
    # (Revolut apunta un reembolso de tarjeta con el día de la compra original). Nunca un día
    # de valor que aún no ha llegado (`today`): el movimiento quedaría en el futuro y fuera de
    # todos los totales «hasta hoy». Se queda con el día del apunte y, cuando ese día llegue,
    # `_fix_known` lo pasa al de valor al volver a leerlo.
    day = booked
    value = None if debit else _bank_day(raw.get("value_date"))
    if value is not None and booked < value <= (today or _today()):
        day = value
    name = _party(raw, "creditor" if debit else "debtor")
    lines = raw.get("remittance_information")
    lines = [_clean(x, 200) for x in lines if x] if isinstance(lines, list) else ([_clean(lines, 200)] if lines else [])
    lines = [x for x in lines if x]
    code = raw.get("bank_transaction_code") if isinstance(raw.get("bank_transaction_code"), dict) else {}
    description = name or (lines[0][:MAX_DESCRIPTION].strip() if lines else "") \
        or _clean(code.get("description"), MAX_DESCRIPTION) or GENERIC_DESCRIPTION
    # Tipo de operación según el banco («CARD_PAYMENT», «PMNT CCRD POSD»…): sirve para saber si
    # es un pago con tarjeta o una transferencia sin mirar nombres (app/categorizer.py).
    bank_code = _clean(" ".join(str(code.get(k) or "") for k in ("code", "sub_code", "description")), 60)
    return {
        "pending": status in PENDING_STATUSES, "debit": debit, "cents": abs(cents), "date": day.isoformat(),
        # `booked`: el día que Hucha guardaba antes de mirar el día de valor. Los ids sin referencia
        # se calculan con él (no pueden cambiar) y sirve para corregir lo ya importado (_fix_date).
        "booked": booked.isoformat(), "mcc": _mcc(raw.get("merchant_category_code")),
        "name": name, "description": description, "raw": " | ".join(lines)[:MAX_RAW], "code": bank_code,
        "ref": str(raw.get("entry_reference") or "").strip(),
        "hint": named_target(f"{name} {' '.join(lines)}", debit),
        "fallback": _clean(code.get("description"), MAX_DESCRIPTION),
    }, ""

# ───────────────────────── clasificación de un movimiento del banco ─────────────────────────
#
# `classify` es una función pura: de lo que el banco da de un movimiento (y que Hucha guarda:
# sentido, otra parte, texto y tipo de operación) saca qué ES para Hucha. Se usa igual al
# importar y al repasar lo ya importado (`reclassify`). Los textos en inglés («Refund from…»,
# «To EUR…», «Top-Up by *1234») son los que da Revolut.

REFUND_CODES = {"CARD_REFUND", "CARD_CHARGEBACK", "CHARGE_REFUND", "REFUND", "CARD_CREDIT"}
FEE_REFUND_CODES = {"CHARGE_REFUND", "REFUND"}       # devuelven una comisión o cuota del propio banco
FEE_CODES = {"FEE", "CHARGE"}
PARTY_TITLES = {"m", "mr", "mme", "mlle", "mle", "madame", "monsieur", "mademoiselle", "sr", "sra", "don", "dona"}
# Palabras que delatan que `bank_accounts.name` es el nombre de un producto y no el del titular.
ACCOUNT_WORDS = {"compte", "cuenta", "account", "livret", "lep", "main", "courant", "corriente", "bancaire",
                 "bancaria", "joint", "epargne", "ahorro", "personal", "pocket", "current", "savings"}
# Pasarelas de pago: quien paga de verdad va en el texto, no en el nombre.
PROCESSORS = {"lemonway", "stripe", "mangopay", "paypal", "adyen", "mollie", "sumup"}
# Plataformas de suscripciones compartidas (repo.PLATAFORMAS): lo que pagan es la parte de los demás.
SHARING_PLATFORMS = {"spliiit": "Spliiit", "sharesub": "Sharesub"}
MERCHANT_ALIASES = {"klar": "Klarna"}
CURRENCIES = {"EUR", "USD", "GBP", "TRY", "CHF", "PLN", "SEK", "NOK", "DKK", "CZK", "HUF", "RON", "BGN", "MAD",
              "AED", "JPY", "CAD", "AUD", "ARS", "BRL", "INR", "NGN", "EGP", "PKR", "UAH", "MXN", "CNY", "HKD",
              "SGD", "NZD", "ZAR", "ILS", "THB", "BTC", "ETH", "XAU", "XAG"}
OWN_OUT, OWN_IN = "sale", "entra"                    # dinero que va a / viene de otra cuenta del dueño

_RE_PARTY_LINE = re.compile(r"^(?:payment from|from|to)\s+(.+)$", re.I)
_RE_REFUND_LINE = re.compile(r"^refund from\s+(.+)$", re.I)
_RE_CLAIM = re.compile(r"^revolut for\s+(.+?)(?:\s+claim)?$", re.I)
_RE_EXCHANGE = re.compile(r"^exchanged to\s+([A-Za-z]{3})\b", re.I)
_RE_POCKET = re.compile(r"^To ([A-Z]{3})(?:\s+(.+))?$")
_RE_CARD_TOPUP = re.compile(r"\b(?:top-?up|payment) by \*(\d{4})\b", re.I)
_RE_CASH = re.compile(r"^cash at\s+(.+)$", re.I)
_RE_AVOIR = re.compile(r"\bavoir\b.*\b(?:carte|cb)\b|\b(?:carte|cb)\b.*\bavoir\b|\bremboursement (?:carte|cb)\b", re.I)
# Boursobank, sobre el texto ya normalizado (minúsculas, sin acentos ni signos):
_RE_FROM_SAVINGS = re.compile(r"^(?:vir )?virement depuis (?:livret|lep)\b")     # dinero que vuelve de una libreta
_TO_SAVINGS_TEXTS = ("vir virement depuis boursobank", "virement depuis boursobank")   # sale sin decir a quién
_RE_SETTLEMENT = re.compile(r"^releve differe carte\b")                          # liquidación mensual de la tarjeta


def _name_tokens(name: Any) -> list[str]:
    return [w for w in _words(name).split() if w not in PARTY_TITLES]


class Holder(frozenset):
    """Las palabras del nombre de un titular (conjunto) más `order`: en el orden en que las da el banco."""
    order: tuple = ()


def holder_names(con=None) -> list[frozenset]:
    """Nombres del titular tal como los dan los bancos (`bank_accounts.name`), cada uno como
    conjunto de palabras (`Holder`, que recuerda su orden). Se descartan los que son el nombre
    de un producto («Compte bancaire», «Livret A»): solo sirve un nombre de persona de dos
    palabras o más."""
    def read(c) -> list:
        return [r["name"] for r in c.execute("SELECT name FROM bank_accounts WHERE name != ''")]
    if con is not None:
        names = read(con)
    else:
        with db.connect() as own:
            names = read(own)
    out = []
    for name in names:
        tokens = _name_tokens(name)
        if len(tokens) < 2 or any(t in ACCOUNT_WORDS or any(ch.isdigit() for ch in t) for t in tokens):
            continue
        if frozenset(tokens) not in out:
            holder = Holder(tokens)
            holder.order = tuple(tokens)
            out.append(holder)
    return out


def _is_holder(tokens: set, holder) -> bool:
    """¿Estas palabras nombran a ESTE titular? Todas tienen que ser suyas. Si no están todas las
    del titular, tienen que ser las primeras tal como las escribe su banco («Ana García» de
    «Ana García López»): unos apellidos sueltos («García López») los comparte la familia y no
    bastan. Un titular dado sin orden (un conjunto cualquiera) no puede comprobar eso último."""
    if not tokens <= holder:
        return False
    order = getattr(holder, "order", None)
    if not order or len(tokens) == len(holder):
        return True
    if any(len(t) == 1 for t in order):
        # «GARCIA LOPEZ A»: el banco escribe los apellidos y solo la inicial del nombre. El
        # principio de ESE nombre son apellidos sueltos (los de toda la familia): no bastan.
        return False
    return tokens == set(order[:len(tokens)])


def is_self(name: Any, holders: list) -> bool:
    """¿Ese nombre es el del propio dueño? Sí cuando tiene dos palabras o más y TODAS están en
    el nombre de un titular (da igual el orden, las mayúsculas o un «M»/«Madame» delante; la
    última palabra puede venir cortada por el banco). Un familiar comparte apellidos pero no
    el nombre de pila: no pasa, tampoco cuando el banco lo da solo con los apellidos
    (`_is_holder`: un nombre incompleto tiene que empezar como el del titular)."""
    tokens = _name_tokens(name)
    if len(tokens) < 2:
        return False
    for h in holders:
        if _is_holder(set(tokens), h):
            return True
        last = tokens[-1]
        if len(tokens) >= 3 and set(tokens[:-1]) <= h and len(last) >= 2:
            if any(w.startswith(last) and _is_holder(set(tokens[:-1]) | {w}, h) for w in h - set(tokens[:-1])):
                return True
    return False


TRANSFER_WORDS = {"virement", "vir", "virt", "sepa", "inst", "instantane", "de", "du", "depuis", "vers", "pour",
                  "from", "to", "payment", "transfer", "transferencia", "recu", "emis"}


def _only_owner(line: Any, holders: list) -> bool:
    """¿La línea solo dice el nombre del dueño, con o sin palabras de transferencia alrededor
    («VIREMENT DE GARCIA ANA»)? Esa línea no sirve de descripción."""
    names = [t for t in _name_tokens(line) if t not in TRANSFER_WORDS]
    return bool(names) and is_self(" ".join(names), holders)


def _owner_like(token: str, holders: list) -> bool:
    """Trozo del nombre del dueño dentro de un texto de comercio («Klar*jgarcia Lope»)."""
    for h in holders:
        if token in h:
            return True
        if len(token) >= 5 and (any(w.startswith(token) for w in h) or token[1:] in h):
            return True
    return False


def _merchant_name(text: str, holders: list) -> str:
    """Nombre de comercio para enseñar: sin el nombre del dueño detrás de un «*» y con los
    alias conocidos («Klar» -> «Klarna»)."""
    text = _clean(text, MAX_DESCRIPTION)
    if "*" in text:
        head, tail = text.split("*", 1)
        tokens = _words(tail).split()
        if head.strip() and tokens and all(_owner_like(t, holders) for t in tokens):
            text = head.strip()
    return MERCHANT_ALIASES.get(db.norm_text(text).strip(), text)


def guard_target(target: str | None, account_key: str) -> str | None:
    """Una cuenta propia nombrada en el texto solo vale si ese camino existe: a Revolut se le
    envía dinero desde la cuenta corriente, y los livrets solo se mueven con Boursobank."""
    if not target or target == account_key:
        return None
    if target == "revolut" and account_key != "boursobank":
        return None
    if target in ("lep", "livret_a") and account_key not in GROUPS["boursobank"]:
        return None
    return target


def own_target(text: Any, account_key: str) -> str | None:
    """En un movimiento entre cuentas del propio dueño: la OTRA cuenta de Hucha, si el texto
    nombra exactamente una («Virement depuis BoursoBank»). None si no nombra ninguna (o dos)."""
    hits = {k for k in ("boursobank", "revolut", "lep", "livret_a")
            if k != account_key and names_account(text, k)}
    hits = {k for k in hits if guard_target(k, account_key)}
    return hits.pop() if len(hits) == 1 else None


def classify(debit: bool, party: Any, raw: Any, code: Any, account_key: str,
             holders: list | None = None, fallback: str = "", savings: str = "lep") -> dict:
    """Qué es un movimiento del banco para Hucha.

    Entrada: `debit` (sale dinero), `party` (nombre de la otra parte según el banco), `raw`
    (líneas del texto unidas con ' | '), `code` (tipo de operación), la cuenta de Hucha y los
    nombres del titular (`holder_names`). Devuelve:
      kind         'gasto' | 'ingreso' | 'reembolso' | 'traspaso'
      description  lo que se enseña (nunca el nombre del dueño si hay otro texto)
      own          None, o OWN_OUT / OWN_IN: es dinero del dueño que va a / viene de otra cuenta suya
      target       cuenta propia que el texto nombra con claridad (ya filtrada con guard_target), o None
      category     categoría por defecto si ninguna regla del dueño dice otra cosa, o None
      rule         nombre de la regla aplicada (para los recuentos)

    Reglas, por orden:
      1. reembolso: una ENTRADA que el banco marca como devolución de tarjeta, contracargo,
         devolución de comisión o abono en tarjeta, o cuyo texto es «Refund from <comercio>».
      1b. Boursobank y la libreta de ahorro del dueño, que el banco no enseña (`savings`: la
         libreta cuando el texto no dice cuál, ajuste `bank_savings_default`):
         de_libreta: ENTRADA «VIR Virement depuis LIVRET D'EPARGNE…» -> traspaso desde la libreta
         («POPULAIRE» o «LEP» = LEP; «LIVRET A» = Livret A; si no lo dice, `savings`);
         a_libreta: SALIDA cuyo texto es solo «VIR Virement depuis BoursoBank», sin nombre de
         nadie -> traspaso a `savings`. Con un nombre («VIR INST <alguien> | Virement depuis
         BoursoBank») NO es esta regla: es un envío a una persona o al otro banco del dueño;
         liquidacion: «Relevé différé Carte …» = el cargo mensual de la tarjeta de débito
         diferido: sigue siendo gasto, con una descripción clara (si llega en positivo, reembolso).
      2. cambio: «Exchanged to XXX» (EXCHANGE): dinero que pasa a otro bolsillo de moneda.
      3. bolsillo (Revolut): «To EUR <bolsillo>» sin otra parte: entre bolsillos del dueño.
      4. recarga: entrada «Top-Up by *1234»: recarga desde una tarjeta del dueño.
      5. propio: la otra parte es el propio dueño: traspaso (con la otra cuenta si se nombra).
      6. plataforma: entrada de Spliiit o Sharesub: la parte de los demás de una suscripción
         compartida -> reembolso de suscripciones.
      7. cajero: retirada de efectivo -> gasto (otros).
      8. comision: comisión o cuota del banco -> gasto (suscripciones si es la cuota del plan).
      9. lo demás: salida -> gasto, entrada -> ingreso. Una transferencia a una persona es un
         gasto (otros por defecto). Si el texto nombra otra cuenta propia, `target` lo dice.
    """
    holders = holders or []
    party = _clean(party, MAX_DESCRIPTION)
    lines = [x for x in (_clean(part, 200) for part in str(raw or "").split(" | ")) if x]
    first = lines[0] if lines else ""
    codes = set(re.findall(r"[A-Z][A-Z_]+", str(code or "").upper()))
    card = any(c.startswith("CARD") or c == "ATM" for c in codes)
    text = " ".join([party, *lines]).strip()
    norm = db.norm_text(text)

    def pocket(line: str):
        m = _RE_POCKET.match(line)
        return m if m and m.group(1) in CURRENCIES else None

    said, free = "", []            # la otra parte según el texto («To Ana») y las líneas que no la nombran
    own_line = False               # una línea que es solo el nombre del dueño
    for line in lines:
        m = None if card or pocket(line) else _RE_PARTY_LINE.match(line)
        if m:
            said = _clean(m.group(1), MAX_DESCRIPTION)
        elif _only_owner(line, holders):
            own_line = True
        else:
            free.append(line)
    self_party = is_self(party, holders) or is_self(said, holders) or (own_line and not party and not said and not card)
    other = party if party and not is_self(party, holders) else (said if said and not is_self(said, holders) else "")
    default = other or (free[0] if free else "") or fallback

    def result(kind: str, description: str, rule: str, own: str | None = None, target: str | None = None,
               category: str | None = None) -> dict:
        return {"kind": kind, "description": _clean(description, MAX_DESCRIPTION) or GENERIC_DESCRIPTION,
                "rule": rule, "own": own, "target": guard_target(target, account_key), "category": category}

    way = OWN_OUT if debit else OWN_IN
    # 1. Devolución de una compra o de una comisión
    if not debit:
        m = _RE_REFUND_LINE.match(first)
        if codes & REFUND_CODES or m or _RE_AVOIR.search(text):
            merchant = m.group(1) if m else ""
            claim = _RE_CLAIM.match(merchant)
            if claim:
                merchant = claim.group(1)
            return result("reembolso", _merchant_name(merchant or default, holders) or "Reembolso", "reembolso")
    # 1b. Boursobank: la libreta de ahorro (que el banco no enseña) y la tarjeta de débito diferido
    head = _words(first).strip()
    if account_key == "boursobank" and not card:
        saving = savings if savings in SAVINGS_KEYS else "lep"
        if not debit and _RE_FROM_SAVINGS.match(head):
            which = named_target(text, False) or saving
            return result("traspaso", f"Sacado del {ACCOUNT_NAMES[which]}", "de_libreta", own=way, target=which)
        if debit and not party and not said and len(lines) == 1 and head in _TO_SAVINGS_TEXTS:
            return result("traspaso", f"Guardado en el {ACCOUNT_NAMES[saving]}", "a_libreta", own=way, target=saving)
        if _RE_SETTLEMENT.match(head):
            # En positivo (un mes con más devoluciones que compras) es dinero devuelto de
            # compras con la tarjeta: reembolso, que resta del gasto como cualquier otro, no ingreso.
            return result("gasto" if debit else "reembolso", SETTLEMENT_DESCRIPTION if debit else SETTLEMENT_CREDIT,
                          "liquidacion")
    # 2. Cambio de moneda: sale de (o entra en) los euros hacia otro bolsillo del dueño
    m = _RE_EXCHANGE.match(first)
    if "EXCHANGE" in codes or m:
        return result("traspaso", f"Cambio a {m.group(1).upper()}" if m else (default or "Cambio de moneda"),
                      "cambio", own=way)
    # 3. Bolsillos y otras cuentas del dueño dentro de Revolut («To EUR Ahorro»)
    m = pocket(first) if account_key == "revolut" and len(lines) == 1 and not card else None
    if m and (not party or db.norm_text(party) == db.norm_text(first)):
        name = _clean(m.group(2), 30)
        readable = bool(name) and ":" not in name and sum(ch.isdigit() for ch in name) < 3
        if not debit:
            return result("traspaso", "Traído de otro bolsillo de Revolut", "bolsillo", own=way)
        return result("traspaso", f"Movido a «{name}» (Revolut)" if readable else "Movido a otro bolsillo de Revolut",
                      "bolsillo", own=way)
    # 4. Recarga desde una tarjeta del dueño
    m = _RE_CARD_TOPUP.search(text)
    if not debit and m:
        via = " con Apple Pay" if "apple pay" in norm else (" con Google Pay" if "google pay" in norm else "")
        return result("traspaso", f"Recarga{via} desde tu tarjeta *{m.group(1)}", "recarga", own=way)
    # 5. La otra parte es el propio dueño
    if self_party:
        said_by_bank = next((x for x in free if not names_account(x, account_key)), "")
        return result("traspaso", said_by_bank or ("A otra cuenta tuya" if debit else "De otra cuenta tuya"),
                      "propio", own=way, target=own_target(text, account_key))
    # 6. Suscripciones compartidas: lo que pagan los demás
    if not debit:
        words = _words(text)
        for word, label in SHARING_PLATFORMS.items():
            if f" {word}" in words:
                return result("reembolso", label, "plataforma", category="suscripciones")
    # 7. Efectivo
    m = _RE_CASH.match(first)
    if debit and ("ATM" in codes or m):
        place = _clean(m.group(1), 40) if m else ""
        if m:
            named = bool(place) and not place.replace(" ", "").isdigit()
            return result("gasto", "Efectivo en cajero" + (f" · {place}" if named else ""), "cajero", category="otros")
        return result("gasto", default or "Efectivo en cajero", "cajero", category="otros")
    # 8. Comisiones y cuotas del banco
    if debit and codes & FEE_CODES:
        return result("gasto", default, "comision",
                      category="suscripciones" if "plan fee" in norm else "otros")
    # 9. Lo demás
    description = default
    if not debit and party and _words(party).strip() in PROCESSORS and free:
        payer = re.sub(r"[\s\-_#]*\d[\d\s\-_#]*$", "", free[0]).strip()
        if sum(ch.isalpha() for ch in payer) >= 3:
            description = payer
    transfer = "TRANSFER" in codes
    return result("gasto" if debit else "ingreso", description, "transferencia" if transfer else "normal",
                  target=named_target(text, debit), category="otros" if debit and transfer else None)


def auto_mark(kind: str, description: str) -> str:
    """Valor de `transactions.bank_auto`: lo que la importación dejó puesto en la fila."""
    return f"{kind}|{description}"


def assign_ids(rows: list[dict], ident16: str) -> None:
    """Pone `ext` a cada fila ya leída de UNA cuenta (en el orden en que llegó)."""
    counts: dict[str, int] = {}
    for row in rows:
        digest = hashlib.sha256("|".join([
            row.get("booked") or row["date"], str(row["cents"]), "D" if row["debit"] else "C",
            db.norm_text(row["name"]), db.norm_text(row["raw"])]).encode("utf-8")).hexdigest()[:24]
        if row["pending"]:
            base = f"ebp:{ident16}:{digest}"
        elif row["ref"]:
            ref = row["ref"] if len(row["ref"]) <= 100 else hashlib.sha256(row["ref"].encode("utf-8")).hexdigest()
            base = f"eb:{ident16}:{ref}"
        else:
            base = f"eb:{ident16}:h:{digest}"
        counts[base] = counts.get(base, 0) + 1
        row["ext"] = base if counts[base] == 1 else f"{base}#{counts[base]}"


def pick_balance(balances: list[dict]) -> tuple[int | None, str]:
    """(céntimos, tipo) del saldo que se usa: ITAV, XPCD, CLAV, ITBD, CLBD y, si no, el primero. Solo euros."""
    usable = []
    for b in balances:
        amount = b.get("balance_amount") if isinstance(b.get("balance_amount"), dict) else {}
        if str(amount.get("currency") or "EUR").strip().upper() != "EUR":
            continue
        cents = to_cents(amount.get("amount"))
        if cents is not None:
            usable.append((str(b.get("balance_type") or "").strip().upper(), cents))
    for wanted in BALANCE_PREFERENCE:
        for kind, cents in usable:
            if kind == wanted:
                return cents, kind
    return (usable[0][1], usable[0][0]) if usable else (None, "")


# ───────────────────────── importación ─────────────────────────

def _latest_imported(con, ident16: str, account_key: str | None = None) -> date | None:
    """Día del último movimiento asentado que se importó de esa cuenta del banco. Con
    `account_key` solo cuentan las filas de ESA cuenta de Hucha (como cuenta o como la otra
    punta de un traspaso): dos bancos del mismo titular pueden compartir los 16 caracteres del
    id, y sin esto el banco que lleva días sin sincronizar heredaría la fecha del otro y dejaría
    de pedir los días que le faltan."""
    prefix = f"eb:{ident16}:"
    sql, args = "SELECT MAX(date) FROM transactions WHERE pending = 0 AND substr(external_id, 1, ?) = ?", \
        [len(prefix), prefix]
    if account_key:
        sql += (" AND (account_id = (SELECT id FROM accounts WHERE key = ?)"
                " OR counterpart_account_id = (SELECT id FROM accounts WHERE key = ?))")
        args += [account_key, account_key]
    row = con.execute(sql, args).fetchone()
    try:
        return date.fromisoformat(row[0]) if row and row[0] else None
    except ValueError:
        return None


def _fetch_account(bank_row: dict, conn: dict, first: bool, psu: dict | None, today: date,
                   balances: list | None = None) -> dict:
    """Pide saldos y movimientos de una cuenta. Sin base de datos de por medio (salvo leer la última fecha).
    `balances`: los saldos, si ya se han pedido en esta sincronización (no se piden dos veces)."""
    uid = bank_row["uid"]
    if balances is None:
        balances = banking.get_balances(uid, psu)
    latest = None
    if not first:
        with db.connect() as con:
            latest = _latest_imported(con, hash16(bank_row["identification_hash"]), bank_row.get("hucha_account"))
        if latest is None:
            last = parse_dt(conn.get("last_sync"))
            latest = last.astimezone().date() if last else None
    if first or latest is None:
        params = {"date_from": (today - timedelta(days=HISTORY_DAYS)).isoformat(), "strategy": "longest"}
        raw, complete = banking.get_transactions(uid, psu_headers=psu, **params)
        full = True
    else:
        full = False
        start = max(min(latest, today) - timedelta(days=OVERLAP_DAYS), today - timedelta(days=HISTORY_DAYS))
        params = {"date_from": start.isoformat(), "date_to": today.isoformat(), "strategy": "default"}
        try:
            raw, complete = banking.get_transactions(uid, psu_headers=psu, **params)
        except BankError as exc:
            if exc.code != "WRONG_TRANSACTIONS_PERIOD":
                raise
            params["date_from"] = (today - timedelta(days=FALLBACK_DAYS)).isoformat()
            raw, complete = banking.get_transactions(uid, psu_headers=psu, **params)
    fetch = banking.last_fetch()
    rows, skipped, statuses = [], {k: 0 for k in SKIP_REASONS}, {}
    for item in raw:
        row, why = parse_row(item, today)
        if row is None:
            skipped[why] += 1
            if why == "estado":                      # el nombre del estado, para decirlo en el informe
                name = re.sub(r"[^A-Z0-9_]", "", str(item.get("status") or "").upper())[:12] or "?"
                statuses[name] = statuses.get(name, 0) + 1
        else:
            rows.append(row)
    assign_ids(rows, hash16(bank_row["identification_hash"]))
    return {"bank": bank_row, "balances": balances, "rows": rows, "skipped": skipped, "statuses": statuses,
            "complete": complete, "params": params, "full": full,
            "pages": fetch.get("pages"), "stop": fetch.get("stop")}


def _known(con, ext: str) -> bool:
    return bool(con.execute(
        "SELECT EXISTS(SELECT 1 FROM transactions WHERE external_id = ?)"
        " OR EXISTS(SELECT 1 FROM bank_ignored WHERE external_id = ?)", (ext, ext)).fetchone()[0])


def _ignore(con, ext: str, reason: str) -> None:
    con.execute("INSERT OR IGNORE INTO bank_ignored (external_id, reason) VALUES (?, ?)", (ext, reason))


def _closest(rows: list, day: str):
    target = date.fromisoformat(day)
    return min(rows, key=lambda r: (abs((date.fromisoformat(r["date"]) - target).days), r["id"]))


def _window(row: dict) -> tuple[str, str]:
    """Días entre los que se busca la pareja de una fila del banco: 3 antes y 3 después. Si el
    día de la fila es el de valor, el margen cubre también el del apunte: quien la apuntó a mano
    o la otra mitad de un traspaso pueden llevar cualquiera de los dos."""
    days = [date.fromisoformat(row["date"]), date.fromisoformat(row.get("booked") or row["date"])]
    return ((min(days) - timedelta(days=PAIR_DAYS)).isoformat(),
            (max(days) + timedelta(days=PAIR_DAYS)).isoformat())


def _other_half(con, row: dict, acc_id: int, accounts: list[int], holders: list, keys: dict[int, str],
                same_owner: bool) -> Any:
    """La otra mitad, ya importada desde OTRO banco como traspaso «sin contrapartida», del
    movimiento propio `row`: mismo importe, sentido contrario, a 3 días como mucho y en una
    de `accounts`. Con `same_owner` (ninguna de las dos mitades nombra la otra cuenta) solo
    vale una mitad que también fuera «de mí para mí»: no un bolsillo, un cambio ni una recarga."""
    if not accounts:
        return None
    lo, hi = _window(row)
    found = con.execute(
        "SELECT id, account_id, amount_cents, raw_description, bank_code, bank_party FROM transactions"
        " WHERE kind = 'traspaso' AND pending = 0 AND is_demo = 0 AND counterpart_account_id IS NULL"
        f" AND account_id IN ({','.join('?' * len(accounts))}) AND amount_cents = ? AND external_id LIKE 'eb:%'"
        " AND IFNULL(bank_auto, '') NOT IN ('manual', 'enlazado') AND IFNULL(balance_applied, 0) = 0"
        " AND date BETWEEN ? AND ? ORDER BY ABS(julianday(date) - julianday(?)), id",
        (*accounts, row["cents"] if row["debit"] else -row["cents"], lo, hi, row["date"])).fetchall()
    for half in found:
        if not same_owner:
            return half
        cls = classify(half["amount_cents"] < 0, half["bank_party"], half["raw_description"], half["bank_code"],
                       keys.get(half["account_id"], ""), holders)
        if cls["rule"] == "propio" and not cls["target"]:
            return half
    return None


def _adopt(con, row: dict, acc_id: int, ident16: str, halves: dict | None = None) -> bool:
    """¿Estaba ya apuntado a mano? Si hay un movimiento del dueño en la misma cuenta, con el
    mismo importe y a 3 días como mucho, el del banco se enlaza con él en vez de duplicarlo.
    Vale lo mismo para lo apuntado con el formulario (`external_id` 'manual:<token>') que para
    lo que guardó el asistente (sin `external_id`). La usa también la importación de Swile.

    `halves` (solo en movimientos entre cuentas del dueño): dónde buscar la otra mitad si el
    otro banco ya la importó como traspaso «sin contrapartida» porque allí no se sabía de
    dónde venía o adónde iba el dinero. Se completa esa fila con esta cuenta, sin duplicar."""
    own = f"eb:{ident16}:"
    half = _other_half(con, row, acc_id, **halves) if halves else None
    if half is not None:
        if row["debit"]:               # allí constaba como «entra de fuera»: ahora se sabe que sale de aquí
            con.execute("UPDATE transactions SET account_id = ?, counterpart_account_id = ?, amount_cents = ?,"
                        " description = ?, bank_auto = 'enlazado' WHERE id = ?",
                        (acc_id, half["account_id"], -row["cents"], row["description"], half["id"]))
        else:                          # allí constaba como «sale hacia fuera»: ahora se sabe que llega aquí
            con.execute("UPDATE transactions SET counterpart_account_id = ?, bank_auto = 'enlazado' WHERE id = ?",
                        (acc_id, half["id"]))
        _ignore(con, row["ext"], f"{'debito' if row['debit'] else 'credito'}:{half['id']}")
        return True
    lo, hi = _window(row)
    base = ("SELECT t.id, t.date, t.kind, t.external_id FROM transactions t WHERE t.is_demo = 0 AND t.pending = 0"
            " AND t.date BETWEEN ? AND ? AND (t.external_id IS NULL OR substr(t.external_id, 1, ?) != ?)"
            " AND NOT EXISTS (SELECT 1 FROM bank_ignored i WHERE i.reason = ? || t.id) AND ")
    if row["debit"]:
        tag = "debito:"
        found = con.execute(
            base + "t.account_id = ? AND t.amount_cents = ? AND"
            " ((t.kind = 'gasto' AND (t.external_id IS NULL OR t.external_id LIKE 'manual:%'))"
            "  OR t.kind = 'traspaso')",
            (lo, hi, len(own), own, tag, acc_id, -row["cents"])).fetchall()
    else:
        tag = "credito:"
        found = con.execute(
            base + "((t.account_id = ? AND t.amount_cents = ? AND t.kind IN ('ingreso','reembolso')"
            "   AND (t.external_id IS NULL OR t.external_id LIKE 'reembolso:%' OR t.external_id LIKE 'manual:%'))"
            " OR (t.kind = 'traspaso' AND t.counterpart_account_id = ? AND t.amount_cents = ?))",
            (lo, hi, len(own), own, tag, acc_id, row["cents"], acc_id, -row["cents"])).fetchall()
    if not found:
        return False
    match = _closest(found, row["date"])
    # Apuntado a mano: sin id (lo creó el asistente o una importación antigua) o con el
    # 'manual:<token>' que pone el formulario de Hucha. Las dos formas son la misma cosa.
    by_hand = match["external_id"] is None or str(match["external_id"]).startswith("manual:")
    direct = by_hand and (row["debit"] or match["kind"] != "traspaso")
    if direct:
        # `bank_auto = 'manual'`: la fila es del dueño; la reclasificación no la toca nunca.
        con.execute("UPDATE transactions SET external_id = ?, raw_description = IFNULL(raw_description, ?),"
                    " bank_code = IFNULL(bank_code, ?), bank_party = ?, bank_auto = 'manual' WHERE id = ?",
                    (row["ext"], row["raw"] or None, row.get("code") or None, row.get("name") or None,
                     match["id"]))
    else:
        _ignore(con, row["ext"], f"{tag}{match['id']}")
    return True


def _manual_reference(con, target_key: str, conn: dict) -> date:
    """Día a partir del cual un traspaso hacia una cuenta llevada a mano debe mover su saldo:
    el saldo que hay ya incluye todo lo anterior a cuando se puso a mano o se conectó el banco."""
    days = []
    row = con.execute("SELECT value FROM settings WHERE key = ?", (MANUAL_BALANCE_KEY.format(target_key),)).fetchone()
    manual = parse_dt(row["value"]) if row else None
    if manual:
        days.append(manual.astimezone().date())
    created = _sqlite_utc(conn.get("created_at"))
    if created:
        days.append(created.astimezone().date())
    return max(days) if days else _today()


def _insert(con, acc_id: int, row: dict, kind: str = "", counterpart: int | None = None,
            applied: int = 0, incoming: bool = False, auto_kind: str = "") -> int:
    """Guarda una fila del banco SIN tocar saldos. `applied` va a `balance_applied` (ver cabecera).
    `incoming`: traspaso sin contrapartida que ENTRA (importe positivo). `auto_kind`: el tipo
    que tendrá la fila al acabar la importación, si aún no es el suyo (va a `bank_auto`)."""
    kind = kind or ("gasto" if row["debit"] else "ingreso")
    positive = kind in ("ingreso", "reembolso") or (kind == "traspaso" and incoming)
    amount = row["cents"] if positive else -row["cents"]
    return con.execute(
        "INSERT INTO transactions (account_id, date, description, amount_cents, kind, counterpart_account_id,"
        " external_id, is_demo, raw_description, pending, balance_applied, bank_code, bank_party, bank_auto,"
        " bank_mcc, bank_date) VALUES (?,?,?,?,?,?,?,0,?,?,?,?,?,?,?,?)",
        (acc_id, row["date"], row["description"], amount, kind, counterpart, row["ext"],
         row["raw"] or None, 1 if row["pending"] else 0, applied,
         row.get("code") or None, row.get("name") or None,
         auto_mark(auto_kind or kind, row["description"]), row.get("mcc"), row["date"])).lastrowid


def _classify_row(row: dict, account_key: str, holders: list, savings: str = "lep",
                  rules: dict | None = None) -> dict:
    """Clasifica una fila recién leída del banco y le pone la descripción que se va a guardar.
    `rules`: lo que el dueño ha decidido para los movimientos de una otra parte (`party_rules`)."""
    cls = classify(row["debit"], row.get("name"), row.get("raw"), row.get("code"), account_key, holders,
                   row.get("fallback") or "", savings)
    if rules:
        label, party = party_of(row.get("name"), row.get("raw"), row.get("code"))
        _apply_party_rule(cls, rules.get((party, 1 if row["debit"] else 0)), row["debit"], account_key, label)
    row["description"] = cls["description"]
    if cls["target"] or cls["own"]:
        # Dinero del dueño entre sus cuentas: se queda con el día del apunte, como siempre. Las
        # dos mitades de un traspaso se casan por fechas y el saldo de una cuenta llevada a mano
        # se decide por ese día; el día de valor es para lo que llega de fuera (reembolsos, ingresos).
        row["date"] = row.get("booked") or row["date"]
    return cls


def _fix_known(con, row: dict, key: str, holders: list, fix_dates: bool) -> bool:
    """Una fila del banco que YA estaba importada y el banco vuelve a dar. Lo único que se le
    puede corregir es el día, y solo si es dinero que llegó (ingreso o reembolso) guardado con
    el día del apunte cuando el banco dice que entró después (día de valor). ¿Y si el dueño le
    cambió la fecha a mano? `bank_date` es el día que la importación guardó la última vez: si
    la fecha de la fila ya no es esa, la cambió el dueño y no se toca (tampoco si la devolvió
    al día del apunte después de una corrección). En las filas anteriores a esa columna
    (`bank_date` NULL) vale lo que ponía la regla antigua, el día del apunte (`booked`).
    Tampoco se tocan las filas que son del dueño (apuntadas a mano y enlazadas), los
    traspasos, ni las que movieron o esperan mover un saldo llevado a mano.
    De paso apunta el tipo de comercio (`bank_mcc`) si faltaba. True si ha cambiado el día."""
    if row.get("mcc"):
        con.execute("UPDATE transactions SET bank_mcc = ? WHERE external_id = ? AND bank_mcc IS NULL",
                    (row["mcc"], row["ext"]))
    booked = row.get("booked") or row["date"]
    if not fix_dates or row["debit"] or row["pending"] or row["date"] == booked:
        return False
    cls = classify(False, row.get("name"), row.get("raw"), row.get("code"), key, holders, row.get("fallback") or "")
    if cls["target"] or cls["own"]:
        return False
    return con.execute(
        "UPDATE transactions SET date = ?, bank_date = ? WHERE external_id = ? AND date = IFNULL(bank_date, ?)"
        " AND date != ? AND pending = 0 AND is_demo = 0"
        " AND kind IN ('ingreso', 'reembolso') AND amount_cents > 0 AND counterpart_account_id IS NULL"
        " AND IFNULL(bank_auto, '') NOT IN ('manual', 'enlazado') AND IFNULL(balance_applied, 0) = 0",
        (row["date"], row["date"], row["ext"], booked, row["date"])).rowcount > 0


def _apply_account(con, fetched: dict, conn: dict, ids: dict[str, int], fed: set[str], stats: dict,
                   named: list[tuple[int, str, bool]], holders: list | None = None,
                   fix_dates: bool = True) -> None:
    holders = holders or []
    savings, rules = savings_default(con), party_rules(con)
    bank = fetched["bank"]
    key = bank["hucha_account"]
    acc_id = ids[key]
    ident16 = hash16(bank["identification_hash"])
    pending_prefix = f"ebp:{ident16}:"
    con.execute("DELETE FROM transactions WHERE pending = 1 AND substr(external_id, 1, ?) = ? AND account_id = ?",
                (len(pending_prefix), pending_prefix, acc_id))      # solo los de esta cuenta (ver _release_account)
    booked = sorted((r for r in fetched["rows"] if not r["pending"]), key=lambda r: r["date"])
    for row in booked:
        if stats["earliest"] is None or row["date"] < stats["earliest"]:
            stats["earliest"] = row["date"]
        if _known(con, row["ext"]):
            stats["known"] += 1
            if _fix_known(con, row, key, holders, fix_dates):
                stats["dates_fixed"] = stats.get("dates_fixed", 0) + 1
            continue
        cls = _classify_row(row, key, holders, savings, rules)
        target = cls["target"]             # otra cuenta propia nombrada (ya filtrada: guard_target)
        halves = None
        if target in fed:
            halves = {"accounts": [ids[target]], "same_owner": False}
        elif not target and cls["rule"] == "propio":
            # «De mí para mí» sin decir a qué cuenta: la otra mitad puede estar en otro banco conectado.
            halves = {"accounts": [ids[k] for k in fed if guard_target(k, key) or guard_target(key, k)],
                      "same_owner": True}
        if halves:
            halves.update(holders=holders, keys={v: k for k, v in ids.items()})
        if _adopt(con, row, acc_id, ident16, halves):
            stats["adopted"] += 1
            continue
        if target and target not in fed:
            # La otra cuenta se lleva a mano: el traspaso se reconoce por el nombre y solo se
            # mueve SU saldo (el de esta cuenta lo fija el banco). Una sola vez: al insertar.
            # Posterior a cuando se puso ese saldo (o se conectó el banco): se suma. Anterior:
            # el saldo ya lo incluía. Del mismo día: no se puede saber; queda por decidir y se
            # le pregunta al dueño (pending_reviews / resolve_review).
            moved, reference = date.fromisoformat(row["date"]), _manual_reference(con, target, conn)
            decision = 1 if moved > reference else (-1 if moved == reference else 0)
            if row["debit"]:
                _insert(con, acc_id, row, "traspaso", ids[target], applied=2 * decision)
                delta = row["cents"]
            else:
                _insert(con, ids[target], row, "traspaso", acc_id, applied=decision)
                delta = -row["cents"]
            if decision == 1:
                con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
                            (delta, ids[target]))
                stats["manual_adjusted"] += 1
            elif decision == -1:
                stats["review"] += 1
            stats["transfers"] += 1
            stats["new"] += 1
            continue
        if cls["own"] and not target:
            # Dinero del dueño que va a (o viene de) una cuenta o bolsillo que Hucha no lleva:
            # traspaso sin contrapartida. No es gasto ni ingreso y no mueve ningún saldo.
            _insert(con, acc_id, row, "traspaso", incoming=cls["own"] == OWN_IN)
            stats["transfers"] += 1
            stats["own"] += 1
            stats["new"] += 1
            continue
        if target:
            # Nombra otra cuenta propia que también alimenta el banco: pasará a traspaso al
            # acabar (_pair_transfers / _convert_named), cuando se sepa si la otra mitad ya llegó.
            tx_id = _insert(con, acc_id, row, auto_kind="traspaso")
            named.append((tx_id, target, row["debit"]))
        else:
            _insert(con, acc_id, row, cls["kind"])
            if cls["kind"] == "reembolso":
                stats["refunds"] += 1
        stats["new"] += 1
    for row in (r for r in fetched["rows"] if r["pending"]):
        if _known(con, row["ext"]):
            continue
        cls = _classify_row(row, key, holders, savings, rules)
        # Un pendiente es solo informativo: nunca un traspaso (no hay nada que casar todavía).
        _insert(con, acc_id, row, cls["kind"] if cls["kind"] != "traspaso" else "")
        stats["pending"] += 1
    # Orden dentro del día: el banco da la lista de lo más reciente a lo más antiguo. Se apunta
    # la posición de cada fila (mayor = más reciente) también en las ya conocidas, para que
    # todo un día quede ordenado con la misma lista (repo.list_transactions ordena por ella).
    total = len(fetched["rows"])
    con.executemany("UPDATE transactions SET day_order = ? WHERE external_id = ?",
                    [(total - i, r["ext"]) for i, r in enumerate(fetched["rows"]) if r.get("ext")])


def _pair_transfers(con, ids: dict[str, int], fed: set[str]) -> int:
    """Casa las dos mitades de un traspaso entre cuentas alimentadas por el banco: una salida en
    una y una entrada del mismo importe en otra, a 3 días como mucho (la más cercana primero,
    cada fila una sola vez), y SOLO con una prueba más: el texto de una de las dos nombra la
    cuenta de la otra («REVOLUT**1234», «VIR VERS LEP»…), o las dos llevan el mismo nombre de
    la otra parte (el del dueño: sale de él y le llega de él). Coincidir en importe y fechas no basta: una compra de
    40 € y una recarga de 40 € no son el mismo dinero. La salida pasa a ser el traspaso; la
    entrada se quita y su id queda en bank_ignored para que no vuelva."""
    fed_ids = {ids[k]: k for k in fed if k in ids}
    if len(fed_ids) < 2:
        return 0
    marks = ",".join("?" * len(fed_ids))
    rows = con.execute(
        "SELECT id, account_id, date, amount_cents, kind, external_id, description, raw_description, bank_party"
        " FROM transactions WHERE kind IN ('gasto','ingreso') AND pending = 0 AND is_demo = 0"
        " AND external_id LIKE 'eb:%' AND IFNULL(category_source, '') != 'manual'"
        f" AND account_id IN ({marks})", list(fed_ids)).fetchall()
    by_amount: dict[int, tuple[list, list]] = {}
    for r in rows:
        group = by_amount.setdefault(abs(r["amount_cents"]), ([], []))
        group[0 if r["kind"] == "gasto" else 1].append(r)
    candidates = []
    for debits, credits in by_amount.values():
        if not debits or not credits:
            continue
        for d in debits:
            d_day = date.fromisoformat(d["date"])
            d_text = f"{d['description']} {d['raw_description'] or ''}"
            d_hint = named_target(d_text, True)
            for c in credits:
                if c["account_id"] == d["account_id"]:
                    continue
                gap = abs((date.fromisoformat(c["date"]) - d_day).days)
                if gap > PAIR_DAYS:
                    continue
                if d_hint and d_hint != fed_ids[c["account_id"]]:
                    continue
                c_text = f"{c['description']} {c['raw_description'] or ''}"
                c_hint = named_target(c_text, False)
                if c_hint and c_hint != fed_ids[d["account_id"]]:
                    continue
                d_party, c_party = d["bank_party"] or d["description"], c["bank_party"] or c["description"]
                same_party = bool(d_party) and d_party != GENERIC_DESCRIPTION \
                    and db.norm_text(d_party) == db.norm_text(c_party)
                if not (same_party or names_account(d_text, fed_ids[c["account_id"]])
                        or names_account(c_text, fed_ids[d["account_id"]])):
                    continue               # sin esa prueba, coincidir en importe no lo hace un traspaso
                candidates.append((gap, d["date"], d["id"], c["id"], d, c))
    candidates.sort(key=lambda x: x[:4])
    used_d, used_c, paired = set(), set(), 0
    for _gap, _day, d_id, c_id, d, c in candidates:
        if d_id in used_d or c_id in used_c:
            continue
        used_d.add(d_id)
        used_c.add(c_id)
        con.execute("UPDATE transactions SET kind = 'traspaso', counterpart_account_id = ?, category_id = NULL,"
                    " category_source = NULL, bank_auto = ? WHERE id = ?",
                    (c["account_id"], auto_mark("traspaso", d["description"]), d_id))
        con.execute("DELETE FROM transactions WHERE id = ?", (c_id,))
        _ignore(con, c["external_id"], f"credito:{d_id}")
        paired += 1
    return paired


def _convert_named(con, named: list[tuple[int, str, bool]], ids: dict[str, int]) -> int:
    """Filas nuevas que nombran con claridad otra cuenta propia (también alimentada por el banco)
    y cuya otra mitad aún no ha llegado: pasan a traspaso ya; la otra mitad se enlazará al llegar."""
    done = 0
    for tx_id, target, debit in named:
        row = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if row is None or row["kind"] not in ("gasto", "ingreso"):
            continue
        mark = auto_mark("traspaso", row["description"])
        if debit:
            con.execute("UPDATE transactions SET kind = 'traspaso', counterpart_account_id = ?, bank_auto = ?"
                        " WHERE id = ?", (ids[target], mark, tx_id))
        else:
            con.execute("UPDATE transactions SET kind = 'traspaso', account_id = ?, counterpart_account_id = ?,"
                        " amount_cents = ?, bank_auto = ? WHERE id = ?",
                        (ids[target], row["account_id"], -abs(row["amount_cents"]), mark, tx_id))
        done += 1
    return done


def _empty_report(account_key: str, first: bool) -> dict:
    return {"account_key": account_key, "ok": False, "error": None, "error_code": None, "first": first,
            "when": _local_iso(_now()), "new": 0, "pending": 0, "transfers": 0, "adopted": 0, "known": 0,
            "skipped_currency": 0, "skipped_other": 0, "manual_adjusted": 0, "review": 0, "earliest": None,
            "history_from": None, "incomplete": False, "accounts": [], "categorizer": None,
            # Desde la versión con reglas de clasificación: reembolsos y movimientos propios
            # reconocidos, lo que no se ha importado motivo a motivo, y cómo acabó la descarga.
            "refunds": 0, "own": 0, "skipped": {k: 0 for k in SKIP_REASONS}, "skipped_statuses": {},
            "full": first, "pages": 0, "stop": None, "reclass": None,
            # Dinero que llegó y estaba apuntado con el día de la compra: cuántos se han pasado al
            # día en que entró. `redate`: esta vez se releyó todo el historial solo para eso.
            "dates_fixed": 0, "redate": False}


def _fail(account_key: str, report: dict, code: str, message: str, *, status: str | None = None,
          wait: timedelta | None = None) -> dict:
    report.update(ok=False, error=message, error_code=code)
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        sets, args = ["last_error = ?"], [message[:300]]
        if status:
            sets.append("status = ?")
            args.append(status)
        if wait is not None:
            sets.append("next_sync_after = ?")
            args.append(_iso(_now() + wait))
        con.execute(f"UPDATE bank_connections SET {', '.join(sets)} WHERE account_key = ?", (*args, account_key))
        if status == "caducada":
            _refresh_account_flags(con, account_key, "caducada")
    return report


def sync(account_key: str, *, first: bool = False, psu_headers: dict[str, str] | None = None,
         blocking: bool = True, full: bool = False, redate: bool = True) -> dict:
    """Importa saldos y movimientos de un banco conectado y devuelve el informe.

    `first=True`: primera descarga tras autorizar: TODO el historial (strategy=longest, dos
    años atrás). `full=True` pide lo mismo más adelante, cuando el dueño quiere repetirla
    porque la anterior quedó incompleta: lo ya importado se reconoce por su id y no se duplica.
    `psu_headers`: cabeceras Psu-* cuando el dueño está delante (todas las que el banco
    exige, o None). `blocking=False`: si hay otra importación en marcha, no espera.
    `redate=False`: aunque el dueño esté delante, esta vez NO se relee todo el historial para
    el repaso de fechas (el gesto de tirar hacia abajo en Inicio: debe ser una consulta corta).
    Nunca lanza: los fallos van en el informe (`ok`, `error`, `error_code`) y quedan
    apuntados en la conexión. Se puede repetir las veces que se quiera.
    """
    report = _empty_report(account_key, first)
    if account_key not in BANKS:
        report.update(error="Banco desconocido.", error_code="DESCONOCIDO")
        return report
    if not _lock.acquire(blocking=blocking, timeout=240 if blocking else -1):
        report.update(error="Ya hay otra sincronización en marcha. Espera a que termine.", error_code="OCUPADO")
        return report
    try:
        report["full"] = first or full
        report = _sync_locked(account_key, report, first or full, psu_headers, redate)
    except Exception:                               # nunca se cae la app por una importación
        log.exception("fallo inesperado al sincronizar %s", account_key)
        try:
            report = _fail(account_key, report, "INTERNO", "Hucha ha tenido un fallo al importar. No se ha guardado nada a medias.",
                           wait=RETRY_WAIT)
        except Exception:
            report.update(ok=False, error="Hucha ha tenido un fallo al importar.", error_code="INTERNO")
    finally:
        _lock.release()
    if report["ok"]:
        report["categorizer"] = _categorize()
    try:
        repo.set_setting(REPORT_KEY.format(account_key), json.dumps(report))
    except Exception:
        log.exception("no se ha podido guardar el informe de %s", account_key)
    return report


def _categorize() -> dict | None:
    try:
        from . import categorizer
        result = categorizer.categorize_pending()
        if not isinstance(result, dict):
            return None
        out = {"reglas": result.get("reglas"), "claude": result.get("claude"),
               "sin_categoria": result.get("sin_categoria"), "error": bool(result.get("error"))}
    except Exception:                               # el módulo es de otra pieza: si falta o falla, se sigue
        return None
    try:
        extra = apply_bank_categories()             # categorías por defecto y la de cada reembolso
        if isinstance(out["sin_categoria"], int):
            out["sin_categoria"] = max(0, out["sin_categoria"] - extra["por_defecto"])
        out["por_defecto"], out["reembolsos"] = extra["por_defecto"], extra["reembolsos"]
    except Exception:
        log.exception("no se han podido poner las categorías por defecto")
    return out


def _sync_locked(account_key: str, report: dict, first: bool, psu: dict | None, may_redate: bool = True) -> dict:
    conn = connection(account_key)
    if conn is None or not conn.get("session_id"):
        report.update(error="Este banco no está conectado.", error_code="SIN_CONEXION")
        return report
    if repo.has_demo():
        report.update(error="Hay datos de ejemplo cargados: bórralos antes de importar los del banco.",
                      error_code="DEMO")
        return report
    try:
        done = reclassify_if_needed(locked=True)    # lo ya importado, con las reglas de ahora (una vez)
        if done:
            report["reclass"] = {"changed": done["changed"], "kept": done["kept"]}
    except Exception:
        log.exception("no se ha podido repasar lo ya importado")
    now = _now()
    until = parse_dt(conn.get("valid_until"))
    if until is not None and until <= now:
        return _fail(account_key, report, "EXPIRED_SESSION", banking.spanish_message("EXPIRED_SESSION"),
                     status="caducada")
    mapped = [b for b in bank_accounts(account_key) if b["hucha_account"] and b["uid"]]
    if not mapped:
        report.update(error="No has elegido ninguna cuenta de este banco para Hucha.", error_code="SIN_CUENTAS")
        return report

    today = _today()
    state = dates_state(account_key)
    was_done, had_backup = state["done"], state["backup"]
    fix_dates = _dates_ready(state)
    # Repaso de fechas: una vez por banco se relee todo el historial aunque el dueño solo haya
    # pulsado «Sincronizar ahora». NUNCA sin él delante (`psu` None, el planificador): una
    # petición larga que nadie ha pedido gasta las pocas consultas desatendidas que el banco
    # deja al día y puede dejar la sincronización esperando horas. Con tope de intentos: si el
    # banco no lo da entero queda el botón del informe, que lo pide a propósito.
    redate = (may_redate and fix_dates and not first and not was_done and psu is not None
              and state["tries"] < DATES_TRIES)
    redate_failed = False
    tries = state["tries"] + (1 if redate else 0)
    gone = ("ASPSP_ACCOUNT_NOT_ACCESSIBLE", "ACCOUNT_DOES_NOT_EXIST", "INVALID_ACCOUNT_ID")
    fetched, last_error = [], None
    for bank in mapped:
        entry = {"hucha_account": bank["hucha_account"], "name": ACCOUNT_NAMES[bank["hucha_account"]],
                 "error": None, "balance_cents": None, "balance_type": ""}
        report["accounts"].append(entry)
        try:
            # Con repaso, los saldos se piden aparte: si el banco rechaza la petición larga, la
            # de siempre que se hace a continuación no los vuelve a pedir.
            balances = banking.get_balances(bank["uid"], psu) if redate else None
            try:
                data = _fetch_account(bank, conn, first or (redate and not redate_failed), psu, today, balances)
            except BankError as exc:
                if first or not redate or redate_failed or exc.session_gone or exc.transient or exc.code in gone:
                    raise
                # El banco no ha querido dar todo el historial sin que nadie lo pidiera: se hace
                # la sincronización de siempre y el repaso queda para otra vez.
                redate_failed = True
                data = _fetch_account(bank, conn, False, psu, today, balances)
        except BankError as exc:
            if redate or (fix_dates and state["backup"] != had_backup):
                _save_dates(account_key, state, tries=tries)
            if exc.code in gone and len(mapped) > 1:
                entry["error"] = exc.message
                last_error = exc
                continue
            return _fail_bank(account_key, report, exc)
        data["entry"] = entry
        fetched.append(data)
    if not fetched:
        return _fail_bank(account_key, report, last_error or BankError("ASPSP_ERROR"))

    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
        fed = {r["hucha_account"] for r in con.execute(
            "SELECT hucha_account FROM bank_accounts WHERE hucha_account IS NOT NULL")}
        named: list[tuple[int, str, bool]] = []
        holders = holder_names(con)
        stamp = _local_iso(now)
        for data in fetched:
            stats = {"new": 0, "pending": 0, "transfers": 0, "adopted": 0, "known": 0,
                     "manual_adjusted": 0, "review": 0, "earliest": None, "refunds": 0, "own": 0}
            _apply_account(con, data, conn, ids, fed, stats, named, holders, fix_dates=fix_dates)
            report["dates_fixed"] += stats.pop("dates_fixed", 0)
            entry = data["entry"]
            entry.update(stats, skipped_currency=data["skipped"]["moneda"],
                         skipped_other=sum(n for k, n in data["skipped"].items() if k != "moneda"),
                         incomplete=not data["complete"], skipped=dict(data["skipped"]),
                         pages=data.get("pages"), stop=data.get("stop"))
            for reason, n in data["skipped"].items():
                report["skipped"][reason] += n
            for name, n in data["statuses"].items():
                report["skipped_statuses"][name] = report["skipped_statuses"].get(name, 0) + n
            report["pages"] += data.get("pages") or 0
            if not data["complete"]:
                report["stop"] = data.get("stop") or report["stop"]
            report["full"] = report["full"] or bool(data.get("full"))
            cents, kind = pick_balance(data["balances"])
            entry.update(balance_cents=cents, balance_type=kind)
            key = data["bank"]["hucha_account"]
            if cents is not None:
                con.execute("UPDATE accounts SET balance_cents = ? WHERE key = ?", (cents, key))
                con.execute("UPDATE bank_accounts SET balance_cents = ?, balance_at = ? WHERE id = ?",
                            (cents, _iso(now), data["bank"]["id"]))
            con.execute("UPDATE accounts SET connection = 'enable_banking', connection_status = 'conectada',"
                        " last_sync = ? WHERE key = ?", (stamp, key))
            for field in ("new", "pending", "transfers", "adopted", "known", "manual_adjusted", "review",
                          "skipped_currency", "skipped_other", "refunds", "own"):
                report[field] += entry[field]
            if entry["earliest"] and (report["earliest"] is None or entry["earliest"] < report["earliest"]):
                report["earliest"] = entry["earliest"]
            report["incomplete"] = report["incomplete"] or entry["incomplete"]
        paired = _pair_transfers(con, ids, fed)
        report["transfers"] += paired + _convert_named(con, named, ids)
        history = min([d for d in (conn.get("history_from"), report["earliest"]) if d], default=None)
        report["history_from"] = history
        con.execute(
            "UPDATE bank_connections SET status = 'conectada', last_sync = ?, last_error = NULL,"
            " next_sync_after = NULL, history_from = ? WHERE id = ?", (_iso(now), history, conn["id"]))
    report["ok"] = True
    report["partial"] = any(a["error"] for a in report["accounts"])
    # ¿Se ha leído TODO el historial de todas las cuentas? Entonces el repaso de fechas está hecho.
    whole = len(fetched) == len(mapped) and all(d.get("full") and d["complete"] for d in fetched)
    # `redate`: en ESTA sincronización se ha completado el repaso (sola o con el botón del informe).
    report["redate"] = bool(fix_dates and whole and not was_done and not report["first"])
    # `fixed` cuenta lo corregido hasta completar el repaso; lo que se corrija después (un abono
    # que entró con el día del apunte porque su día de valor aún no había llegado) va solo en el
    # informe de esa sincronización.
    if fix_dates and (redate or (whole and not was_done) or state["backup"] != had_backup
                      or (report["dates_fixed"] and not was_done)):
        _save_dates(account_key, state, done=was_done or whole, tries=tries,
                    fixed=state["fixed"] + (0 if was_done else report["dates_fixed"]))
    return report


def dates_state(account_key: str) -> dict:
    """Cómo va el repaso de fechas de un banco: {'version', 'done' (ya se releyó todo el
    historial con la regla del día de valor), 'tries' (veces que se ha intentado), 'fixed'
    (movimientos a los que se les ha corregido el día, en total), 'backup' (fichero con la copia
    previa; '' si no hizo falta; None si aún no se ha hecho), 'when'}."""
    try:
        data = json.loads(repo.get_setting(DATES_KEY.format(account_key), "") or "null")
    except ValueError:
        data = None
    if not isinstance(data, dict) or data.get("version") != DATES_VERSION:
        data = {}
    return {"version": DATES_VERSION, "done": bool(data.get("done")), "tries": int(data.get("tries") or 0),
            "fixed": int(data.get("fixed") or 0), "backup": data.get("backup"), "when": data.get("when")}


def _save_dates(account_key: str, state: dict, **changes) -> None:
    state.update(changes, when=_local_iso(_now()))
    try:
        repo.set_setting(DATES_KEY.format(account_key), json.dumps(state))
    except Exception:
        log.exception("no se ha podido apuntar el repaso de fechas de %s", account_key)


def dates_backup_path() -> Any:
    """Dónde queda la copia que se hace antes de corregir por primera vez el día de lo ya importado."""
    path = db.db_path()
    return path.with_name(f"{path.name}.antes-de-fechas-v{DATES_VERSION}")


def _dates_ready(state: dict) -> bool:
    """¿Se puede corregir el día de lo ya importado en esta sincronización? La primera vez que
    podría cambiar algo (hay dinero recibido importado con la regla antigua) se hace antes una
    copia entera de la base de datos, como al repasar las reglas. Si la copia no se puede
    hacer, esta vez no se corrige ninguna fecha y se vuelve a intentar en la siguiente."""
    if state["backup"] is not None:
        return True
    try:
        with db.connect() as con:
            old = con.execute("SELECT EXISTS(SELECT 1 FROM transactions WHERE external_id LIKE 'eb:%'"
                              " AND pending = 0 AND kind IN ('ingreso', 'reembolso'))").fetchone()[0]
        target = dates_backup_path()
        if not old:
            state["backup"] = ""
        elif target.exists():
            # La copia es UNA para los dos bancos y ya la hizo el otro (o un intento anterior): es
            # la de antes de corregir nada. Hacerla otra vez la pisaría con fechas ya corregidas.
            state["backup"] = target.name
        else:
            state["backup"] = _backup(target)
    except (OSError, sqlite3.Error):
        log.error("no se ha podido hacer la copia de seguridad: las fechas de lo importado se quedan como están")
        state["backup"] = None
        return False
    return True


def _fail_bank(account_key: str, report: dict, exc: BankError) -> dict:
    if exc.session_gone:
        return _fail(account_key, report, exc.code, exc.message, status="caducada")
    if exc.rate_limited:
        return _fail(account_key, report, exc.code, exc.message, wait=RATE_LIMIT_WAIT)
    if exc.transient:
        return _fail(account_key, report, exc.code, exc.message, wait=RETRY_WAIT)
    return _fail(account_key, report, exc.code, exc.message, status="error")


# ───────────────────────── categorías de lo importado ─────────────────────────

def _stored_rule(key: str, rules: list[tuple[list[str], int, int]]) -> int | None:
    """Categoría de una regla GUARDADA (del dueño o de Claude) para esa clave de comercio; las
    del dueño mandan y, dentro de cada origen, la más larga. None si ninguna vale."""
    tokens, best = key.split(), None
    for pattern, rank, cat_id in rules:
        if pattern and tokens[:len(pattern)] == pattern:
            score = (rank, -len(pattern))
            if best is None or score < best[0]:
                best = (score, cat_id)
    return best[1] if best else None


def _same_merchant(a: str, b: str) -> bool:
    """¿Dos claves de comercio son el mismo comercio? Iguales, o una empieza por la otra
    («bershka» y «bershka rivoli»)."""
    ta, tb = a.split(), b.split()
    n = min(len(ta), len(tb))
    return n > 0 and ta[:n] == tb[:n]


def _alike_merchant(a: str, b: str) -> bool:
    """Parecido más flojo: la primera palabra de una empieza por la de la otra («klarna» y
    «klarna zara»). Solo vale junto con el mismo importe."""
    ta, tb = a.split(), b.split()
    if not ta or not tb:
        return False
    x, y = sorted((ta[0], tb[0]), key=len)
    return len(x) >= 4 and y.startswith(x)


def _bank_account_keys(con) -> dict[str, str]:
    """{16 primeros caracteres de identification_hash: cuenta de Hucha} de las cuentas del banco
    en uso, SOLO cuando esos 16 caracteres son de una única cuenta. Con los bancos reales del
    dueño las dos cuentas comparten ese trozo (y todos los `eb:` llevan el mismo): ahí el id no
    dice de qué banco es la fila y quien pregunta tiene que mirar la fila (`_bank_side`, o la
    cuenta de la propia fila)."""
    seen: dict[str, set] = {}
    for r in con.execute("SELECT identification_hash, hucha_account FROM bank_accounts WHERE hucha_account IS NOT NULL"):
        seen.setdefault(hash16(r["identification_hash"]), set()).add(r["hucha_account"])
    return {ident: next(iter(keys)) for ident, keys in seen.items() if len(keys) == 1}


def _fed_accounts(con) -> set[str]:
    """Cuentas de Hucha que alimenta algún banco conectado."""
    return {r["hucha_account"] for r in con.execute(
        "SELECT hucha_account FROM bank_accounts WHERE hucha_account IS NOT NULL")}


def _ident_of(external_id: Any) -> str:
    parts = str(external_id or "").split(":")
    return parts[1] if len(parts) >= 3 else ""


def apply_bank_categories() -> dict:
    """Categorías que la importación puede poner sola, DESPUÉS de las reglas del dueño y de
    Claude (app/categorizer.py) y sin tocar nunca una categoría elegida a mano:

      * reembolsos sin categoría: la de la compra que devuelven. Se busca en la misma cuenta un
        gasto del mismo comercio y el mismo importe en los 60 días anteriores; si no lo hay, la
        categoría que ya tenga ese comercio en sus compras o en una regla. La devolución de una
        cuota del banco sigue a la cuota. Los de Spliiit o Sharesub van a Suscripciones;
      * gastos que siguen sin categoría y no son una compra en un comercio: efectivo de un
        cajero y comisiones -> Otros (la cuota del plan del banco -> Suscripciones);
      * transferencias a una persona que siguen sin categoría -> Otros, salvo que haya una
        regla guardada (del dueño o de Claude) para ese nombre.
    Todo con origen 'regla': si el dueño le pone otra categoría a mano, gana la suya y
    `categorizer.learn` la extiende a los demás movimientos de ese nombre.

    Devuelve {'por_defecto': gastos que han recibido categoría, 'reembolsos': reembolsos}."""
    from . import categorizer
    out = {"por_defecto": 0, "reembolsos": 0}
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        cats = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM categories")}
        holders = holder_names(con)
        accounts = {r["id"]: r["key"] for r in con.execute("SELECT id, key FROM accounts")}
        by_ident = _bank_account_keys(con)
        rules = [(r["pattern"].split(), 0 if r["source"] == "manual" else 1, r["category_id"])
                 for r in con.execute("SELECT pattern, source, category_id FROM category_rules"
                                      " WHERE source IN ('manual', 'claude')")]

        def account_key(row) -> str:
            return by_ident.get(_ident_of(row["external_id"])) or accounts.get(row["account_id"], "")

        def text_of(row) -> str:
            return (row["description"] or "").strip() or (row["raw_description"] or "")

        # ── gastos que no son compras: efectivo, comisiones, transferencias a personas
        rows = con.execute(
            "SELECT id, account_id, amount_cents, description, raw_description, bank_code, bank_party, external_id,"
            " category_id, category_source FROM transactions"
            " WHERE kind = 'gasto' AND external_id LIKE 'eb%' AND IFNULL(category_source, '') != 'manual'"
            " AND category_id IS NULL"
            " AND (bank_code LIKE '%TRANSFER%' OR bank_code LIKE '%ATM%' OR bank_code LIKE '%FEE%'"
            "      OR bank_code LIKE '%CHARGE%' OR norm(IFNULL(raw_description, '')) LIKE 'cash at %')").fetchall()
        for r in rows:
            cls = classify(True, r["bank_party"], r["raw_description"], r["bank_code"], account_key(r), holders)
            wanted = cats.get(cls["category"] or "")
            if wanted is None or cls["kind"] != "gasto":
                continue
            if cls["rule"] == "transferencia":
                # A una persona: solo vale una regla guardada (la que aprende Hucha cuando el dueño
                # le pone categoría a mano); si no, Otros.
                wanted = _stored_rule(categorizer.merchant_key(text_of(r)), rules) or wanted
            con.execute("UPDATE transactions SET category_id = ?, category_source = 'regla' WHERE id = ?"
                        " AND category_id IS NULL AND IFNULL(category_source, '') != 'manual'", (wanted, r["id"]))
            out["por_defecto"] += 1

        # ── reembolsos: la categoría de la compra que devuelven
        refunds = con.execute(
            "SELECT id, account_id, date, amount_cents, description, raw_description, bank_code, bank_party,"
            " external_id FROM transactions WHERE kind = 'reembolso' AND external_id LIKE 'eb%'"
            " AND category_id IS NULL AND IFNULL(category_source, '') != 'manual'").fetchall()
        for r in refunds:
            cls = classify(False, r["bank_party"], r["raw_description"], r["bank_code"], account_key(r), holders)
            wanted = cats.get(cls["category"] or "")
            if wanted is None:
                key = categorizer.merchant_key(text_of(r))
                codes = set(re.findall(r"[A-Z][A-Z_]+", str(r["bank_code"] or "").upper()))
                since = (date.fromisoformat(r["date"]) - timedelta(days=REFUND_LOOKBACK_DAYS)).isoformat()
                buys = con.execute(
                    "SELECT date, amount_cents, description, raw_description, bank_code, category_id"
                    " FROM transactions WHERE kind = 'gasto' AND pending = 0 AND account_id = ? AND date <= ?"
                    " ORDER BY date DESC, id DESC", (r["account_id"], r["date"])).fetchall()
                exact = recent = None
                for b in buys:
                    b_key = categorizer.merchant_key(text_of(b))
                    b_codes = set(re.findall(r"[A-Z][A-Z_]+", str(b["bank_code"] or "").upper()))
                    fee = bool(codes & FEE_REFUND_CODES and b_codes & FEE_CODES)
                    same = fee or (bool(key) and bool(b_key) and _same_merchant(key, b_key))
                    same_amount = -b["amount_cents"] == r["amount_cents"] and b["date"] >= since
                    if b["category_id"] is None:
                        continue
                    if same and same_amount and exact is None:
                        exact = b["category_id"]
                        break
                    if same and recent is None:
                        recent = b["category_id"]
                    if not same and same_amount and exact is None and key and b_key and _alike_merchant(key, b_key):
                        exact = b["category_id"]
                        break
                wanted = exact or recent
                if wanted is None and key:
                    try:
                        match = categorizer._match(key, categorizer._load_rules(con), cats)
                    except Exception:
                        match = None
                    wanted = match[0] if match else None
            if wanted is None:
                continue
            con.execute("UPDATE transactions SET category_id = ?, category_source = 'regla' WHERE id = ?"
                        " AND category_id IS NULL AND IFNULL(category_source, '') != 'manual'", (wanted, r["id"]))
            out["reembolsos"] += 1
    return out


# ───────────────────────── repasar lo ya importado ─────────────────────────

def _explained(description: str, lines: list[str], holders: list) -> bool:
    """¿La descripción de una fila ANTIGUA (sin `bank_auto`) es la que puso la importación?
    Antes era el nombre de la otra parte o la primera línea del texto: vale si sale del texto
    del banco, si es el nombre del dueño o si no hay texto con el que comparar."""
    if not lines or description == GENERIC_DESCRIPTION or _only_owner(description, holders):
        return True
    wanted = db.norm_text(description).strip()
    options = set()
    for line in lines:
        options.add(db.norm_text(line).strip())
        m = _RE_PARTY_LINE.match(line)
        if m:
            options.add(db.norm_text(_clean(m.group(1), MAX_DESCRIPTION)).strip())
    return wanted in options


_DEBIT_CODES = {"CARD_PAYMENT", "ATM", "FEE", "CHARGE"}
_CREDIT_CODES = REFUND_CODES | {"TOPUP", "TOP_UP"}


def _bank_direction(code: Any, lines: list[str]) -> bool | None:
    """Sentido de una fila según lo que el dueño NO puede cambiar (el tipo de operación y el
    texto del banco): True = salió dinero, False = entró, None = no se sabe. Sirve para notar
    que el dueño convirtió un gasto en ingreso (o al revés) en una fila anterior a `bank_auto`:
    al cambiar el tipo cambia también el signo, y sin esto la fila parecería intacta."""
    codes = set(re.findall(r"[A-Z][A-Z_]+", str(code or "").upper()))
    if codes & _CREDIT_CODES:
        return False
    if codes & _DEBIT_CODES:
        return True
    first = lines[0] if lines else ""
    if _RE_REFUND_LINE.match(first) or re.match(r"^(?:payment from|from)\s", first, re.I) or _RE_CARD_TOPUP.search(first):
        return False
    m = _RE_POCKET.match(first)
    if m and m.group(1) in CURRENCIES:
        return None                       # «To EUR <bolsillo>» sale en las dos mitades del movimiento
    if re.match(r"^to\s", first, re.I) or _RE_CASH.match(first):
        return True
    return None


def reclassify(dry_run: bool = False) -> dict:
    """Vuelve a pasar `classify` por los movimientos del banco YA importados y corrige tipo,
    descripción, sentido y contrapartida. Se puede repetir: la segunda vez no cambia nada.

    No toca: lo que el dueño cambió a mano (categoría 'manual', o un tipo o una descripción que
    ya no son los que dejó la importación: columna `bank_auto`; en las filas antiguas, sin esa
    columna, un tipo que no es el de fábrica o una descripción que no sale del texto del banco),
    los traspasos que ya reconoció la importación, las filas que movieron un saldo llevado a
    mano, los pendientes, ni el saldo de ninguna cuenta que da el banco. Un traspaso recién
    reconocido con una cuenta llevada a mano (la libreta) sigue la regla de la importación: si
    es POSTERIOR al día en que el dueño puso ese saldo lo mueve, una vez (`manual_adjusted`,
    `balance_delta`); si es de ese mismo día queda «por revisar» (pending_reviews); si es
    anterior, ya estaba dentro del saldo y no lo toca. Si el dueño ya había apuntado a mano ese
    mismo traspaso, la fila del banco se quita en vez de contarse dos veces (`merged`).

    Devuelve un recuento: filas vistas, cambiadas, respetadas, por regla y por tipo antes/después.
    `dry_run=True` hace todo y lo deshace (para probarlo sobre una copia)."""
    stats: dict[str, Any] = {"rows": 0, "changed": 0, "kept": 0, "same": 0, "merged": 0, "review": 0,
                             "by_rule": {}, "moves": {}, "before": {}, "after": {},
                             # saldos llevados a mano que se han movido: cuántas filas y cuánto por cuenta
                             "manual_adjusted": 0, "balance_delta": {}}

    def kinds(con) -> dict:
        return {r["kind"]: r["n"] for r in con.execute(
            "SELECT kind, COUNT(*) AS n FROM transactions WHERE external_id LIKE 'eb:%' AND pending = 0 GROUP BY kind")}

    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        holders = holder_names(con)
        ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
        keys = {v: k for k, v in ids.items()}
        by_ident = _bank_account_keys(con)
        fed = _fed_accounts(con)
        savings, rules = savings_default(con), party_rules(con)
        # La conexión de cada cuenta alimentada, por cuenta de Hucha (el id de la fila puede ser
        # el mismo en dos bancos: ver _bank_account_keys).
        conns = {r["hucha_account"]: dict(r) for r in con.execute(
            "SELECT b.hucha_account, c.* FROM bank_accounts b JOIN bank_connections c ON c.id = b.connection_id"
            " WHERE b.hucha_account IS NOT NULL")}
        stats["before"] = kinds(con)
        rows = con.execute("SELECT * FROM transactions WHERE external_id LIKE 'eb:%' AND pending = 0 AND is_demo = 0"
                           " ORDER BY date, id").fetchall()
        gone: set[int] = set()
        for r in rows:
            if r["id"] in gone:
                continue
            stats["rows"] += 1
            legacy = r["bank_auto"] is None
            if r["category_source"] == "manual" or r["bank_auto"] in ("manual", "enlazado") \
                    or r["balance_applied"] not in (0, None):
                stats["kept"] += 1
                continue
            if r["kind"] == "traspaso" and (legacy or r["counterpart_account_id"] is not None):
                stats["same"] += 1                    # traspaso ya reconocido con su otra cuenta: está bien
                continue
            # De qué cuenta del banco es la fila: lo dice su id si no se confunde con otro banco;
            # si no, la cuenta en la que está (aquí solo llegan filas que siguen en la suya).
            key = by_ident.get(_ident_of(r["external_id"])) or keys.get(r["account_id"], "")
            own_id = ids.get(key)
            if own_id is None or own_id != r["account_id"]:
                stats["same"] += 1
                continue
            debit = r["amount_cents"] < 0
            cents = abs(r["amount_cents"])
            lines = [x for x in (_clean(part, 200) for part in str(r["raw_description"] or "").split(" | ")) if x]
            if legacy:
                # Antes la descripción era el nombre de la otra parte o, si no lo había, la primera línea.
                # Si coincide con una línea «To X» / «From X» / «Refund from X», salió del texto.
                wanted = db.norm_text(r["description"]).strip()
                from_text = any(db.norm_text(x).strip() == wanted and (_RE_PARTY_LINE.match(x) or _RE_REFUND_LINE.match(x))
                                for x in lines)
                party = "" if from_text or r["description"] == GENERIC_DESCRIPTION else r["description"]
                untouched = r["kind"] == ("gasto" if debit else "ingreso") and _explained(r["description"], lines, holders)
                if _bank_direction(r["bank_code"], lines) not in (None, debit):
                    untouched = False             # el dueño le dio la vuelta (gasto <-> ingreso): es suya
            else:
                party = r["bank_party"] or ""
                untouched = auto_mark(r["kind"], r["description"]) == r["bank_auto"]
            cls = classify(debit, party, r["raw_description"], r["bank_code"], key, holders, savings=savings)
            if rules:                                 # lo que el dueño decidió para esa otra parte manda
                label, pkey = party_of(party, r["raw_description"], r["bank_code"])
                _apply_party_rule(cls, rules.get((pkey, 1 if debit else 0)), debit, key, label)
            if not lines and not party:
                cls["description"] = r["description"]     # sin texto del banco no hay nada mejor que poner
            target, own = cls["target"], cls["own"]
            as_transfer = bool(target) or bool(own)
            new_kind = "traspaso" if as_transfer else cls["kind"]
            mark = auto_mark(new_kind, cls["description"])
            is_same = new_kind == r["kind"] and cls["description"] == r["description"] and not target
            if is_same or not untouched:
                if is_same:
                    stats["same"] += 1
                    if legacy:                        # se guarda lo que faltaba para la próxima vez
                        con.execute("UPDATE transactions SET bank_party = ?, bank_auto = ? WHERE id = ?",
                                    (party or None, mark, r["id"]))
                else:
                    stats["kept"] += 1
                continue

            account_id, counterpart, amount, applied = r["account_id"], None, -cents, r["balance_applied"]
            if target:
                target_id = ids[target]
                if target in fed:
                    # La otra mitad puede estar ya importada en esa cuenta: se quita para no tener dos.
                    lo = (date.fromisoformat(r["date"]) - timedelta(days=PAIR_DAYS)).isoformat()
                    hi = (date.fromisoformat(r["date"]) + timedelta(days=PAIR_DAYS)).isoformat()
                    half = con.execute(
                        "SELECT id, external_id FROM transactions WHERE external_id LIKE 'eb:%' AND pending = 0"
                        " AND account_id = ? AND counterpart_account_id IS NULL AND amount_cents = ?"
                        " AND kind IN ('gasto', 'ingreso', 'traspaso') AND IFNULL(category_source, '') != 'manual'"
                        " AND IFNULL(bank_auto, '') NOT IN ('manual', 'enlazado') AND IFNULL(balance_applied, 0) = 0"
                        " AND date BETWEEN ? AND ? AND id != ?"
                        " ORDER BY ABS(julianday(date) - julianday(?)), id",
                        (target_id, cents if debit else -cents, lo, hi, r["id"], r["date"])).fetchone()
                    if half is not None:
                        con.execute("DELETE FROM transactions WHERE id = ?", (half["id"],))
                        _ignore(con, half["external_id"], f"{'credito' if debit else 'debito'}:{r['id']}")
                        gone.add(half["id"])
                        stats["merged"] += 1
                    applied = 0
                else:
                    # Cuenta llevada a mano. ¿Ya lo apuntó el dueño a mano (un traspaso suyo entre
                    # las mismas dos cuentas, mismo importe, a 3 días)? Entonces es el mismo dinero:
                    # la fila del banco se quita, como habría hecho la importación (_adopt).
                    lo = (date.fromisoformat(r["date"]) - timedelta(days=PAIR_DAYS)).isoformat()
                    hi = (date.fromisoformat(r["date"]) + timedelta(days=PAIR_DAYS)).isoformat()
                    source, dest = (r["account_id"], target_id) if debit else (target_id, r["account_id"])
                    tag = "debito:" if debit else "credito:"
                    twin = con.execute(
                        "SELECT t.id FROM transactions t WHERE t.kind = 'traspaso' AND t.pending = 0 AND t.is_demo = 0"
                        " AND t.account_id = ? AND t.counterpart_account_id = ? AND t.amount_cents = ?"
                        " AND (t.external_id IS NULL OR substr(t.external_id, 1, 2) != 'eb')"
                        " AND t.date BETWEEN ? AND ?"
                        " AND NOT EXISTS (SELECT 1 FROM bank_ignored i WHERE i.reason = ? || t.id)"
                        " ORDER BY ABS(julianday(t.date) - julianday(?)), t.id",
                        (source, dest, -cents, lo, hi, tag, r["date"])).fetchone()
                    if twin is not None:
                        con.execute("DELETE FROM transactions WHERE id = ?", (r["id"],))
                        _ignore(con, r["external_id"], f"{tag}{twin['id']}")
                        stats["merged"] += 1
                        stats["changed"] += 1
                        stats["by_rule"][cls["rule"]] = stats["by_rule"].get(cls["rule"], 0) + 1
                        continue
                    # Su saldo, como al importar: el traspaso lo mueve solo si es POSTERIOR al día
                    # en que el dueño puso ese saldo (o se conectó el banco); lo anterior ya estaba
                    # dentro; lo del mismo día no se puede saber y se le pregunta (pending_reviews).
                    moved, reference = date.fromisoformat(r["date"]), _manual_reference(con, target, conns.get(key, {}))
                    decision = 1 if moved > reference else (-1 if moved == reference else 0)
                    applied = decision * (2 if debit else 1)
                    if decision == 1:
                        delta = cents if debit else -cents
                        con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
                                    (delta, target_id))
                        stats["manual_adjusted"] += 1
                        stats["balance_delta"][target] = stats["balance_delta"].get(target, 0) + delta
                    elif decision == -1:
                        stats["review"] += 1
                if debit:
                    counterpart = target_id
                else:
                    account_id, counterpart = target_id, r["account_id"]
            elif own == OWN_IN:
                amount = cents
            elif not as_transfer and new_kind in ("ingreso", "reembolso"):
                amount = cents
            category_id, source = r["category_id"], r["category_source"]
            if new_kind != r["kind"] and (new_kind not in ("gasto", "reembolso") or r["kind"] != "gasto"):
                category_id, source = None, None      # la categoría era de otro tipo de movimiento
            if new_kind == "traspaso":
                category_id, source = None, None
            con.execute(
                "UPDATE transactions SET account_id = ?, counterpart_account_id = ?, amount_cents = ?, kind = ?,"
                " description = ?, category_id = ?, category_source = ?, balance_applied = ?, bank_party = ?,"
                " bank_auto = ? WHERE id = ?",
                (account_id, counterpart, amount, new_kind, cls["description"], category_id, source, applied,
                 (party or None) if legacy else r["bank_party"], mark, r["id"]))
            stats["changed"] += 1
            stats["by_rule"][cls["rule"]] = stats["by_rule"].get(cls["rule"], 0) + 1
            move = f"{r['kind']}>{new_kind}"
            stats["moves"][move] = stats["moves"].get(move, 0) + 1
        stats["after"] = kinds(con)
        if dry_run:
            con.rollback()
    return stats


def backup_path() -> Any:
    """Dónde queda la copia que se hace antes de repasar lo importado con esta versión de las reglas."""
    path = db.db_path()
    return path.with_name(f"{path.name}.antes-de-reglas-v{RULES_VERSION}")


def _backup(target: Any = None) -> str:
    """Copia entera y coherente de la base de datos (API de copia de SQLite), junto a ella.
    Devuelve el nombre del fichero. Lanza si no se puede escribir: entonces no se repasa nada."""
    target = target or backup_path()
    tmp = target.with_name(target.name + ".tmp")
    if tmp.exists():
        tmp.unlink()
    src = sqlite3.connect(db.db_path())
    try:
        dst = sqlite3.connect(tmp)
        try:
            src.backup(dst)
        finally:
            dst.close()
    finally:
        src.close()
    os.replace(tmp, target)
    return target.name


def reclassify_if_needed(locked: bool = False) -> dict | None:
    """Repasa lo ya importado UNA vez por versión de las reglas (`RULES_VERSION`, apuntada en el
    ajuste `eb_reglas_version`). La llaman el arranque de la app y cada sincronización. Después
    aplica las reglas de categorías guardadas (sin Claude) y las categorías por defecto.
    Devuelve el recuento, o None si no tocaba. `locked`: quien llama ya tiene el cerrojo."""
    if repo.get_int(RULES_KEY, 0) >= RULES_VERSION or repo.has_demo():
        return None
    if not locked and not _lock.acquire(timeout=60):
        return None
    try:
        if repo.get_int(RULES_KEY, 0) >= RULES_VERSION:
            return None
        # Va a cambiar movimientos reales sin que nadie pulse nada: antes, una copia entera de la
        # base de datos junto a ella. Si la copia no se puede hacer, hoy no se repasa nada.
        backup = ""
        if reclassify(dry_run=True)["changed"]:
            try:
                backup = _backup()
            except (OSError, sqlite3.Error):
                log.error("no se ha podido hacer la copia de seguridad: lo importado se queda como está")
                return None
        stats = reclassify()
        repo.set_setting(RULES_KEY, RULES_VERSION)
        if stats["rows"]:
            repo.set_setting(RECLASS_REPORT_KEY, json.dumps({
                "when": _local_iso(_now()), "version": RULES_VERSION, "rows": stats["rows"],
                "changed": stats["changed"], "kept": stats["kept"], "review": stats["review"],
                "by_rule": stats["by_rule"], "backup": backup, "moves": stats["moves"],
                "manual_adjusted": stats["manual_adjusted"], "balance_delta": stats["balance_delta"]}))
    finally:
        if not locked:
            _lock.release()
    if stats["changed"]:
        try:
            from . import categorizer
            categorizer.categorize_pending(use_claude=False)
        except Exception:
            pass
        try:
            apply_bank_categories()
        except Exception:
            log.exception("no se han podido poner las categorías tras repasar lo importado")
    return stats


def last_reclass() -> dict | None:
    """Resumen de la última reclasificación de lo ya importado (None si no ha habido)."""
    try:
        data = json.loads(repo.get_setting(RECLASS_REPORT_KEY, "") or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) and data.get("rows") else None


# ───────────────────────── aprender de lo que decide el dueño ─────────────────────────
#
# Cuando el dueño cambia el TIPO de un movimiento del banco en su hoja (de gasto a traspaso, o
# al revés), Hucha le ofrece hacer lo mismo con los demás movimientos de esa otra parte. Si dice
# que sí, la decisión se guarda en `bank_party_rules` por el nombre normalizado de la otra parte
# y el sentido (sale / entra): se aplica a los movimientos ya importados que Hucha dejó como
# estaban (los que el dueño cambió uno a uno no se tocan) y a los que lleguen después. Se puede
# deshacer: cada fila vuelve exactamente a como estaba, salvo las que el dueño haya cambiado
# entretanto. El nombre es el COMPLETO que da el banco: un familiar con los mismos apellidos es
# otra clave. Nada de esto sale del ordenador (no lo lee ninguna herramienta del asistente).

_PARTY_LEAD = {"vir", "virt", "inst", "sepa", "instantane"}
_NOT_A_TRANSFER = ("CARD", "ATM", "EXCHANGE", "FEE", "CHARGE")
_SNAP_COLS = ("account_id", "counterpart_account_id", "amount_cents", "kind", "description", "category_id",
              "category_source", "balance_applied", "bank_auto")
_TYPE_COLS = ("account_id", "counterpart_account_id", "amount_cents", "kind", "description", "balance_applied",
              "bank_auto")


def party_of(bank_party: Any, raw: Any, code: Any = "") -> tuple[str, str]:
    """La otra parte de una TRANSFERENCIA del banco: (nombre tal como lo da el banco, clave
    normalizada); ('', '') si la fila no es una transferencia con alguien (pago con tarjeta,
    cajero, comisión, cambio de moneda, bolsillo) o no trae nombre. Revolut da el nombre aparte
    (`bank_party`) o en «To <nombre>» / «From <nombre>»; Boursobank lo escribe en la primera
    línea, detrás de «VIR», «VIR INST» o «VIR SEPA». Un texto sin nombre de nadie («Virement
    depuis BoursoBank») es su propia clave: así también se puede decidir sobre esos."""
    codes = set(re.findall(r"[A-Z][A-Z_]+", str(code or "").upper()))
    if any(c.startswith(_NOT_A_TRANSFER) for c in codes):
        return "", ""
    label = _clean(bank_party, MAX_DESCRIPTION)
    if not label:
        lines = [x for x in (_clean(part, 200) for part in str(raw or "").split(" | ")) if x]
        first = lines[0] if lines else ""
        pocket = _RE_POCKET.match(first)
        m = None if pocket and pocket.group(1) in CURRENCIES else _RE_PARTY_LINE.match(first)
        if m:
            label = _clean(m.group(1), MAX_DESCRIPTION)
        else:
            tokens = first.split()
            heads = [db.norm_text(t).strip(".:") for t in tokens]
            if heads and heads[0] in ("vir", "virt", "virement"):
                start = 0
                while start < len(tokens) and heads[start] in _PARTY_LEAD:
                    start += 1
                label = _clean(" ".join(tokens[start:]), MAX_DESCRIPTION)
    key = " ".join(_name_tokens(label))
    if sum(ch.isalpha() for ch in key) < 3:
        return "", ""
    return label, key


def party_rules(con=None) -> dict[tuple[str, int], dict]:
    """Lo que el dueño ha decidido: {(clave de la otra parte, 1 sale / 0 entra): regla}."""
    def read(c) -> dict:
        try:
            return {(r["party"], r["debit"]): dict(r) for r in c.execute("SELECT * FROM bank_party_rules")}
        except sqlite3.OperationalError:              # base de datos anterior a la tabla: sin reglas
            return {}
    if con is not None:
        return read(con)
    with db.connect() as own:
        return read(own)


def _decision_fits(kind: str, debit: bool) -> bool:
    """Un cargo puede ser gasto o traspaso; un abono, ingreso, reembolso o traspaso."""
    return kind == "traspaso" or (kind == "gasto") == debit and kind in ("gasto", "ingreso", "reembolso")


def _apply_party_rule(cls: dict, rule: dict | None, debit: bool, account_key: str, label: str = "") -> dict:
    """Pone en una clasificación lo que el dueño decidió para esa otra parte (si hay regla y
    encaja con el sentido de la fila). Cambia `cls` y lo devuelve."""
    if not rule or not _decision_fits(rule["kind"], debit):
        return cls
    kind, other = rule["kind"], rule["other_account"] or None
    if kind == "traspaso":
        if other and (other == account_key or other not in ACCOUNT_NAMES):
            return cls
        cls.update(kind="traspaso", own=OWN_OUT if debit else OWN_IN, target=other, category=None, rule="aprendido")
    else:
        if cls["own"] or cls["target"] or cls["kind"] == "traspaso":
            # la descripción era la de un traspaso («A otra cuenta tuya»): ahora, el nombre
            cls["description"] = _clean(label, MAX_DESCRIPTION) or cls["description"]
        cls.update(kind=kind, own=None, target=None, rule="aprendido")
    return cls


def _bank_side(row, by_ident: dict, ids: dict, fed: set | None = None) -> tuple[str, bool] | None:
    """(cuenta de Hucha del banco que dio la fila, ¿salió dinero de ella?), o None si no se sabe.

    El id de la fila lo dice cuando sus 16 caracteres son de una sola cuenta (`by_ident`). Con
    los bancos reales no lo son (Boursobank y Revolut comparten ese trozo): entonces lo dice la
    propia fila. La cuenta del banco es la de la fila si la alimenta un banco (`fed`); si no, la
    otra punta del traspaso (un abono que el dueño convirtió en «viene de mi libreta»). Cuando
    las dos puntas son de un banco, el banco que la dio es el de origen salvo que el tipo de
    operación o el texto digan que el dinero ENTRÓ (`_bank_direction`)."""
    key = by_ident.get(_ident_of(row["external_id"]))
    if key is None and fed:
        names = {ids[k]: k for k in fed if k in ids}
        here = names.get(row["account_id"])
        there = names.get(row["counterpart_account_id"]) if row["kind"] == "traspaso" else None
        if here and there:
            lines = [x for x in (_clean(part, 200) for part in str(row["raw_description"] or "").split(" | ")) if x]
            key = there if _bank_direction(row["bank_code"], lines) is False else here
        else:
            key = here or there
    own = ids.get(key or "")
    if own is None:
        return None
    if row["account_id"] == own:
        return key, row["amount_cents"] < 0
    if row["kind"] == "traspaso" and row["counterpart_account_id"] == own:
        return key, False                             # traspaso que ENTRA en la cuenta del banco
    return None


def _decision_of(row, own_id: int, keys: dict) -> tuple[str, str | None]:
    """Lo que la fila ES ahora: (tipo, la otra cuenta de Hucha si es un traspaso con una)."""
    if row["kind"] != "traspaso":
        return row["kind"], None
    other = row["counterpart_account_id"] if row["account_id"] == own_id else row["account_id"]
    return "traspaso", keys.get(other) if other else None


def _shape(cls: dict, own_id: int, ids: dict, debit: bool, cents: int) -> tuple:
    """Cómo se guarda una fila del banco con esa clasificación: (tipo, cuenta, contrapartida, importe)."""
    if cls["target"]:
        other = ids[cls["target"]]
        return ("traspaso", own_id, other, -cents) if debit else ("traspaso", other, own_id, -cents)
    if cls["own"]:
        return "traspaso", own_id, None, cents if cls["own"] == OWN_IN else -cents
    kind = cls["kind"]
    return kind, own_id, None, cents if kind in ("ingreso", "reembolso") else -cents


def _learn_env(con) -> dict:
    ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
    return {"ids": ids, "keys": {v: k for k, v in ids.items()}, "by_ident": _bank_account_keys(con),
            "fed": _fed_accounts(con), "holders": holder_names(con), "savings": savings_default(con)}


def _learn_subject(con, env: dict, tx_id: int) -> dict | None:
    """El movimiento del que se aprende: su otra parte, su sentido y lo que es ahora. None si no
    es una transferencia del banco asentada con un nombre del que aprender."""
    row = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if row is None or row["pending"] or row["is_demo"] or not str(row["external_id"] or "").startswith("eb:"):
        return None
    side = _bank_side(row, env["by_ident"], env["ids"], env["fed"])
    label, party = party_of(row["bank_party"], row["raw_description"], row["bank_code"])
    if side is None or not party:
        return None
    key, debit = side
    kind, other = _decision_of(row, env["ids"][key], env["keys"])
    if not _decision_fits(kind, debit) or (kind == "traspaso" and other == key):
        return None
    return {"row": row, "label": label, "party": party, "debit": debit, "kind": kind, "other": other,
            "account_key": key}


def _learn_targets(con, env: dict, subject: dict) -> list[tuple[Any, tuple, str]]:
    """Los OTROS movimientos de esa otra parte (mismo sentido) que cambiarían con la decisión:
    [(fila, forma nueva, descripción nueva)]. Solo los que siguen como los dejó Hucha: no los
    que el dueño cambió uno a uno (tipo, descripción o categoría a mano), ni los apuntados a
    mano, ni las dos mitades ya fundidas de un traspaso, ni los pendientes."""
    rule = {"kind": subject["kind"], "other_account": subject["other"]}
    out = []
    rows = con.execute("SELECT * FROM transactions WHERE external_id LIKE 'eb:%' AND pending = 0 AND is_demo = 0"
                       " AND id != ? ORDER BY date, id", (subject["row"]["id"],)).fetchall()
    for r in rows:
        if r["category_source"] == "manual" or r["bank_auto"] in (None, "manual", "enlazado") \
                or auto_mark(r["kind"], r["description"]) != r["bank_auto"]:
            continue
        if r["bank_claim"]:
            continue                                  # es la fila de una retirada o una aportación apuntada
        side = _bank_side(r, env["by_ident"], env["ids"], env["fed"])
        if side is None or side[1] != subject["debit"]:
            continue
        label, party = party_of(r["bank_party"], r["raw_description"], r["bank_code"])
        if party != subject["party"]:
            continue
        key, debit = side
        cls = classify(debit, r["bank_party"], r["raw_description"], r["bank_code"], key, env["holders"],
                       savings=env["savings"])
        _apply_party_rule(cls, rule, debit, key, label)
        if cls["rule"] != "aprendido":
            continue
        shape = _shape(cls, env["ids"][key], env["ids"], debit, abs(r["amount_cents"]))
        now = (r["kind"], r["account_id"], r["counterpart_account_id"], r["amount_cents"])
        if shape == now:
            continue                                  # ya es eso: solo cambiaría el texto
        out.append((r, shape, cls["description"]))
    return out


def _retype(con, row, shape: tuple, description: str, own_id: int) -> None:
    """Cambia el tipo de una fila del banco manteniendo los saldos: deshace lo que hubiera
    sumado a un saldo llevado a mano y aplica lo nuevo con la regla de siempre (repo._hand_side:
    solo si la otra cuenta se lleva a mano y el movimiento es posterior a cuando se puso su saldo)."""
    kind, account_id, counterpart, amount = shape
    repo._move_balances(con, repo._effect(row["account_id"], row["counterpart_account_id"], row["kind"],
                                          row["amount_cents"], row["balance_applied"]), -1)
    applied = 0
    if kind == "traspaso" and counterpart is not None:
        other, side = (counterpart, 2) if account_id == own_id else (account_id, 1)
        applied = side * repo._hand_side(con, other, row["external_id"], row["date"])
    category_id, source = row["category_id"], row["category_source"]
    if kind == "traspaso" or (kind != row["kind"] and not (kind in ("gasto", "reembolso") and row["kind"] == "gasto")):
        category_id, source = None, None
    con.execute(
        "UPDATE transactions SET account_id = ?, counterpart_account_id = ?, amount_cents = ?, kind = ?,"
        " description = ?, category_id = ?, category_source = ?, balance_applied = ?, bank_auto = ? WHERE id = ?",
        (account_id, counterpart, amount, kind, description, category_id, source, applied,
         auto_mark(kind, description), row["id"]))
    repo._move_balances(con, repo._effect(account_id, counterpart, kind, amount, applied), +1)


_WITH_ARTICLE = {"lep", "livret_a"}             # «al LEP», «desde el Livret A»; «a Revolut», «desde Boursobank»


def _kind_text(kind: str, other: str | None, debit: bool, plural: bool = False) -> str:
    """«traspaso al LEP», «gasto»… para decirle al dueño qué se va a hacer; con `plural`,
    «traspasos al LEP», «gastos» (la frase habla de varios movimientos)."""
    s = "s" if plural else ""
    if kind != "traspaso":
        return {"gasto": "gasto", "ingreso": "ingreso", "reembolso": "reembolso"}[kind] + s
    if not other:
        return f"traspaso{s} con otra cuenta tuya"
    name = ACCOUNT_NAMES.get(other, other)
    if other in _WITH_ARTICLE:
        return f"traspaso{s} {'al' if debit else 'desde el'} {name}"
    return f"traspaso{s} {'a' if debit else 'desde'} {name}"


def learn_offer(tx_id: int, before: dict | None = None) -> dict | None:
    """¿Hay algo que ofrecer tras cambiar el tipo de este movimiento? Devuelve
    {'label' (la otra parte, como la da el banco), 'count' (cuántos OTROS movimientos suyos
    cambiarían), 'kind', 'other', 'debit', 'text' («traspaso al LEP»)} o None si no es una
    transferencia del banco con nombre. Con `before` (el movimiento antes del cambio, como lo
    da repo.transaction) devuelve None cuando el tipo no ha cambiado."""
    with db.connect() as con:
        env = _learn_env(con)
        subject = _learn_subject(con, env, tx_id)
        if subject is None:
            return None
        if before is not None:
            own_id = env["ids"][subject["account_key"]]
            if _decision_of(before, own_id, env["keys"]) == (subject["kind"], subject["other"]):
                return None
        count = len(_learn_targets(con, env, subject))
    return {"label": subject["label"], "count": count, "kind": subject["kind"], "other": subject["other"],
            "debit": subject["debit"], "text": _kind_text(subject["kind"], subject["other"], subject["debit"]),
            "text_plural": _kind_text(subject["kind"], subject["other"], subject["debit"], plural=True)}


def learn_apply(tx_id: int) -> dict | None:
    """El dueño ha dicho «hacer lo mismo con los demás»: guarda la decisión (sustituye a la que
    hubiera para esa otra parte y ese sentido) y cambia los otros movimientos suyos. Devuelve
    {'label', 'changed', 'text'}; None si el movimiento no sirve para aprender."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        env = _learn_env(con)
        subject = _learn_subject(con, env, tx_id)
        if subject is None:
            return None
        debit = 1 if subject["debit"] else 0
        prev = con.execute("SELECT * FROM bank_party_rules WHERE party = ? AND debit = ?",
                           (subject["party"], debit)).fetchone()
        changed = []
        for row, shape, description in _learn_targets(con, env, subject):
            side = _bank_side(row, env["by_ident"], env["ids"], env["fed"])
            _retype(con, row, shape, description, env["ids"][side[0]])
            after = con.execute("SELECT * FROM transactions WHERE id = ?", (row["id"],)).fetchone()
            changed.append({"id": row["id"], "before": {c: row[c] for c in _SNAP_COLS},
                            "after": {c: after[c] for c in _SNAP_COLS}})
        undo = json.dumps({
            "prev": {c: prev[c] for c in ("label", "kind", "other_account")} if prev is not None else None,
            "rows": changed})
        con.execute(
            "INSERT INTO bank_party_rules (party, debit, label, kind, other_account, undo) VALUES (?,?,?,?,?,?)"
            " ON CONFLICT(party, debit) DO UPDATE SET label = excluded.label, kind = excluded.kind,"
            " other_account = excluded.other_account, undo = excluded.undo, updated_at = datetime('now')",
            (subject["party"], debit, subject["label"], subject["kind"], subject["other"], undo))
    return {"label": subject["label"], "changed": len(changed),
            "text": _kind_text(subject["kind"], subject["other"], subject["debit"])}


def learn_rule_for(tx_id: int) -> dict | None:
    """La decisión guardada que afecta a este movimiento (para enseñarla en su hoja):
    {'id', 'label', 'kind', 'other', 'debit', 'text', 'changed' (filas que cambió)} o None."""
    with db.connect() as con:
        row = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if row is None or not str(row["external_id"] or "").startswith("eb:"):
            return None
        rules = party_rules(con)
        if not rules:
            return None
        ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
        side = _bank_side(row, _bank_account_keys(con), ids, _fed_accounts(con))
        _label, party = party_of(row["bank_party"], row["raw_description"], row["bank_code"])
        rule = rules.get((party, 1 if side[1] else 0)) if side and party else None
    if rule is None:
        return None
    try:
        changed = len((json.loads(rule["undo"] or "null") or {}).get("rows") or [])
    except ValueError:
        changed = 0
    return {"id": rule["id"], "label": rule["label"], "kind": rule["kind"], "other": rule["other_account"],
            "debit": bool(rule["debit"]), "changed": changed,
            "text": _kind_text(rule["kind"], rule["other_account"], bool(rule["debit"])),
            "text_plural": _kind_text(rule["kind"], rule["other_account"], bool(rule["debit"]), plural=True)}


def learn_undo(rule_id: int) -> dict | None:
    """Deshace una decisión: cada fila que cambió vuelve EXACTAMENTE a como estaba (tipo,
    cuentas, importe, descripción, categoría y lo que hubiera sumado a un saldo llevado a mano),
    salvo las que el dueño haya cambiado después, que se quedan como él las dejó. La regla se
    quita (o vuelve la que había antes). Devuelve {'restored', 'skipped'}; None si no existe."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        rule = con.execute("SELECT * FROM bank_party_rules WHERE id = ?", (rule_id,)).fetchone()
        if rule is None:
            return None
        try:
            undo = json.loads(rule["undo"] or "null") or {}
        except ValueError:
            undo = {}
        restored = skipped = 0
        for item in undo.get("rows") or []:
            cur = con.execute("SELECT * FROM transactions WHERE id = ?", (item["id"],)).fetchone()
            before, after = item["before"], item["after"]
            if cur is None or any(cur[c] != after.get(c) for c in _TYPE_COLS):
                skipped += 1
                continue
            repo._move_balances(con, repo._effect(cur["account_id"], cur["counterpart_account_id"], cur["kind"],
                                                  cur["amount_cents"], cur["balance_applied"]), -1)
            con.execute(
                f"UPDATE transactions SET {', '.join(c + ' = ?' for c in _SNAP_COLS)} WHERE id = ?",
                (*[before.get(c) for c in _SNAP_COLS], item["id"]))
            repo._move_balances(con, repo._effect(before["account_id"], before["counterpart_account_id"],
                                                  before["kind"], before["amount_cents"],
                                                  before["balance_applied"]), +1)
            restored += 1
        prev = undo.get("prev")
        if prev:
            con.execute("UPDATE bank_party_rules SET label = ?, kind = ?, other_account = ?, undo = NULL,"
                        " updated_at = datetime('now') WHERE id = ?",
                        (prev.get("label") or "", prev["kind"], prev.get("other_account"), rule_id))
        else:
            con.execute("DELETE FROM bank_party_rules WHERE id = ?", (rule_id,))
    return {"restored": restored, "skipped": skipped}


# ───────────────────────── traspasos por decidir ─────────────────────────

def pending_reviews() -> list[dict]:
    """Traspasos importados hacia (o desde) una cuenta llevada a mano que caen en el mismo día en
    que se puso su saldo o se conectó el banco: Hucha no puede saber si ese saldo ya los incluía.
    Cada uno: {id, date, day, description, cents, target_key, target_name, delta_cents}
    (`delta_cents`: lo que cambiaría el saldo de esa cuenta si se aplica)."""
    out = []
    with db.connect() as con:
        rows = con.execute(
            "SELECT t.id, t.date, t.description, t.amount_cents, t.balance_applied,"
            " a.key AS account_key, b.key AS counterpart_key FROM transactions t"
            " JOIN accounts a ON a.id = t.account_id LEFT JOIN accounts b ON b.id = t.counterpart_account_id"
            " WHERE t.balance_applied < 0 AND t.kind = 'traspaso' ORDER BY t.date, t.id").fetchall()
    for r in rows:
        cents = abs(r["amount_cents"])
        key = r["account_key"] if r["balance_applied"] == -1 else r["counterpart_key"]
        if key is None:
            continue
        out.append({"id": r["id"], "date": r["date"], "day": date.fromisoformat(r["date"]),
                    "description": r["description"], "cents": cents, "target_key": key,
                    "target_name": ACCOUNT_NAMES.get(key, key),
                    "delta_cents": -cents if r["balance_applied"] == -1 else cents})
    return out


def resolve_review(tx_id: int, apply: bool) -> bool:
    """El dueño decide sobre un traspaso por decidir: `apply=True` lo suma al saldo de la cuenta
    llevada a mano; False lo deja como está (el saldo ya lo incluía). False si ya no estaba pendiente."""
    with db.connect() as con:
        con.execute("BEGIN IMMEDIATE")
        row = con.execute("SELECT * FROM transactions WHERE id = ? AND balance_applied < 0 AND kind = 'traspaso'",
                          (tx_id,)).fetchone()
        if row is None:
            return False
        side = -row["balance_applied"]                  # 1 = account_id, 2 = contrapartida
        if apply:
            target = row["account_id"] if side == 1 else row["counterpart_account_id"]
            delta = row["amount_cents"] if side == 1 else -row["amount_cents"]
            if target is None:
                return False
            con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?", (delta, target))
        con.execute("UPDATE transactions SET balance_applied = ? WHERE id = ?", (side if apply else 0, tx_id))
    return True


def last_report(account_key: str) -> dict | None:
    try:
        data = json.loads(repo.get_setting(REPORT_KEY.format(account_key), "") or "null")
    except ValueError:
        return None
    return data if isinstance(data, dict) else None


# ───────────────────────── estado para las pantallas ─────────────────────────

def mark_expired() -> int:
    """Pasa a 'caducada' las conexiones cuyo permiso ya ha vencido. Devuelve cuántas."""
    now, changed = _now(), 0
    for key, conn in connections().items():
        until = parse_dt(conn.get("valid_until"))
        if conn["status"] in ("conectada", "error") and until is not None and until <= now:
            with db.connect() as con:
                con.execute("UPDATE bank_connections SET status = 'caducada', last_error = ? WHERE id = ?",
                            (banking.spanish_message("EXPIRED_SESSION"), conn["id"]))
                _refresh_account_flags(con, key, "caducada")
            changed += 1
    return changed


def _day_text(day: date) -> str:
    text = f"{day.day} {repo.MESES[day.month - 1]}"
    return text if day.year == _today().year else f"{text} {day.year}"


def when_text(dt: datetime | None) -> str:
    """'hoy, 14:30' / 'ayer, 09:10' / '20 dic' ('' si no hay fecha)."""
    if dt is None:
        return ""
    local = dt.astimezone()
    gap = (_today() - local.date()).days
    if gap == 0:
        return f"hoy, {local:%H:%M}"
    if gap == 1:
        return f"ayer, {local:%H:%M}"
    return _day_text(local.date())


def status_view(account_key: str, conn: dict | None = None) -> dict:
    """Estado REAL de la conexión de un banco, listo para pintar.

    `state`: 'sin_conectar' | 'conectada' | 'caducada' | 'error'. Una conexión cuyo permiso
    ya venció cuenta como caducada aunque todavía no se haya apuntado.
    """
    conn = conn if conn is not None else connection(account_key)
    view = {"key": account_key, "name": BANK_NAMES.get(account_key, account_key), "connected": False,
            "state": "sin_conectar", "label": "Sin conectar", "tone": "neutral", "valid_until": None,
            "days_left": None, "expiring": False, "last_sync": None, "last_error": None,
            "aspsp_name": "", "history_from": None, "fed": [], "has_accounts": False,
            "last_sync_text": "", "valid_text": ""}
    if conn is None or not conn.get("session_id"):
        return view
    now = _now()
    until = parse_dt(conn.get("valid_until"))
    state = conn["status"] if conn["status"] in ("conectada", "caducada", "error") else "sin_conectar"
    if until is not None and until <= now:
        state = "caducada"
    accounts = bank_accounts(account_key)
    fed = [a["hucha_account"] for a in accounts if a["hucha_account"]]
    view.update(
        connected=True, valid_until=until.astimezone().date() if until else None,
        days_left=(until - now).days if until else None,
        last_sync=parse_dt(conn.get("last_sync")), last_error=conn.get("last_error") or None,
        aspsp_name=conn.get("aspsp_name") or "", history_from=conn.get("history_from"),
        fed=fed, has_accounts=bool(accounts))
    if state == "conectada" and view["last_error"]:
        state = "error"
    view["state"] = state
    view["label"], view["tone"] = {
        "conectada": ("Conectada", "mint"), "caducada": ("Permiso caducado", "warning"),
        "error": ("Error", "error"), "sin_conectar": ("Sin conectar", "neutral")}[state]
    view["expiring"] = state != "caducada" and view["days_left"] is not None and view["days_left"] < WARN_DAYS
    view["last_sync_text"] = when_text(view["last_sync"])
    if view["valid_until"]:
        verb = "caducó el" if state == "caducada" and until <= now else "caduca el"
        view["valid_text"] = f"{verb} {_day_text(view['valid_until'])}"
    return view


def home_warning() -> dict | None:
    """El aviso (uno solo) para Inicio: permiso caducado, a punto de caducar, o última
    sincronización fallida. None si todo va bien o no hay bancos conectados."""
    try:
        views = [status_view(k, c) for k, c in sorted(connections().items())]
    except Exception:
        return None
    for wanted in ("caducada", "error", "expiring"):
        for v in views:
            href = f"/ajustes/conexion/{v['key']}"
            if wanted == "caducada" and v["state"] == "caducada":
                return {"href": href, "tone": "warning",
                        "text": f"El permiso de {v['name']} ha caducado: sus movimientos ya no se actualizan. Renuévalo."}
            if wanted == "error" and v["state"] == "error":
                return {"href": href, "tone": "warning",
                        "text": f"La última sincronización con {v['name']} ha fallado. Mira qué ha pasado."}
            if wanted == "expiring" and v["state"] == "conectada" and v["expiring"]:
                days = max(0, v["days_left"])
                when = "hoy" if days == 0 else ("mañana" if days == 1 else f"en {days} días")
                return {"href": href, "tone": "warning",
                        "text": f"El permiso de {v['name']} caduca {when}. Renuévalo para no perder la conexión."}
    try:
        reviews = pending_reviews()
    except Exception:
        reviews = []
    if reviews:
        names = sorted({r["target_name"] for r in reviews})
        return {"href": "/banco", "tone": "warning",
                "text": ("Hay un traspaso del banco" if len(reviews) == 1 else f"Hay {len(reviews)} traspasos del banco")
                + f" que no sabemos si ya contaste en el saldo de {' y '.join(names)}. Revísalo."}
    return None


# ───────────────────────── sincronización automática ─────────────────────────

_stop = threading.Event()
_thread: threading.Thread | None = None
TICK_SECONDS = 15 * 60
FIRST_TICK_SECONDS = 90


def due(now: datetime | None = None) -> list[str]:
    """Bancos conectados a los que les toca sincronizar: como mucho cada 6 horas (4 al día)."""
    now = now or _now()
    out = []
    for key, conn in sorted(connections().items()):
        if conn["status"] != "conectada" or not conn.get("session_id"):
            continue
        after = parse_dt(conn.get("next_sync_after"))
        if after is not None and after > now:
            continue
        last = parse_dt(conn.get("last_sync"))
        if last is not None and now - last < SYNC_EVERY:
            continue
        out.append(key)
    return out


def run_due(stop: threading.Event | None = None) -> list[dict]:
    """Una pasada del planificador: caducidades y, sin cabeceras PSU, lo que toque. No lanza.
    `stop` (el del hilo) corta la pasada entre banco y banco cuando la app se está cerrando."""
    reports = []
    try:
        mark_expired()
        if repo.has_demo():
            return reports
        for key in due():
            if stop is not None and stop.is_set():
                break
            reports.append(sync(key, blocking=False))
    except Exception:
        log.exception("fallo en la sincronización automática")
    return reports


def _loop() -> None:
    wait = FIRST_TICK_SECONDS
    while not _stop.wait(wait):
        wait = TICK_SECONDS
        run_due(_stop)


def scheduler_allowed() -> bool:
    return not os.environ.get("HUCHA_OFFLINE") and "PYTEST_CURRENT_TEST" not in os.environ


def start_scheduler() -> bool:
    """Arranca el hilo (daemon) de sincronización. False si no debe correr (tests, sin red) o ya corre."""
    global _thread
    try:
        reclassify_if_needed()          # tras actualizar Hucha: lo ya importado, con las reglas de ahora
    except Exception:
        log.exception("no se ha podido repasar lo ya importado")
    if not scheduler_allowed():
        return False
    if _thread is not None and _thread.is_alive():
        return False
    _stop.clear()
    _thread = threading.Thread(target=_loop, name="hucha-banco", daemon=True)
    _thread.start()
    return True


def stop_scheduler() -> None:
    """Pide al hilo que pare. No espera a una importación en curso (el hilo es daemon)."""
    _stop.set()
