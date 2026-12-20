"""Acceso a datos compartido por todas las pantallas de Hucha.

Reglas de la casa
-----------------
* El dinero es SIEMPRE un entero en céntimos.
* `accounts.balance_cents` es el saldo actual de cada cuenta. Cualquier alta,
  cambio o baja de movimientos pasa por `add_transaction`, `update_transaction`
  y `delete_transaction`, que mantienen ese saldo al día. No escribas en
  `transactions` con SQL directo.
* Signo de `amount_cents`, normalizado según `kind`:
    gasto      -> negativo (sale de `account_id`)
    ingreso    -> positivo
    reembolso  -> positivo (me devuelven dinero: mutua, empresa, Spliiit...)
    traspaso   -> negativo: UNA sola fila; sale de `account_id` y entra en
                  `counterpart_account_id` (que puede ser NULL si el destino no
                  es una cuenta mía). Un traspaso nunca cuenta como gasto ni
                  como ingreso.
* Las funciones aceptan una cuenta como clave ('revolut'), id, nombre
  ('Revolut') o dict; y una categoría como clave ('comida'), id o dict.
* Las fechas se aceptan como `date` o 'AAAA-MM-DD'; los rangos son inclusivos.
* Las funciones de LECTURA son tolerantes (un filtro con una cuenta o una
  categoría que no existe no devuelve filas; una fecha ilegible se ignora),
  para que una ruta pueda pasarles los parámetros de la URL tal cual. Las de
  ESCRITURA lanzan ValueError.
"""
from __future__ import annotations

import calendar
import json
import re
import uuid
from datetime import date, datetime, timedelta, timezone
from typing import Any, Iterable

from . import db, fx

# ───────────────────────── constantes de dominio ─────────────────────────

MESES = ["ene", "feb", "mar", "abr", "may", "jun", "jul", "ago", "sep", "oct", "nov", "dic"]
MESES_LARGOS = ["enero", "febrero", "marzo", "abril", "mayo", "junio", "julio", "agosto",
                "septiembre", "octubre", "noviembre", "diciembre"]

ACCOUNT_KEYS = ("revolut", "swile", "boursobank", "lep", "livret_a")
KINDS = ("gasto", "ingreso", "traspaso", "reembolso")
KIND_LABELS = {"gasto": "Gasto", "ingreso": "Ingreso", "traspaso": "Traspaso", "reembolso": "Reembolso"}
KIND_ICONS = {"gasto": "receipt_long", "ingreso": "payments", "traspaso": "swap_horiz", "reembolso": "undo"}
NO_CATEGORY = "sin_categoria"   # valor especial del filtro `category`

# Suscripciones (su columna `account` guarda el NOMBRE de la cuenta, como siempre)
PAISES = {
    "FR": ("🇫🇷", "Francia"), "ES": ("🇪🇸", "España"), "TR": ("🇹🇷", "Turquía"),
    "AR": ("🇦🇷", "Argentina"), "US": ("🇺🇸", "EE. UU."), "GB": ("🇬🇧", "Reino Unido"),
    "IN": ("🇮🇳", "India"), "BR": ("🇧🇷", "Brasil"), "NG": ("🇳🇬", "Nigeria"),
    "EG": ("🇪🇬", "Egipto"), "PK": ("🇵🇰", "Pakistán"), "UA": ("🇺🇦", "Ucrania"),
    "OT": ("🌍", "Otro"),
}
MONEDAS = ["EUR", "TRY", "ARS", "USD", "GBP", "INR", "BRL", "NGN", "EGP", "PKR", "UAH"]
CUENTAS = ["Revolut", "Boursobank"]            # cuentas desde las que se cobra una suscripción o un plazo
PLATAFORMAS = ["Spliiit", "Sharesub", "Otra"]

DEMO_STATE_KEY = "demo_state"   # ajuste interno de seed.py (ver seed.clear_demo)

_UNSET: Any = object()


def _filters(value: Any) -> bool:
    """¿Es un filtro de verdad? None, '', 'todas' y 'todos' significan «sin filtro»."""
    if value is None:
        return False
    if isinstance(value, str):
        return value.strip().lower() not in ("", "todas", "todos")
    return True


# ───────────────────────── fechas ─────────────────────────

def as_date(value: date | str | None, default: date | None = None) -> date:
    if value is None or value == "":
        return default or date.today()
    if isinstance(value, datetime):
        return value.date()
    if isinstance(value, date):
        return value
    return date.fromisoformat(str(value)[:10])


def _try_date(value: Any) -> date | None:
    """Como as_date, pero None si no hay fecha o no se entiende (para filtros de lectura)."""
    if value is None or value == "":
        return None
    try:
        return as_date(value)
    except (TypeError, ValueError):
        return None


def month_range(day: date | None = None) -> tuple[date, date]:
    """Primer y último día del mes natural de `day` (hoy por defecto)."""
    d = day or date.today()
    return d.replace(day=1), d.replace(day=calendar.monthrange(d.year, d.month)[1])


def add_months(d: date, n: int) -> date:
    total = d.month - 1 + n
    y, m = d.year + total // 12, total % 12 + 1
    return date(y, m, min(d.day, calendar.monthrange(y, m)[1]))


def next_billing(day: int, today: date | None = None) -> date:
    """Próximo cobro de algo que se cobra el día `day` de cada mes (hoy incluido)."""
    today = today or date.today()

    def on(year: int, month: int) -> date:
        return date(year, month, min(day, calendar.monthrange(year, month)[1]))

    d = on(today.year, today.month)
    if d < today:
        y, m = (today.year + 1, 1) if today.month == 12 else (today.year, today.month + 1)
        d = on(y, m)
    return d


def pay_period(today: date | None = None) -> tuple[date, date]:
    """Periodo de nómina en curso: desde el último día de cobro (ajuste `payday`)
    hasta la víspera del siguiente. Úsalo para el «reparto del mes»."""
    today = today or date.today()
    payday = max(1, min(31, get_int("payday", 1)))

    def on(d: date) -> date:
        return d.replace(day=min(payday, calendar.monthrange(d.year, d.month)[1]))

    this = on(today)
    if today >= this:
        start, nxt = this, on(add_months(today.replace(day=1), 1))
    else:
        start, nxt = on(add_months(today.replace(day=1), -1)), this
    return start, nxt - timedelta(days=1)


# ───────────────────────── ajustes ─────────────────────────

def all_settings() -> dict[str, str]:
    """Todos los ajustes MENOS los de acceso (claves `auth_…`: huella de la contraseña,
    código para crearla, firma de dispositivos), que solo lee app/auth.py: así no
    pueden acabar en una plantilla ni en el asistente."""
    with db.connect() as con:
        return {r["key"]: r["value"] for r in con.execute("SELECT key, value FROM settings")
                if not r["key"].startswith("auth_")}


def get_setting(key: str, default: str = "") -> str:
    with db.connect() as con:
        row = con.execute("SELECT value FROM settings WHERE key = ?", (key,)).fetchone()
    return row["value"] if row is not None else default


def set_setting(key: str, value: Any) -> None:
    with db.connect() as con:
        con.execute(
            "INSERT INTO settings (key, value) VALUES (?, ?)"
            " ON CONFLICT(key) DO UPDATE SET value = excluded.value",
            (key, "" if value is None else str(value)),
        )


def get_int(key: str, default: int = 0) -> int:
    try:
        return int(get_setting(key, str(default)) or default)
    except ValueError:
        return default


def get_cents(key: str, default: int = 0) -> int:
    """Ajuste guardado en céntimos (salary_cents, mom_cents, savings_cents...)."""
    return get_int(key, default)


def set_cents(key: str, cents: int) -> None:
    set_setting(key, int(cents))


# ───────────────────────── cuentas y categorías ─────────────────────────

def _account_id(con, ref: Any) -> int:
    if isinstance(ref, dict):
        ref = ref.get("id") or ref.get("key")
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        row = con.execute("SELECT id FROM accounts WHERE id = ?", (int(ref),)).fetchone()
    else:
        row = con.execute(
            "SELECT id FROM accounts WHERE key = ? OR lower(name) = lower(?)", (str(ref).lower(), str(ref))
        ).fetchone()
    if row is None:
        raise ValueError(f"cuenta desconocida: {ref!r}")
    return row["id"]


def _category_id(con, ref: Any) -> int | None:
    if ref is None or ref == "":
        return None
    if isinstance(ref, dict):
        ref = ref.get("id") or ref.get("key")
    if isinstance(ref, int) or (isinstance(ref, str) and ref.isdigit()):
        row = con.execute("SELECT id FROM categories WHERE id = ?", (int(ref),)).fetchone()
    else:
        row = con.execute("SELECT id FROM categories WHERE key = ?", (str(ref).lower(),)).fetchone()
    if row is None:
        raise ValueError(f"categoría desconocida: {ref!r}")
    return row["id"]


def _find_account(con, ref: Any) -> int | None:
    """Id de la cuenta o None si no existe (lecturas: no lanza)."""
    try:
        return _account_id(con, ref)
    except (TypeError, ValueError, OverflowError):
        return None


def _find_category(con, ref: Any) -> int | None:
    try:
        return _category_id(con, ref)
    except (TypeError, ValueError, OverflowError):
        return None


def _demo_state(con) -> dict | None:
    """Lo que seed.load_demo dejó apuntado para poder deshacer el ejemplo (None si no hay)."""
    row = con.execute("SELECT value FROM settings WHERE key = ?", (DEMO_STATE_KEY,)).fetchone()
    if row is None or not row["value"]:
        return None
    try:
        state = json.loads(row["value"])
    except ValueError:
        return None
    return state if isinstance(state, dict) else None


def _save_demo_state(con, state: dict) -> None:
    con.execute("UPDATE settings SET value = ? WHERE key = ?", (json.dumps(state), DEMO_STATE_KEY))


def accounts(kind: str | None = None) -> list[dict]:
    """Todas las cuentas en su orden; `kind` filtra ('pago','tickets','nomina','ahorro')."""
    sql, args = "SELECT * FROM accounts", []
    if kind:
        sql, args = sql + " WHERE kind = ?", [kind]
    with db.connect() as con:
        return [dict(r) for r in con.execute(sql + " ORDER BY sort, id", args)]


def account(ref: Any) -> dict | None:
    with db.connect() as con:
        try:
            acc_id = _account_id(con, ref)
        except ValueError:
            return None
        return dict(con.execute("SELECT * FROM accounts WHERE id = ?", (acc_id,)).fetchone())


def accounts_by_key() -> dict[str, dict]:
    return {a["key"]: a for a in accounts()}


_ACCOUNT_FIELDS = {"name", "balance_cents", "monthly_allowance_cents", "connection",
                   "connection_status", "last_sync", "sort"}


def update_account(ref: Any, **fields: Any) -> None:
    """Cambia campos de una cuenta (name, balance_cents, monthly_allowance_cents,
    connection, connection_status, last_sync, sort). Para corregir un saldo a
    mano usa `set_balance`.

    Fijar `balance_cents` mientras hay datos de ejemplo deja la cuenta «fijada»:
    ese saldo es el real y `seed.clear_demo()` ya no le resta nada."""
    bad = set(fields) - _ACCOUNT_FIELDS
    if bad:
        raise ValueError(f"campos no editables: {sorted(bad)}")
    if not fields:
        return
    if "balance_cents" in fields:
        fields["balance_cents"] = int(fields["balance_cents"])
    with db.connect() as con:
        acc_id = _account_id(con, ref)
        sets = ", ".join(f"{k} = ?" for k in fields)
        con.execute(f"UPDATE accounts SET {sets} WHERE id = ?", (*fields.values(), acc_id))
        if "balance_cents" in fields:
            state = _demo_state(con)
            if state is not None:
                key = con.execute("SELECT key FROM accounts WHERE id = ?", (acc_id,)).fetchone()["key"]
                pinned = list(state.get("pinned") or [])
                if key not in pinned:
                    state["pinned"] = pinned + [key]
                    _save_demo_state(con, state)


def set_balance(ref: Any, cents: int) -> None:
    """Fija el saldo actual de una cuenta sin crear ningún movimiento. Es el
    saldo REAL que ve el usuario en su banco: borrar después los datos de
    ejemplo no lo toca."""
    update_account(ref, balance_cents=int(cents))


def categories() -> list[dict]:
    with db.connect() as con:
        return [dict(r) for r in con.execute("SELECT * FROM categories ORDER BY sort, id")]


def category(ref: Any) -> dict | None:
    with db.connect() as con:
        try:
            cat_id = _category_id(con, ref)
        except ValueError:
            return None
        if cat_id is None:
            return None
        return dict(con.execute("SELECT * FROM categories WHERE id = ?", (cat_id,)).fetchone())


def set_category_limit(ref: Any, cents: int | None) -> None:
    """Límite mensual de una categoría; None o 0 lo quita. Un límite puesto
    aquí es del usuario: borrar los datos de ejemplo no lo toca."""
    with db.connect() as con:
        cat_id = _category_id(con, ref)
        if cat_id is None:
            raise ValueError("falta la categoría")
        con.execute("UPDATE categories SET monthly_limit_cents = ? WHERE id = ?",
                    (int(cents) if cents else None, cat_id))
        state = _demo_state(con)
        if state is not None and state.get("limits"):
            key = con.execute("SELECT key FROM categories WHERE id = ?", (cat_id,)).fetchone()["key"]
            limits = state["limits"]
            if key in limits:                        # dict {clave: céntimos} (o lista antigua de claves)
                if isinstance(limits, dict):
                    limits.pop(key)
                else:
                    state["limits"] = [k for k in limits if k != key]
                _save_demo_state(con, state)


# ───────────────────────── movimientos ─────────────────────────

_TX_SELECT = """
SELECT t.*, a.key AS account_key, a.name AS account_name, a.kind AS account_kind,
       b.key AS counterpart_key, b.name AS counterpart_name, b.kind AS counterpart_kind,
       c.key AS category_key, c.name AS category_name, c.icon AS category_icon, c.color AS category_color
FROM transactions t
JOIN accounts a ON a.id = t.account_id
LEFT JOIN accounts b ON b.id = t.counterpart_account_id
LEFT JOIN categories c ON c.id = t.category_id
"""


def _withdrawal_link(external_id: Any) -> tuple[str | None, int | None]:
    """('retirada' | 'reembolso', id de la retirada) si el movimiento está enlazado a una
    retirada del ahorro por su external_id; (None, None) si no."""
    parts = str(external_id or "").split(":")
    if parts[0] in ("retirada", "reembolso") and len(parts) >= 2 and parts[1].isdigit():
        return parts[0], int(parts[1])
    return None, None


def _decorate(row, perspective: int | None = None) -> dict:
    t = dict(row)
    t["day"] = date.fromisoformat(t["date"])
    t["withdrawal_link"], t["withdrawal_id"] = _withdrawal_link(t.get("external_id"))
    t["is_transfer"] = t["kind"] == "traspaso"
    # Columnas añadidas después: category_source (None | 'manual' | 'regla' | 'claude'),
    # raw_description (texto original del banco; None si se escribió a mano) y pending.
    t["category_source"] = t.get("category_source")
    t["raw_description"] = t.get("raw_description")
    t["pending"] = bool(t.get("pending"))
    incoming = perspective is not None and t["counterpart_account_id"] == perspective \
        and t["account_id"] != perspective
    # Importe visto desde la cuenta filtrada: un traspaso que ENTRA es positivo.
    t["signed_cents"] = -t["amount_cents"] if incoming else t["amount_cents"]
    if t["is_transfer"]:
        # Sin contrapartida: dinero propio que va a (importe negativo) o viene de (positivo) una
        # cuenta o bolsillo que Hucha no lleva. Así los guarda la importación del banco.
        if not t["counterpart_account_id"] and t["amount_cents"] > 0:
            t["transfer_label"] = f'fuera → {t["account_name"]}'
        else:
            t["transfer_label"] = f'{t["account_name"]} → {t["counterpart_name"] or "fuera"}'
    else:
        t["transfer_label"] = None
    t["title"] = t["description"] or t["transfer_label"] or KIND_LABELS[t["kind"]]
    t["icon"] = "swap_horiz" if t["is_transfer"] else (t["category_icon"] or KIND_ICONS[t["kind"]])
    t["kind_label"] = KIND_LABELS[t["kind"]]
    t["salary_phrase"] = None      # lo rellena _tag_salary: la frase del ajuste `salary_match` con la que coincide
    return t


def _tx_where(con, account=None, category=None, kind=None, search=None, start=None, end=None,
              demo=None) -> tuple[str, list, int | None]:
    """Condición WHERE de los filtros de lectura. Es tolerante: una cuenta o una
    categoría que no existe da «ninguna fila» y una fecha ilegible se ignora."""
    where, args, perspective = [], [], None
    if _filters(account):
        perspective = _find_account(con, account)
        if perspective is None:
            where.append("0")
        else:
            where.append("(t.account_id = ? OR t.counterpart_account_id = ?)")
            args += [perspective, perspective]
    if _filters(category):
        if category == NO_CATEGORY:
            where.append("t.category_id IS NULL AND t.kind = 'gasto'")
        else:
            category_id = _find_category(con, category)
            if category_id is None:
                where.append("0")
            else:
                where.append("t.category_id = ?")
                args.append(category_id)
    if _filters(kind):
        kinds = [kind] if isinstance(kind, str) else [k for k in kind if _filters(k)]
        if kinds:
            where.append(f"t.kind IN ({','.join('?' * len(kinds))})")
            args += [str(k).strip().lower() for k in kinds]
    term = db.norm_text(search).strip() if search else ""
    if term:
        # Sin distinguir mayúsculas ni acentos, y con % y _ como caracteres normales
        like = "%" + term.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_") + "%"
        columns = ("t.description", "IFNULL(t.note,'')", "IFNULL(c.name,'')", "a.name", "IFNULL(b.name,'')")
        where.append("(" + " OR ".join(f"norm({col}) LIKE ? ESCAPE '\\'" for col in columns) + ")")
        args += [like] * len(columns)
    first, last = _try_date(start), _try_date(end)
    if first:
        where.append("t.date >= ?")
        args.append(first.isoformat())
    if last:
        where.append("t.date <= ?")
        args.append(last.isoformat())
    if demo is not None:
        where.append("t.is_demo = ?")
        args.append(1 if demo else 0)
    return (" WHERE " + " AND ".join(where)) if where else "", args, perspective


def transactions(account: Any = None, category: Any = None, kind: str | Iterable[str] | None = None,
                 search: str | None = None, start: date | str | None = None,
                 end: date | str | None = None, limit: int | None = None, offset: int = 0) -> list[dict]:
    """Movimientos, del más reciente al más antiguo.

    Cada dict lleva las columnas de la tabla más: `day` (date), `account_key`,
    `account_name`, `counterpart_key`, `counterpart_name`, `category_key`,
    `category_name`, `category_icon`, `category_color`, `is_transfer`,
    `transfer_label` ('Boursobank → Revolut'), `title`, `icon`, `kind_label` y
    `signed_cents` (el importe visto desde la cuenta filtrada con `account`:
    un traspaso entrante sale en positivo; sin filtro es `amount_cents`).

    Si el movimiento pertenece a una retirada del ahorro lleva además
    `withdrawal_id` y `withdrawal_link` ('retirada' = el traspaso, 'reembolso'
    = dinero devuelto); si no, ambos son None.

    Filtros: `account` incluye los traspasos que salen de ella o entran en
    ella; `category` admite repo.NO_CATEGORY para los gastos sin categoría;
    `kind` puede ser uno o varios; `search` busca en descripción, nota,
    categoría y cuentas sin distinguir mayúsculas ni acentos. None, '',
    'todas' y 'todos' significan «sin filtro» en los tres. Nunca lanza por un
    filtro: cuenta o categoría desconocida = lista vacía; fecha ilegible = sin
    ese límite.
    """
    with db.connect() as con:
        where, args, perspective = _tx_where(con, account, category, kind, search, start, end)
        sql = _TX_SELECT + where + " ORDER BY t.date DESC, (t.day_order IS NULL) DESC, t.day_order DESC, t.id DESC"
        if limit is not None:
            sql += " LIMIT ? OFFSET ?"
            args += [int(limit), int(offset)]
        rows = [_decorate(r, perspective) for r in con.execute(sql, args)]
    return _tag_salary(rows)


def count_transactions(account: Any = None, category: Any = None, kind: Any = None,
                       search: str | None = None, start: Any = None, end: Any = None) -> int:
    with db.connect() as con:
        where, args, _ = _tx_where(con, account, category, kind, search, start, end)
        sql = ("SELECT COUNT(*) FROM transactions t JOIN accounts a ON a.id = t.account_id"
               " LEFT JOIN accounts b ON b.id = t.counterpart_account_id"
               " LEFT JOIN categories c ON c.id = t.category_id" + where)
        return con.execute(sql, args).fetchone()[0]


def transaction(tx_id: int) -> dict | None:
    with db.connect() as con:
        row = con.execute(_TX_SELECT + " WHERE t.id = ?", (tx_id,)).fetchone()
    return _tag_salary([_decorate(row)])[0] if row else None


def _normalize_amount(kind: str, amount_cents: int) -> int:
    amount = abs(int(amount_cents))
    return amount if kind in ("ingreso", "reembolso") else -amount


def _apply_balance(con, account_id: int, counterpart_id: int | None, kind: str,
                   amount_cents: int, sign: int) -> None:
    con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
                (sign * amount_cents, account_id))
    if kind == "traspaso" and counterpart_id:
        con.execute("UPDATE accounts SET balance_cents = balance_cents - ? WHERE id = ?",
                    (sign * amount_cents, counterpart_id))


def _effect(account_id: int, counterpart_id: int | None, kind: str, amount_cents: int,
            applied: int | None) -> dict[int, int]:
    """{cuenta: céntimos} que un movimiento ha sumado de verdad a los saldos.

    `applied` es la columna `balance_applied`: None = fila normal (los dos lados);
    en una fila importada del banco, 1 = solo la cuenta `account_id`, 2 = solo la
    contrapartida, y cualquier otro valor (0, -1, -2) = ningún saldo."""
    out: dict[int, int] = {}
    if applied is None or applied == 1:
        out[account_id] = amount_cents
    if kind == "traspaso" and counterpart_id and (applied is None or applied == 2):
        out[counterpart_id] = out.get(counterpart_id, 0) - amount_cents
    return out


def _move_balances(con, effect: dict[int, int], sign: int) -> None:
    for acc_id, cents in effect.items():
        if cents:
            con.execute("UPDATE accounts SET balance_cents = balance_cents + ? WHERE id = ?",
                        (sign * cents, acc_id))


MANUAL_BALANCE_KEY = "ajustes_saldo_{}"      # cuándo se puso a mano el saldo de una cuenta (lo escribe Ajustes)


def _hand_side(con, account_id: int, external_id: Any, day: str) -> int:
    """Qué hacer con el saldo de la cuenta `account_id` cuando el dueño convierte un movimiento
    IMPORTADO del banco en un traspaso con ella: 1 = sumarlo; -1 = por decidir (el movimiento
    es del mismo día en que se puso ese saldo a mano o se conectó el banco); 0 = no tocarlo
    (la cuenta la alimenta el banco, o el saldo que hay ya incluía ese movimiento)."""
    acc = con.execute("SELECT key FROM accounts WHERE id = ?", (account_id,)).fetchone()
    if acc is None:
        return 0
    if con.execute("SELECT 1 FROM bank_accounts WHERE hucha_account = ?", (acc["key"],)).fetchone():
        return 0
    days = []
    row = con.execute("SELECT value FROM settings WHERE key = ?", (MANUAL_BALANCE_KEY.format(acc["key"]),)).fetchone()
    try:
        if row and row["value"]:
            days.append(datetime.fromisoformat(row["value"]).date())
    except ValueError:
        pass
    parts = str(external_id or "").split(":")
    if len(parts) >= 3:
        # Dos bancos del mismo titular pueden compartir ese trozo del id: vale la conexión más
        # reciente (lo anterior a ella ya estaba dentro del saldo que se puso a mano).
        conn = con.execute(
            "SELECT MAX(c.created_at) AS created_at FROM bank_accounts b JOIN bank_connections c ON c.id = b.connection_id"
            " WHERE substr(b.identification_hash, 1, 16) = ?", (parts[1],)).fetchone()
        try:
            if conn and conn["created_at"]:
                days.append(datetime.fromisoformat(conn["created_at"]).replace(tzinfo=timezone.utc)
                            .astimezone().date())
        except ValueError:
            pass
    if not days:
        return 0
    try:
        moved = date.fromisoformat(str(day)[:10])
    except ValueError:
        return 0
    reference = max(days)
    return 1 if moved > reference else (-1 if moved == reference else 0)


BANK_TWIN_DAYS = 3      # margen para reconocer en un traspaso del banco el que el dueño apunta a mano


BANK_TWIN_TEXT = "El banco ya ha traído ese traspaso: ya está contado, no hace falta apuntarlo."


def _bank_fed(con, account_id: Any) -> bool:
    """¿Los movimientos de esa cuenta los trae un banco conectado?"""
    return account_id is not None and con.execute(
        "SELECT 1 FROM bank_accounts b JOIN accounts a ON a.key = b.hucha_account WHERE a.id = ?",
        (account_id,)).fetchone() is not None


def _bank_twin(con, source_id: int, dest_id: int, cents: int, day: str):
    """El traspaso que el BANCO ya trajo entre una libreta de ahorro y otra cuenta (mismas dos
    cuentas, mismo sentido, mismo importe, a 3 días): es el
    mismo dinero que el dueño apunta ahora a mano (una retirada, una aportación) y no debe
    contarse dos veces. None si no hay ninguno, o si ninguna de las dos cuentas es de ahorro.
    (Al revés, primero a mano y luego el banco, lo resuelve bank_sync._adopt.)

    Cada fila del banco responde por UN apunte a mano: la que ya se usó (`bank_claim`) o la que
    ya es un apunte del dueño adoptado por el banco (`bank_auto = 'manual'`) no vale para otro."""
    kinds = {r["id"]: r["kind"] for r in con.execute(
        "SELECT id, kind FROM accounts WHERE id IN (?, ?)", (source_id, dest_id))}
    if "ahorro" not in kinds.values():
        return None
    try:
        when = date.fromisoformat(str(day)[:10])
    except ValueError:
        return None
    return con.execute(
        "SELECT * FROM transactions WHERE kind = 'traspaso' AND pending = 0 AND is_demo = 0"
        " AND external_id LIKE 'eb:%' AND account_id = ? AND counterpart_account_id = ? AND amount_cents = ?"
        " AND bank_claim IS NULL AND IFNULL(bank_auto, '') != 'manual'"
        " AND date BETWEEN ? AND ? ORDER BY ABS(julianday(date) - julianday(?)), id",
        (source_id, dest_id, -abs(cents), (when - timedelta(days=BANK_TWIN_DAYS)).isoformat(),
         (when + timedelta(days=BANK_TWIN_DAYS)).isoformat(), when.isoformat())).fetchone()


def _insert_tx(con, account, amount_cents, description="", when=None, kind="gasto", category=None,
               counterpart=None, note=None, external_id=None, is_demo=False,
               adjust_balance=True) -> int:
    if kind not in KINDS:
        raise ValueError(f"tipo de movimiento desconocido: {kind!r}")
    account_id = _account_id(con, account)
    counterpart_id = None
    if kind == "traspaso":
        category = None
        if counterpart not in (None, ""):
            counterpart_id = _account_id(con, counterpart)
            if counterpart_id == account_id:
                raise ValueError("un traspaso necesita dos cuentas distintas")
    amount = _normalize_amount(kind, amount_cents)
    if amount == 0:
        raise ValueError("el importe no puede ser cero")
    tx_id = con.execute(
        "INSERT INTO transactions (account_id, date, description, amount_cents, category_id, kind,"
        " counterpart_account_id, note, external_id, is_demo) VALUES (?,?,?,?,?,?,?,?,?,?)",
        (account_id, as_date(when).isoformat(), (description or "").strip(), amount,
         _category_id(con, category), kind, counterpart_id, (note or "").strip() or None,
         external_id or None, 1 if is_demo else 0),
    ).lastrowid
    if adjust_balance:
        _apply_balance(con, account_id, counterpart_id, kind, amount, +1)
    return tx_id


def _delete_tx(con, tx_id: int, adjust_balance: bool = True) -> bool:
    row = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if row is None:
        return False
    if adjust_balance:
        # Solo se deshace lo que este movimiento sumó de verdad: una fila importada del banco
        # no movió el saldo de la cuenta del banco (lo fija el banco) y solo a veces el de la
        # cuenta llevada a mano del otro lado (columna balance_applied).
        _move_balances(con, _effect(row["account_id"], row["counterpart_account_id"], row["kind"],
                                    row["amount_cents"], row["balance_applied"]), -1)
    # Un movimiento importado del banco que se borra a mano no debe volver en la
    # siguiente sincronización: su id queda apuntado en bank_ignored (app/bank_sync.py).
    if str(row["external_id"] or "").startswith(("eb:", "ebp:", "sw:", "swp:")):   # banco y Swile
        con.execute("INSERT OR IGNORE INTO bank_ignored (external_id, reason) VALUES (?, 'borrado')",
                    (row["external_id"],))
    con.execute("DELETE FROM transactions WHERE id = ?", (tx_id,))
    return True


def _update_tx(con, tx_id: int, fields: dict) -> bool:
    old = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
    if old is None:
        return False
    allowed = {"account", "when", "date", "description", "amount_cents", "category", "kind",
               "counterpart", "note"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"campos no editables: {sorted(bad)}")
    kind = fields.get("kind", old["kind"])
    if kind not in KINDS:
        raise ValueError(f"tipo de movimiento desconocido: {kind!r}")
    account_id = _account_id(con, fields["account"]) if "account" in fields else old["account_id"]
    when = fields.get("when", fields.get("date", old["date"]))
    counterpart_id = old["counterpart_account_id"]
    if "counterpart" in fields:
        counterpart_id = _account_id(con, fields["counterpart"]) if fields["counterpart"] not in (None, "") else None
    category_id = _category_id(con, fields["category"]) if "category" in fields else old["category_id"]
    if kind == "traspaso":
        category_id = None
        if counterpart_id == account_id:
            raise ValueError("un traspaso necesita dos cuentas distintas")
    else:
        counterpart_id = None
    amount = _normalize_amount(kind, fields.get("amount_cents", old["amount_cents"]))
    if kind == "traspaso" and counterpart_id is None and old["kind"] == "traspaso" \
            and old["counterpart_account_id"] is None and old["amount_cents"] > 0:
        amount = abs(amount)              # traspaso que ENTRA desde fuera: sigue entrando
    if amount == 0:
        raise ValueError("el importe no puede ser cero")
    note = fields["note"] if "note" in fields else old["note"]
    day = as_date(when).isoformat()
    applied = old["balance_applied"]
    if applied is not None and kind != "traspaso" and old["kind"] == "traspaso" \
            and old["counterpart_account_id"] and account_id == old["account_id"] \
            and not _bank_fed(con, old["account_id"]) and _bank_fed(con, old["counterpart_account_id"]):
        # Fila del banco guardada como traspaso DESDE una cuenta llevada a mano (la libreta) HACIA
        # la cuenta del banco, y el dueño dice que no era un traspaso: es un ingreso (o reembolso)
        # de la cuenta del banco, que es donde entró el dinero; nunca de la libreta. Vuelve a su
        # cuenta y se deshace lo que hubiera restado a la libreta (new_applied queda en 0).
        account_id = old["counterpart_account_id"]
    if applied is not None:
        # Fila importada del banco: el saldo de la cuenta del banco nunca se toca desde aquí.
        # El lado llevado a mano conserva lo que tenía si sigue siendo el mismo; si el dueño la
        # convierte en un traspaso con otra cuenta, esa se ajusta solo si es a mano y el
        # movimiento es posterior a cuando se puso su saldo (ver _hand_side).
        new_applied = 0
        if abs(applied) == 1 and account_id == old["account_id"]:
            new_applied = applied
        elif kind == "traspaso" and counterpart_id:
            if abs(applied) == 2 and old["kind"] == "traspaso" and counterpart_id == old["counterpart_account_id"]:
                new_applied = applied
            else:
                new_applied = 2 * _hand_side(con, counterpart_id, old["external_id"], day)
                if not new_applied and account_id != old["account_id"]:
                    # Un abono del banco que el dueño convierte en «viene de mi libreta»: la cuenta
                    # llevada a mano es ahora el ORIGEN (`account_id`). Misma regla, ese lado.
                    new_applied = _hand_side(con, account_id, old["external_id"], day)
        applied_after: int | None = new_applied
    else:
        applied_after = None
    _move_balances(con, _effect(old["account_id"], old["counterpart_account_id"], old["kind"],
                                old["amount_cents"], applied), -1)
    con.execute(
        "UPDATE transactions SET account_id = ?, date = ?, description = ?, amount_cents = ?,"
        " category_id = ?, kind = ?, counterpart_account_id = ?, note = ?, balance_applied = ? WHERE id = ?",
        (account_id, day,
         (fields.get("description", old["description"]) or "").strip(), amount, category_id, kind,
         counterpart_id, (note or "").strip() or None, applied_after, tx_id),
    )
    _move_balances(con, _effect(account_id, counterpart_id, kind, amount, applied_after), +1)
    return True


def add_transaction(account: Any, amount_cents: int, description: str = "",
                    when: date | str | None = None, kind: str = "gasto", category: Any = None,
                    counterpart: Any = None, note: str | None = None, external_id: str | None = None,
                    is_demo: bool = False, adjust_balance: bool = True) -> int:
    """Crea un movimiento y devuelve su id.

    El signo de `amount_cents` da igual: se normaliza según `kind` (ver la
    cabecera del módulo). Para un traspaso, `account` es el origen y
    `counterpart` el destino; se guarda UNA fila y se ajustan los dos saldos.
    `adjust_balance=False` sirve para importar histórico cuando el saldo de la
    cuenta ya es el real (no toca saldos).
    Lanza ValueError si la cuenta, la categoría o el tipo no existen, si el
    importe es 0 o si un traspaso tiene el mismo origen y destino.
    """
    with db.connect() as con:
        if kind == "traspaso" and counterpart not in (None, "") and not is_demo and adjust_balance \
                and (not external_id or str(external_id).startswith("manual:")) and abs(int(amount_cents)):
            # Un traspaso con el ahorro que el banco ya trajo: es el mismo dinero. No se crea
            # otra fila ni se mueve otra vez el saldo: la del banco queda como la suya.
            twin = _bank_twin(con, _account_id(con, account), _account_id(con, counterpart),
                              amount_cents, as_date(when).isoformat())
            if twin is not None:
                con.execute("UPDATE transactions SET bank_claim = 'traspaso', note = IFNULL(note, ?) WHERE id = ?",
                            ((note or "").strip() or None, twin["id"]))
                return twin["id"]
        return _insert_tx(con, account, amount_cents, description, when, kind, category,
                          counterpart, note, external_id, is_demo, adjust_balance)


def bank_twin(source: Any, destination: Any, amount_cents: int, when: date | str | None = None) -> dict | None:
    """El traspaso que el banco YA trajo entre esas dos cuentas (una de ahorro), con ese importe
    y a 3 días como mucho, y que aún no responde por ningún apunte a mano; None si no lo hay.
    Para avisar ANTES de guardar («El banco ya ha traído ese traspaso»): `add_transaction` /
    `add_transfer` tampoco crean otra fila en ese caso (devuelven el id de la del banco)."""
    with db.connect() as con:
        try:
            row = _bank_twin(con, _account_id(con, source), _account_id(con, destination),
                             abs(int(amount_cents)), as_date(when).isoformat())
        except (ValueError, TypeError):
            return None
        return dict(row) if row is not None else None


def add_transfer(source: Any, destination: Any, amount_cents: int, when: date | str | None = None,
                 description: str = "", note: str | None = None, is_demo: bool = False) -> int:
    """Atajo de `add_transaction(kind='traspaso')`: de `source` a `destination`."""
    return add_transaction(source, amount_cents, description, when, "traspaso",
                           counterpart=destination, note=note, is_demo=is_demo)


_LINKED_EDIT = "Este movimiento pertenece a una retirada del ahorro: cámbialo desde Ahorro."
_PENDING_EDIT = "Este movimiento aún está pendiente en el banco: solo se puede cambiar su categoría."


def _linked_withdrawal(con, row) -> tuple[str | None, Any]:
    """(tipo de enlace, fila de la retirada) de un movimiento; (None, None) si no está enlazado."""
    link, wd_id = _withdrawal_link(row["external_id"])
    if link is None:
        return None, None
    w = con.execute("SELECT * FROM savings_withdrawals WHERE id = ?", (wd_id,)).fetchone()
    return (link, w) if w is not None else (None, None)


def _claimed_withdrawal(con, row):
    """La retirada apuntada a mano por la que responde esta fila del banco (`bank_claim`
    'retirada:<id>': el banco ya había traído el traspaso cuando el dueño la apuntó); None si no."""
    claim = str(row["bank_claim"] or "")
    if not claim.startswith("retirada:"):
        return None
    try:
        return con.execute("SELECT * FROM savings_withdrawals WHERE id = ?", (int(claim.split(":")[1]),)).fetchone()
    except ValueError:
        return None


def _drop_withdrawal(con, wd_id: int) -> None:
    """Quita una retirada cuyo traspaso desaparece: sus reembolsos se quedan como movimientos
    normales (ese dinero entró de verdad)."""
    con.execute("UPDATE transactions SET external_id = NULL WHERE external_id LIKE ?", (f"reembolso:{wd_id}:%",))
    con.execute("DELETE FROM savings_withdrawals WHERE id = ?", (wd_id,))


def _refunded_at(w, received: int, moved_from: str | None = None, moved_to: str | None = None):
    """Fecha de «reembolsado» de una retirada tras cambiar lo recibido."""
    if received <= 0 or received < w["refund_expected_cents"]:
        return None
    if w["refunded_at"] is None or w["refunded_at"] == moved_from:
        return moved_to or w["refunded_at"] or date.today().isoformat()
    return w["refunded_at"]


def update_transaction(tx_id: int, **fields: Any) -> bool:
    """Edita un movimiento manteniendo los saldos: deshace el efecto antiguo y
    aplica el nuevo. Campos: account, when (o date), description, amount_cents,
    category (None la quita), kind, counterpart, note. Devuelve False si no existe.

    Movimientos enlazados a una retirada del ahorro (`withdrawal_id`): se puede
    cambiar fecha, importe, descripción y nota, y la retirada se actualiza sola
    (importe y fecha del traspaso; lo recibido si es un reembolso). Cambiar el
    tipo, o la cuenta de origen del traspaso, lanza ValueError: eso se hace
    desde la retirada (`update_withdrawal` / `delete_withdrawal`)."""
    with db.connect() as con:
        old = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if old is None:
            return False
        if old["pending"] and set(fields) - {"category"}:
            # El banco lo borra y lo vuelve a poner en cada sincronización hasta asentarlo.
            raise ValueError(_PENDING_EDIT)
        link, w = _linked_withdrawal(con, old)
        if link:
            if fields.get("kind", old["kind"]) != old["kind"]:
                raise ValueError(_LINKED_EDIT)
            if link == "retirada" and "account" in fields \
                    and _account_id(con, fields["account"]) != old["account_id"]:
                raise ValueError(_LINKED_EDIT)
        _update_tx(con, tx_id, fields)
        claimed = _claimed_withdrawal(con, old)
        if claimed is not None:
            # Fila del banco que hace de traspaso de una retirada apuntada a mano: la retirada la
            # sigue (importe y fecha); si deja de ser un traspaso desde esa libreta, ya no hay
            # dinero detrás de la retirada y se quita (sus reembolsos se quedan como movimientos).
            new = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if new["kind"] == "traspaso" and new["account_id"] == claimed["account_id"]:
                con.execute("UPDATE savings_withdrawals SET amount_cents = ?, date = ? WHERE id = ?",
                            (abs(new["amount_cents"]), new["date"], claimed["id"]))
            else:
                _drop_withdrawal(con, claimed["id"])
                con.execute("UPDATE transactions SET bank_claim = NULL WHERE id = ?", (tx_id,))
        if link:
            new = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
            if link == "retirada":
                con.execute("UPDATE savings_withdrawals SET amount_cents = ?, date = ? WHERE id = ?",
                            (abs(new["amount_cents"]), new["date"], w["id"]))
            else:
                received = max(0, w["refund_received_cents"] + new["amount_cents"] - old["amount_cents"])
                con.execute(
                    "UPDATE savings_withdrawals SET refund_received_cents = ?, refunded_at = ? WHERE id = ?",
                    (received, _refunded_at(w, received, old["date"], new["date"]), w["id"]))
        return True


def delete_transaction(tx_id: int, adjust_balance: bool = True) -> bool:
    """Borra un movimiento y deshace su efecto en los saldos. False si no existía.

    Si el movimiento está enlazado a una retirada del ahorro, la retirada se
    mantiene coherente: borrar un reembolso lo descuenta de lo recibido (la
    retirada vuelve a «pendiente» o «parcial»); borrar el traspaso de la
    retirada borra también la retirada, y sus reembolsos se quedan como
    movimientos normales (ese dinero entró de verdad). Para borrar una retirada
    con todo lo suyo usa `delete_withdrawal`."""
    with db.connect() as con:
        row = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if row is None:
            return False
        link, w = _linked_withdrawal(con, row)
        if link == "reembolso":
            received = max(0, w["refund_received_cents"] - row["amount_cents"])
            con.execute(
                "UPDATE savings_withdrawals SET refund_received_cents = ?, refunded_at = ? WHERE id = ?",
                (received, _refunded_at(w, received), w["id"]))
        elif link == "retirada":
            _drop_withdrawal(con, w["id"])
        claimed = _claimed_withdrawal(con, row)
        if claimed is not None:              # la fila del banco que hacía de traspaso de una retirada
            _drop_withdrawal(con, claimed["id"])
        return _delete_tx(con, tx_id, adjust_balance)


# ───────────────────────── totales de gasto ─────────────────────────

def _range(start, end) -> tuple[str, str]:
    """Rango de los totales. Sin fechas: el mes natural en curso. Con una sola,
    el otro extremo queda abierto (`start` solo = desde ese día en adelante;
    `end` solo = todo lo anterior hasta ese día). Una fecha ilegible cuenta
    como no dada."""
    first, last = _try_date(start), _try_date(end)
    if first is None and last is None:
        first, last = month_range()
    return (first.isoformat() if first else "0001-01-01"), (last.isoformat() if last else "9999-12-31")


def spend_breakdown(start: Any = None, end: Any = None, account: Any = None, category: Any = None) -> dict:
    """De dónde sale el «gastado» de un periodo (sin fechas, el mes natural en curso):
    {'gross_cents': suma de los gastos, 'refunds_cents': suma de los reembolsos,
     'spent_cents': max(0, gastos − reembolsos)}.

    REGLA DE TODA LA APP: un reembolso (`kind='reembolso'`: la devolución de una compra, lo
    que te devuelven de una retirada del ahorro o la parte de otros en una suscripción
    compartida) RESTA del gasto del periodo en el que llega (su propia fecha, no la de la
    compra), en su cuenta y en su categoría. Ningún total baja de cero: si en un periodo te
    devuelven más de lo que gastas, el gastado es 0. Los traspasos no cuentan y los
    pendientes del banco (`pending = 1`) tampoco, ni como gasto ni como reembolso.
    Con `category=NO_CATEGORY` los reembolsos que cuentan son los que no tienen categoría."""
    s, e = _range(start, end)
    out = {"gross_cents": 0, "refunds_cents": 0, "spent_cents": 0}
    with db.connect() as con:
        cond, args = "t.pending = 0 AND t.date >= ? AND t.date <= ?", [s, e]
        if _filters(account):
            account_id = _find_account(con, account)
            if account_id is None:
                return out
            cond += " AND t.account_id = ?"
            args.append(account_id)
        if _filters(category):
            if category == NO_CATEGORY:
                cond += " AND t.category_id IS NULL"
            else:
                category_id = _find_category(con, category)
                if category_id is None:
                    return out
                cond += " AND t.category_id = ?"
                args.append(category_id)
        row = con.execute(
            "SELECT IFNULL(SUM(CASE WHEN t.kind = 'gasto' THEN -t.amount_cents END), 0) AS gross,"
            " IFNULL(SUM(CASE WHEN t.kind = 'reembolso' THEN t.amount_cents END), 0) AS refunds"
            f" FROM transactions t WHERE t.kind IN ('gasto', 'reembolso') AND {cond}", args).fetchone()
    out["gross_cents"], out["refunds_cents"] = row["gross"], row["refunds"]
    out["spent_cents"] = max(0, row["gross"] - row["refunds"])
    return out


def spend_total(start: Any = None, end: Any = None, account: Any = None, category: Any = None) -> int:
    """Gastado (en positivo) entre dos fechas; sin fechas, el mes natural en curso: los
    gastos MENOS los reembolsos del mismo periodo, nunca menos de 0 (ver `spend_breakdown`).
    Los traspasos no son gasto. Tampoco cuentan (ni aquí ni en ningún otro total) los
    movimientos que el banco aún tiene pendientes (`pending = 1`): entran cuando se asientan."""
    return spend_breakdown(start, end, account, category)["spent_cents"]


def _kind_total(kind: str, start, end, account) -> int:
    s, e = _range(start, end)
    sql, args = ("SELECT IFNULL(SUM(amount_cents), 0) FROM transactions"
                 " WHERE kind = ? AND pending = 0 AND date >= ? AND date <= ?"), [kind, s, e]
    with db.connect() as con:
        if _filters(account):
            account_id = _find_account(con, account)
            if account_id is None:
                return 0
            sql += " AND account_id = ?"
            args.append(account_id)
        return con.execute(sql, args).fetchone()[0]


def income_total(start: Any = None, end: Any = None, account: Any = None) -> int:
    """Ingresos (`kind='ingreso'`) del rango."""
    return _kind_total("ingreso", start, end, account)


def refunds_total(start: Any = None, end: Any = None, account: Any = None) -> int:
    """Reembolsos (`kind='reembolso'`) del rango."""
    return _kind_total("reembolso", start, end, account)


def spend_by_account(start: Any = None, end: Any = None) -> dict[str, int]:
    """{clave de cuenta: gastado en positivo} para TODAS las cuentas (0 si no hay). Es neto:
    los reembolsos que llegan a una cuenta restan de su gasto, sin bajar de 0."""
    s, e = _range(start, end)
    with db.connect() as con:
        rows = con.execute(
            "SELECT a.key, IFNULL(SUM(CASE WHEN t.kind = 'gasto' THEN -t.amount_cents"
            " WHEN t.kind = 'reembolso' THEN -t.amount_cents END), 0) AS spent FROM accounts a"
            " LEFT JOIN transactions t ON t.account_id = a.id AND t.kind IN ('gasto', 'reembolso') AND t.pending = 0"
            " AND t.date >= ? AND t.date <= ? GROUP BY a.id ORDER BY a.sort, a.id", (s, e)).fetchall()
    return {r["key"]: max(0, r["spent"]) for r in rows}


def spend_by_category(start: Any = None, end: Any = None, account: Any = None) -> list[dict]:
    """Gasto por categoría, de mayor a menor. Devuelve TODAS las categorías
    (también a 0) y, si hay gastos o reembolsos sin categoría, una entrada final con
    key=repo.NO_CATEGORY. Cada dict: columnas de la categoría + `spent_cents`
    (neto: gastos menos los reembolsos de esa categoría, nunca menos de 0),
    `gross_cents` y `refunds_cents` (de dónde sale), `count` (gastos),
    `share_pct` (sobre el total), `limit_pct` (None sin límite),
    `remaining_cents` (None sin límite; negativo si te has pasado) y `over`.
    Un reembolso sin categoría solo resta de «Sin categoría» (y del total general)."""
    s, e = _range(start, end)
    with db.connect() as con:
        cond, args = "t.kind IN ('gasto', 'reembolso') AND t.pending = 0 AND t.date >= ? AND t.date <= ?", [s, e]
        if _filters(account):
            account_id = _find_account(con, account)
            if account_id is None:
                cond += " AND 0"                     # cuenta desconocida: todas las categorías a 0
            else:
                cond += " AND t.account_id = ?"
                args.append(account_id)
        rows = con.execute(
            f"SELECT t.category_id, IFNULL(SUM(CASE WHEN t.kind = 'gasto' THEN -t.amount_cents END), 0) AS gross,"
            f" IFNULL(SUM(CASE WHEN t.kind = 'reembolso' THEN t.amount_cents END), 0) AS refunds,"
            f" SUM(t.kind = 'gasto') AS n"
            f" FROM transactions t WHERE {cond} GROUP BY t.category_id", args).fetchall()
        cats = [dict(r) for r in con.execute("SELECT * FROM categories ORDER BY sort, id")]
    by_id = {r["category_id"]: r for r in rows}
    total = sum(max(0, r["gross"] - r["refunds"]) for r in rows)

    def entry(cat: dict, r) -> dict:
        gross, refunds = (r["gross"], r["refunds"]) if r else (0, 0)
        return _category_spend(cat, max(0, gross - refunds), r["n"] if r else 0, total) | {
            "gross_cents": gross, "refunds_cents": refunds}

    out = [entry(c, by_id.get(c["id"])) for c in cats]
    out.sort(key=lambda c: (-c["spent_cents"], c["sort"]))
    if None in by_id:                                # gastos (o solo reembolsos) sin categoría
        none = {"id": None, "key": NO_CATEGORY, "name": "Sin categoría", "icon": "help",
                "color": "", "monthly_limit_cents": None, "sort": 999}
        out.append(entry(none, by_id[None]))
    return out


def _category_spend(cat: dict, spent: int, count: int, total: int) -> dict:
    limit = cat.get("monthly_limit_cents")
    return cat | {
        "spent_cents": spent,
        "count": count,
        "share_pct": round(100 * spent / total) if total else 0,
        "limit_pct": round(100 * spent / limit) if limit else None,
        "remaining_cents": (limit - spent) if limit else None,
        "over": bool(limit and spent > limit),
    }


def month_summary(year: int | None = None, month: int | None = None) -> dict:
    """Resumen de un mes natural (el actual por defecto): `start`, `end`,
    `spent_cents` (neto: gastos menos reembolsos, ver `spend_breakdown`), `gross_cents`
    (gastos sin restar nada), `income_cents`, `refunds_cents`, `by_account` ({clave: gastado})
    y `by_category` (como `spend_by_category`). Los traspasos no cuentan."""
    today = date.today()
    try:
        first = date(int(year or today.year), int(month or today.month), 1)
    except (TypeError, ValueError, OverflowError):
        first = today.replace(day=1)                 # año o mes imposibles: el mes actual
    start, end = month_range(first)
    by_account = spend_by_account(start, end)
    totals = spend_breakdown(start, end)
    return {
        "start": start, "end": end,
        "spent_cents": totals["spent_cents"],
        "gross_cents": totals["gross_cents"],
        "income_cents": income_total(start, end),
        "refunds_cents": totals["refunds_cents"],
        "by_account": by_account,
        "by_category": spend_by_category(start, end),
    }


def daily_spend(start: Any, end: Any, account: Any = None) -> list[dict]:
    """Un dict por día del rango (también los días a 0): {'day': date, 'spent_cents': int,
    'gross_cents': int, 'refunds_cents': int}. `spent_cents` es el neto del día (gastos menos
    reembolsos de ese día, nunca menos de 0): para el total de varios días usa `spend_total`,
    no la suma de los días (un reembolso puede llegar un día sin gastos).
    Si falta una fecha (o no se entiende) se completa con el mes de la otra, o
    con el mes en curso si faltan las dos. Como mucho devuelve diez años."""
    s, e = _try_date(start), _try_date(end)
    if s is None and e is None:
        s, e = month_range()
    elif s is None:
        s = e.replace(day=1)
    elif e is None:
        e = month_range(s)[1]
    if (e - s).days > 3660:
        s = e - timedelta(days=3660)
    with db.connect() as con:
        cond, args = ("kind IN ('gasto', 'reembolso') AND pending = 0 AND date >= ? AND date <= ?",
                      [s.isoformat(), e.isoformat()])
        if _filters(account):
            account_id = _find_account(con, account)
            if account_id is None:
                cond += " AND 0"
            else:
                cond += " AND account_id = ?"
                args.append(account_id)
        rows = con.execute(
            f"SELECT date, IFNULL(SUM(CASE WHEN kind = 'gasto' THEN -amount_cents END), 0) AS gross,"
            f" IFNULL(SUM(CASE WHEN kind = 'reembolso' THEN amount_cents END), 0) AS refunds"
            f" FROM transactions WHERE {cond} GROUP BY date", args
        ).fetchall()
    by_day = {r["date"]: (r["gross"], r["refunds"]) for r in rows}
    out = []
    for i in range(max((e - s).days, -1) + 1):
        day = s + timedelta(days=i)
        gross, refunds = by_day.get(day.isoformat(), (0, 0))
        out.append({"day": day, "spent_cents": max(0, gross - refunds), "gross_cents": gross,
                    "refunds_cents": refunds})
    return out


def monthly_spend(months: int = 6, account: Any = None, today: date | None = None) -> list[dict]:
    """Últimos `months` meses naturales, del más antiguo al actual:
    {'year','month','label' ('dic'),'start','end','spent_cents' (neto),'refunds_cents','income_cents'}."""
    today = today or date.today()
    out = []
    for n in range(months - 1, -1, -1):
        start, end = month_range(add_months(today.replace(day=1), -n))
        out.append({
            "year": start.year, "month": start.month, "label": MESES[start.month - 1],
            "start": start, "end": end,
            "spent_cents": spend_total(start, end, account=account),
            "refunds_cents": refunds_total(start, end, account=account),
            "income_cents": income_total(start, end, account=account),
        })
    return out


# ───────────────────────── ahorro ─────────────────────────

def savings_accounts() -> list[dict]:
    return accounts(kind="ahorro")


def savings_total() -> int:
    with db.connect() as con:
        return con.execute(
            "SELECT IFNULL(SUM(balance_cents), 0) FROM accounts WHERE kind = 'ahorro'").fetchone()[0]


def _savings_flow(con, start: str, end: str) -> tuple[int, int]:
    """(entra al ahorro, sale del ahorro) por traspasos entre el ahorro y el resto."""
    row = con.execute(
        "SELECT"
        " IFNULL(SUM(CASE WHEN IFNULL(b.kind,'') = 'ahorro' AND a.kind <> 'ahorro' THEN -t.amount_cents END), 0) AS ins,"
        " IFNULL(SUM(CASE WHEN a.kind = 'ahorro' AND IFNULL(b.kind,'') <> 'ahorro' THEN -t.amount_cents END), 0) AS outs"
        " FROM transactions t JOIN accounts a ON a.id = t.account_id"
        " LEFT JOIN accounts b ON b.id = t.counterpart_account_id"
        " WHERE t.kind = 'traspaso' AND t.date >= ? AND t.date <= ?", (start, end)).fetchone()
    return row["ins"], row["outs"]


def _savings_balance_change(con, start: str, end: str) -> int:
    """Cuánto cambió el saldo total del ahorro en un rango por CUALQUIER movimiento:
    traspasos con el resto de cuentas, pero también intereses apuntados como
    ingreso, gastos directos o traspasos hacia fuera. Mover de LEP a Livret A se anula."""
    return con.execute(
        "SELECT IFNULL(SUM(CASE WHEN a.kind = 'ahorro' THEN t.amount_cents ELSE 0 END), 0)"
        " + IFNULL(SUM(CASE WHEN t.kind = 'traspaso' AND IFNULL(b.kind,'') = 'ahorro'"
        "                   THEN -t.amount_cents ELSE 0 END), 0)"
        " FROM transactions t JOIN accounts a ON a.id = t.account_id"
        " LEFT JOIN accounts b ON b.id = t.counterpart_account_id"
        " WHERE t.date >= ? AND t.date <= ?", (start, end)).fetchone()[0]


def savings_flow(start: Any = None, end: Any = None) -> dict:
    """Aportado y retirado del ahorro en un rango (mes natural en curso por
    defecto): {'in_cents', 'out_cents', 'net_cents'}. Solo traspasos entre
    cuentas de ahorro y el resto; mover de LEP a Livret A no cuenta."""
    s, e = _range(start, end)
    with db.connect() as con:
        ins, outs = _savings_flow(con, s, e)
    return {"in_cents": ins, "out_cents": outs, "net_cents": ins - outs}


def savings_contributions(months: int = 6, today: date | None = None) -> list[dict]:
    """Aportaciones al ahorro de los últimos `months` meses naturales, del más
    antiguo al actual. Cada dict: 'year', 'month', 'label' ('dic'), 'start',
    'end', 'in_cents', 'out_cents', 'net_cents' y 'balance_cents' (saldo total
    del ahorro al cerrar ese mes, reconstruido hacia atrás desde el saldo actual
    deshaciendo TODOS los movimientos de las cuentas de ahorro, también
    intereses y gastos directos; el del mes en curso es el saldo de hoy).
    `in_cents`/`out_cents` siguen siendo solo los traspasos con el resto de cuentas."""
    today = today or date.today()
    out = []
    with db.connect() as con:
        balance = con.execute(
            "SELECT IFNULL(SUM(balance_cents), 0) FROM accounts WHERE kind = 'ahorro'").fetchone()[0]
        for n in range(months):
            start, end = month_range(add_months(today.replace(day=1), -n))
            ins, outs = _savings_flow(con, start.isoformat(), end.isoformat())
            out.append({"year": start.year, "month": start.month, "label": MESES[start.month - 1],
                        "start": start, "end": end, "in_cents": ins, "out_cents": outs,
                        "net_cents": ins - outs, "balance_cents": balance})
            # El saldo de hoy ya incluye lo que haya con fecha futura: se deshace con el mes en curso
            balance -= _savings_balance_change(
                con, start.isoformat(), "9999-12-31" if n == 0 else end.isoformat())
    return out[::-1]


_WD_SELECT = ("SELECT w.*, a.key AS account_key, a.name AS account_name FROM savings_withdrawals w"
              " JOIN accounts a ON a.id = w.account_id")


def _decorate_withdrawal(row) -> dict:
    w = dict(row)
    w["day"] = date.fromisoformat(w["date"])
    w["refunded_day"] = date.fromisoformat(w["refunded_at"]) if w["refunded_at"] else None
    expected, received = w["refund_expected_cents"], w["refund_received_cents"]
    if not w["expects_refund"]:
        w["status"], w["status_label"] = "sin_reembolso", "Sin reembolso"
    elif received >= expected and (received > 0 or w["refunded_at"]):
        w["status"], w["status_label"] = "reembolsado", "Reembolsado"
    elif received > 0:
        w["status"], w["status_label"] = "parcial", "Reembolso parcial"
    else:
        w["status"], w["status_label"] = "pendiente", "Pendiente de reembolso"
    w["pending_cents"] = max(0, expected - received) if w["expects_refund"] else 0
    w["net_cents"] = w["amount_cents"] - received     # lo que de verdad te ha costado hasta hoy
    return w


def withdrawals(account: Any = None, status: str | None = None) -> list[dict]:
    """Retiradas del ahorro, de la más reciente a la más antigua. Cada dict:
    columnas + `day`, `refunded_day`, `account_key`, `account_name`, `status`
    ('sin_reembolso' | 'pendiente' | 'parcial' | 'reembolsado'), `status_label`,
    `pending_cents` y `net_cents`. `status` filtra por ese estado."""
    sql, args = _WD_SELECT, []
    with db.connect() as con:
        if _filters(account):
            account_id = _find_account(con, account)
            if account_id is None:
                return []
            sql += " WHERE w.account_id = ?"
            args.append(account_id)
        rows = con.execute(sql + " ORDER BY w.date DESC, w.id DESC", args).fetchall()
    out = [_decorate_withdrawal(r) for r in rows]
    return [w for w in out if w["status"] == status] if _filters(status) else out


def withdrawal(wd_id: int) -> dict | None:
    with db.connect() as con:
        row = con.execute(_WD_SELECT + " WHERE w.id = ?", (wd_id,)).fetchone()
    return _decorate_withdrawal(row) if row else None


def pending_refunds_cents() -> int:
    """Lo que aún te tienen que devolver de retiradas del ahorro."""
    with db.connect() as con:
        return con.execute(
            "SELECT IFNULL(SUM(MAX(refund_expected_cents - refund_received_cents, 0)), 0)"
            " FROM savings_withdrawals WHERE expects_refund = 1").fetchone()[0]


def add_withdrawal(account: Any, amount_cents: int, reason: str, when: date | str | None = None,
                   expects_refund: bool = False, refund_expected_cents: int = 0,
                   to_account: Any = "boursobank", is_demo: bool = False) -> int:
    """Registra una retirada del ahorro y devuelve su id.

    Además de la fila en `savings_withdrawals` crea el traspaso
    `account` → `to_account` (external_id 'retirada:<id>'), así que el saldo de
    la libreta baja y el de la cuenta destino sube. `to_account=None` si el
    dinero no va a una cuenta tuya. El gasto en sí (el dentista) es un
    movimiento aparte, de tipo gasto.

    Si el banco ya trajo ese traspaso (`_bank_twin`), no se crea otro: la retirada queda
    apuntada (motivo, reembolsos) y el dinero se cuenta una sola vez, con la fila del banco,
    que ya hizo en el saldo de la libreta lo que tocaba. Esa fila queda enlazada a la retirada
    (`transactions.bank_claim = 'retirada:<id>'`): no vale para otra retirada, y si se borra o
    deja de ser un traspaso, la retirada se va con ella.
    """
    amount = abs(int(amount_cents))
    if amount == 0:
        raise ValueError("el importe no puede ser cero")
    day = as_date(when).isoformat()
    with db.connect() as con:
        account_id = _account_id(con, account)
        wd_id = con.execute(
            "INSERT INTO savings_withdrawals (account_id, date, amount_cents, reason, expects_refund,"
            " refund_expected_cents, is_demo) VALUES (?,?,?,?,?,?,?)",
            (account_id, day, amount, (reason or "").strip(), 1 if expects_refund else 0,
             abs(int(refund_expected_cents or 0)) if expects_refund else 0, 1 if is_demo else 0),
        ).lastrowid
        twin = None
        if to_account not in (None, "") and not is_demo:
            twin = _bank_twin(con, account_id, _account_id(con, to_account), amount, day)
        if twin is None:
            _insert_tx(con, account_id, amount, f"Retirada · {(reason or '').strip()}".rstrip(" ·"), day,
                       "traspaso", counterpart=to_account, external_id=f"retirada:{wd_id}", is_demo=is_demo)
        else:
            # Esa fila del banco responde por ESTA retirada y por ninguna otra (ver _bank_twin).
            con.execute("UPDATE transactions SET bank_claim = ? WHERE id = ?", (f"retirada:{wd_id}", twin["id"]))
    return wd_id


BANK_WITHDRAWAL_EDIT = ("El traspaso de esta retirada lo trajo el banco: el importe y la fecha son los del "
                        "banco y no se cambian aquí. Puedes cambiar el motivo y lo que esperas que te devuelvan.")


def update_withdrawal(wd_id: int, **fields: Any) -> bool:
    """Edita una retirada: reason, when (o date), amount_cents, expects_refund,
    refund_expected_cents. Mantiene sincronizado el traspaso enlazado."""
    allowed = {"reason", "when", "date", "amount_cents", "expects_refund", "refund_expected_cents"}
    bad = set(fields) - allowed
    if bad:
        raise ValueError(f"campos no editables: {sorted(bad)}")
    with db.connect() as con:
        old = con.execute("SELECT * FROM savings_withdrawals WHERE id = ?", (wd_id,)).fetchone()
        if old is None:
            return False
        reason = (fields.get("reason", old["reason"]) or "").strip()
        day = as_date(fields.get("when", fields.get("date", old["date"]))).isoformat()
        amount = abs(int(fields.get("amount_cents", old["amount_cents"])))
        if amount == 0:
            raise ValueError("el importe no puede ser cero")
        expects = 1 if fields.get("expects_refund", old["expects_refund"]) else 0
        expected = abs(int(fields.get("refund_expected_cents", old["refund_expected_cents"]) or 0)) if expects else 0
        if (amount != old["amount_cents"] or day != old["date"]) and con.execute(
                "SELECT 1 FROM transactions WHERE bank_claim = ?", (f"retirada:{wd_id}",)).fetchone():
            # El dinero de esta retirada es una fila que trajo el banco: su importe y su día son
            # los del banco; cambiarlos aquí dejaría la retirada sin el dinero que dice.
            raise ValueError(BANK_WITHDRAWAL_EDIT)
        con.execute(
            "UPDATE savings_withdrawals SET reason = ?, date = ?, amount_cents = ?, expects_refund = ?,"
            " refund_expected_cents = ? WHERE id = ?", (reason, day, amount, expects, expected, wd_id))
        tx = con.execute("SELECT id FROM transactions WHERE external_id = ?", (f"retirada:{wd_id}",)).fetchone()
        if tx:
            _update_tx(con, tx["id"], {"when": day, "amount_cents": amount,
                                       "description": f"Retirada · {reason}".rstrip(" ·")})
    return True


def register_withdrawal_refund(wd_id: int, received_cents: int, when: date | str | None = None,
                               to_account: Any = "boursobank") -> bool:
    """Apunta dinero devuelto por una retirada (se SUMA a lo ya recibido).

    Marca `refunded_at` cuando lo recibido alcanza lo esperado y, si
    `to_account` no es None, crea un movimiento `reembolso` en esa cuenta
    (external_id 'reembolso:<id>:<n>'). Devuelve False si la retirada no existe.
    """
    cents = abs(int(received_cents))
    if cents == 0:
        raise ValueError("el importe no puede ser cero")
    day = as_date(when).isoformat()
    with db.connect() as con:
        w = con.execute("SELECT * FROM savings_withdrawals WHERE id = ?", (wd_id,)).fetchone()
        if w is None:
            return False
        received = w["refund_received_cents"] + cents
        expected = w["refund_expected_cents"] or received
        con.execute(
            "UPDATE savings_withdrawals SET expects_refund = 1, refund_expected_cents = ?,"
            " refund_received_cents = ?, refunded_at = ? WHERE id = ?",
            (expected, received, day if received >= expected else None, wd_id))
        if to_account is not None:
            _insert_tx(con, to_account, cents, f"Reembolso · {w['reason']}".rstrip(" ·"), day, "reembolso",
                       external_id=f"reembolso:{wd_id}:{uuid.uuid4().hex[:8]}", is_demo=bool(w["is_demo"]))
    return True


def delete_withdrawal(wd_id: int) -> bool:
    """Borra una retirada y deshace su traspaso y sus reembolsos enlazados."""
    with db.connect() as con:
        if con.execute("SELECT 1 FROM savings_withdrawals WHERE id = ?", (wd_id,)).fetchone() is None:
            return False
        linked = con.execute(
            "SELECT id FROM transactions WHERE external_id = ? OR external_id LIKE ?",
            (f"retirada:{wd_id}", f"reembolso:{wd_id}:%")).fetchall()
        for tx in linked:
            _delete_tx(con, tx["id"])
        # Si el traspaso era una fila que trajo el banco, se queda (ese dinero se movió): solo se suelta.
        con.execute("UPDATE transactions SET bank_claim = NULL WHERE bank_claim = ?", (f"retirada:{wd_id}",))
        con.execute("DELETE FROM savings_withdrawals WHERE id = ?", (wd_id,))
    return True


# ───────────────────────── suscripciones ─────────────────────────

def load_subscriptions(today: date | None = None):
    """Devuelve (subs, total_net, total_received, fetched, missing_fx, rates).

    Cada suscripción lleva además `flag`, `country_name`, `eur_cents` (precio al
    cambio de hoy, None si falta el tipo), `next` (date del próximo cobro) y
    `net_cents` (lo que te cuesta al mes tras lo que devuelve la empresa y lo
    que recibes por compartir; negativo = ganas dinero).
    """
    rates, fetched = fx.get_rates()
    today = today or date.today()
    with db.connect() as con:
        rows = con.execute("SELECT * FROM subscriptions ORDER BY name COLLATE NOCASE").fetchall()
    subs, total_net, total_received, missing_fx = [], 0, 0, False
    for r in rows:
        s = dict(r)
        s["flag"], s["country_name"] = PAISES.get(s["country"], PAISES["OT"])
        s["eur_cents"] = fx.to_eur_cents(s["price_cents"], s["currency"], rates)
        s["next"] = next_billing(s["billing_day"], today)
        # Periodo gratis (`trial_until`): hasta el primer cobro de ese día en adelante cuesta 0.
        # `trial` = sigue gratis hoy; `first_charge` = fecha del primer cobro; `is_first_charge`
        # = el próximo cobro es el primero (para anunciarlo).
        s["trial_day"] = _try_date(s.get("trial_until"))
        s["first_charge"] = next_billing(s["billing_day"], s["trial_day"]) if s["trial_day"] else None
        s["trial"] = bool(s["first_charge"] and today < s["first_charge"])
        if s["trial"]:
            s["next"] = s["first_charge"]
        s["is_first_charge"] = bool(s["first_charge"] and s["next"] == s["first_charge"])
        if s["trial"]:
            s["net_cents"] = 0                  # gratis: ni cuesta ni se recibe nada por compartirla
            subs.append(s)
            continue
        if s["eur_cents"] is None:
            missing_fx = True
            s["net_cents"] = None
        else:
            own = round(s["eur_cents"] * (100 - s["refund_pct"]) / 100)
            s["net_cents"] = own - (s["received_cents"] if s["shared"] else 0)
            total_net += s["net_cents"]
        if s["shared"]:
            total_received += s["received_cents"]
        subs.append(s)
    return subs, total_net, total_received, fetched, missing_fx, rates


def subscription(sub_id: int) -> dict | None:
    with db.connect() as con:
        row = con.execute("SELECT * FROM subscriptions WHERE id = ?", (sub_id,)).fetchone()
    return dict(row) if row else None


SUBSCRIPTION_EARLY_DAYS = 5      # un cargo apuntado hasta 5 días antes de su día de cobro ya cuenta como cobrado


def subscription_charges_due(account: str | None = "Boursobank", today: date | None = None) -> tuple[int, list[dict]]:
    """Cargos de suscripciones que aún faltan por cobrarse este mes natural
    (hoy incluido) en la cuenta `account` (nombre: 'Boursobank' o 'Revolut';
    None = todas). Devuelve (total en céntimos de euro, suscripciones). Se suma
    el cargo ÍNTEGRO que llega al banco, sin restar lo que recuperas después.

    Una suscripción deja de contar si su cargo ya está apuntado (así no se resta
    dos veces del colchón, que parte de un saldo donde ese cargo ya está):
      * un gasto en esa cuenta, de los 5 días anteriores a su día de cobro hasta
        hoy, cuya descripción contiene su nombre (el banco a veces lo cobra antes);
      * o, si se cobra HOY y es en euros, un gasto de hoy con su mismo importe.
    Una suscripción sin tipo de cambio (`eur_cents` None) sale en la lista pero
    suma 0: `colchon_real` lo avisa con `missing_fx`."""
    today = today or date.today()
    subs = load_subscriptions(today)[0]
    due = [s for s in subs
           if (account is None or s["account"].lower() == account.lower())
           and (s["next"].year, s["next"].month) == (today.year, today.month)]
    charged = subscriptions_charged(due, today)
    due = [s for s in due if s["id"] not in charged]
    return sum(s["eur_cents"] or 0 for s in due), due


def subscriptions_charged(subs: list[dict], today: date | None = None) -> set[int]:
    """Ids de las suscripciones de `subs` (cada una con su `next`, como las da
    `load_subscriptions`) cuyo próximo cargo YA está apuntado, con la regla descrita en
    `subscription_charges_due`. Es la única definición de «ya cobrada»: la usan los cargos
    pendientes del mes y los próximos pagos de Inicio, para que no se contradigan.

    Cada movimiento del banco sirve para UNA suscripción, así que el orden importa cuando dos
    nombres se parecen («Prime» y «Prime Video»):
      * primero se resuelven, enteras, las que se cobran este mes natural y solo después las
        del mes siguiente con los movimientos que sobren. Así lo de este mes sale igual se
        pasen o no también las del mes que viene (Inicio las pasa, los cargos del mes no);
      * dentro de cada tanda, el nombre más largo elige antes: «AMAZON PRIME FR» es de
        «Amazon Prime», no de «Amazon»."""
    today = today or date.today()
    early = timedelta(days=SUBSCRIPTION_EARLY_DAYS)
    near = [s for s in subs if s["next"] - early <= today]
    charged: set[int] = set()
    if near:
        first = min(s["next"] for s in near) - early
        with db.connect() as con:
            rows = [dict(r) for r in con.execute(
                "SELECT t.id, t.date, t.description, t.raw_description, t.amount_cents,"
                " a.key AS account_key, a.name AS account_name"
                " FROM transactions t JOIN accounts a ON a.id = t.account_id"
                " WHERE t.kind = 'gasto' AND t.date >= ? AND t.date <= ? ORDER BY t.date DESC, t.id DESC",
                (first.isoformat(), today.isoformat()))]
        used: set[int] = set()

        def match(group: list[dict], by_name: bool) -> None:
            for s in group:
                if s["id"] in charged:
                    continue
                name = db.norm_text(s["name"]).strip()
                since = (s["next"] - early).isoformat()
                for r in rows:
                    if r["id"] in used or s["account"].lower() not in (r["account_key"], r["account_name"].lower()):
                        continue
                    if by_name:
                        hit = bool(name) and r["date"] >= since and (
                            name in db.norm_text(r["description"]) or name in db.norm_text(r["raw_description"]))
                    else:
                        hit = (s["next"] == today and r["date"] == today.isoformat()
                               and s["currency"] == "EUR" and -r["amount_cents"] == s["eur_cents"])
                    if hit:
                        used.add(r["id"])
                        charged.add(s["id"])
                        break

        def longest_first(group: list[dict]) -> list[dict]:
            return sorted(group, key=lambda s: -len(db.norm_text(s["name"]).strip()))   # estable: a igualdad, como venían

        this_month = [s for s in near if (s["next"].year, s["next"].month) == (today.year, today.month)]
        later = [s for s in near if (s["next"].year, s["next"].month) != (today.year, today.month)]
        for group in (longest_first(this_month), longest_first(later)):
            match(group, by_name=True)
            match(group, by_name=False)
    return charged


# ───────────────────────── pagos aplazados ─────────────────────────

def load_plans() -> list[dict]:
    """Compras a plazos con sus cuotas. Cada plan lleva `installments` (cada
    una con `due`: date), `pending_cents`, `paid_count` y `next` (la primera
    cuota sin pagar, o None)."""
    with db.connect() as con:
        plans = [dict(r) for r in con.execute("SELECT * FROM deferred_plans ORDER BY created_at DESC, id DESC")]
        for p in plans:
            rows = con.execute(
                "SELECT * FROM deferred_installments WHERE plan_id = ? ORDER BY due_date, id", (p["id"],)
            ).fetchall()
            p["installments"] = [dict(r) | {"due": date.fromisoformat(r["due_date"])} for r in rows]
            p["pending_cents"] = sum(i["amount_cents"] for i in p["installments"] if not i["paid"])
            p["paid_count"] = sum(1 for i in p["installments"] if i["paid"])
            p["next"] = next((i for i in p["installments"] if not i["paid"]), None)
    return plans


def installments_due(account: str | None = None, today: date | None = None) -> tuple[int, list[dict]]:
    """Cuotas SIN pagar que vencen este mes natural en la cuenta `account`
    (nombre; None = todas). Devuelve (total, cuotas); cada cuota lleva `due`,
    `plan_name`, `provider` y `account`."""
    today = today or date.today()
    start, end = month_range(today)
    sql = ("SELECT i.*, p.name AS plan_name, p.provider, p.account FROM deferred_installments i"
           " JOIN deferred_plans p ON p.id = i.plan_id"
           " WHERE i.paid = 0 AND i.due_date >= ? AND i.due_date <= ?")
    args: list = [start.isoformat(), end.isoformat()]
    if account is not None:
        sql += " AND lower(p.account) = lower(?)"
        args.append(account)
    with db.connect() as con:
        rows = con.execute(sql + " ORDER BY i.due_date, i.id", args).fetchall()
    items = [dict(r) | {"due": date.fromisoformat(r["due_date"])} for r in rows]
    return sum(i["amount_cents"] for i in items), items


def plans_monthly(today: date | None = None) -> dict:
    """Las compras a plazos vistas como «lo que pago cada mes» (pantalla Pagos mensuales).

    {'active': planes con algo por pagar o con una cuota este mes (el que se termina de pagar
               este mes sigue a la vista hasta que acaba el mes, para que el total cuadre),
     'finished': los demás planes, ya pagados del todo,
     'month_cents': cuotas que vencen este mes natural en los planes activos (pagadas o no:
                    es lo que toca pagar este mes, no lo que falta),
     'month_paid_cents': la parte de `month_cents` ya marcada como pagada,
     'month_count': cuántas cuotas son, 'pending_cents': todo lo que queda por pagar,
     'overdue_count' / 'overdue_cents': cuotas sin pagar de fecha anterior a hoy}.

    Cada plan activo lleva lo de `load_plans` y además: `total_count`, `month_cents`
    (0 = este mes no toca cuota), `month_due` (día de la cuota de este mes; si hay varias,
    la primera sin pagar), `month_paid` (las de este mes están todas pagadas), `overdue_count`,
    `ends` (fecha de la última cuota) y `show` (la cuota que enseña la fila: la de este mes o,
    si este mes no toca, la próxima sin pagar).

    Solo es una vista para pantalla: el colchón y los cargos pendientes de Inicio siguen
    saliendo de `installments_due` (cuotas SIN pagar), no de aquí.
    """
    today = today or date.today()
    start, end = month_range(today)
    active, finished = [], []
    for p in load_plans():
        insts = p["installments"]
        month = [i for i in insts if start <= i["due"] <= end]
        if not p["pending_cents"] and not month:
            finished.append(p)
            continue
        unpaid_month = [i for i in month if not i["paid"]]
        overdue = [i for i in insts if not i["paid"] and i["due"] < today]
        p["total_count"] = len(insts)
        p["month_cents"] = sum(i["amount_cents"] for i in month)
        p["month_paid_cents"] = sum(i["amount_cents"] for i in month if i["paid"])
        p["month_count"] = len(month)
        p["month_paid"] = bool(month) and not unpaid_month
        p["month_due"] = (unpaid_month or month)[0]["due"] if month else None
        p["overdue_count"] = len(overdue)
        p["overdue_cents"] = sum(i["amount_cents"] for i in overdue)
        p["ends"] = insts[-1]["due"]
        p["show"] = (unpaid_month or month)[0] if month else p["next"]
        active.append(p)
    # Primero lo que se cobra antes: por la fecha de la cuota que enseña la fila.
    active.sort(key=lambda p: (p["show"]["due"], p["name"].lower()))
    return {
        "active": active, "finished": finished,
        "month_cents": sum(p["month_cents"] for p in active),
        "month_paid_cents": sum(p["month_paid_cents"] for p in active),
        "month_count": sum(p["month_count"] for p in active),
        "pending_cents": sum(p["pending_cents"] for p in active),
        "overdue_count": sum(p["overdue_count"] for p in active),
        "overdue_cents": sum(p["overdue_cents"] for p in active),
    }


# ───────────────────────── la nómina ─────────────────────────
#
# Qué ingreso es la nómina. TODO lo que pregunta «¿ha llegado la nómina?» pasa por aquí
# (el reparto, Inicio, la insignia de Movimientos, el asistente):
#
# * Ajuste `salary_match`: una o varias frases, una por línea, que identifican la
#   transferencia de la empresa. Es nómina un INGRESO asentado (no pendiente) de Boursobank
#   cuya descripción, texto original del banco o nombre del ordenante contiene una de las
#   frases. Se compara por PALABRAS enteras y seguidas («CEA» no está en «OCEANE»), sin
#   mayúsculas, acentos ni puntuación («ACME-SARL», «ACME, S.A.R.L.» y «acme sarl» son lo mismo)
#   y sin contar un «VIR SEPA» / «VIR INST» / «VIREMENT» al principio, ni en la frase ni en el
#   movimiento.
# * Sin frase y con Boursobank alimentada por el banco (modo 'falta'): no se adivina. Antes
#   contaba como nómina cualquier ingreso (un bizum, una devolución…); ahora no cuenta
#   ninguno hasta que el dueño diga cuál es.
# * Sin frase y con Boursobank llevada a mano (modo 'manual'): como siempre, cuentan todos
#   los ingresos que el dueño apunta en ella.
#
# El periodo de nómina sigue siendo el de `pay_period` (ajuste `payday`). Lo único que cambia
# con una frase guardada: una nómina que llega hasta SALARY_GRACE_DAYS días ANTES del día de
# cobro (festivo, fin de semana, paga adelantada por Navidad) es la del periodo que empieza, no
# un segundo pago del que acaba; y `date` da el día en que llegó de verdad.

SALARY_ACCOUNT = "boursobank"
SALARY_GRACE_DAYS = 10
MAX_SALARY_PHRASES, MAX_SALARY_PHRASE, MIN_SALARY_PHRASE = 5, 80, 3
_SALARY_PREFIX_WORDS = ("virement", "vir", "sepa", "inst", "instantane")
_SALARY_PREFIX = re.compile(r"^(?:(?:virement|vir|sepa|instantane|inst)\b\s*)+")
_SALARY_INITIALS = re.compile(r"\b[a-z](?: [a-z]\b)+")      # «s a r l» -> «sarl»


def salary_norm(text: Any) -> str:
    """Texto listo para comparar con una frase de nómina: palabras de letras y cifras separadas
    por un espacio (sin mayúsculas, acentos ni puntuación; las siglas con puntos, «S.A.R.L.»,
    quedan juntas) y sin el «VIR SEPA» / «VIR INST» / «VIREMENT» del principio."""
    t = " ".join(re.sub(r"[^a-z0-9]+", " ", db.norm_text(text)).split())
    t = _SALARY_INITIALS.sub(lambda m: m.group(0).replace(" ", ""), t)
    return _SALARY_PREFIX.sub("", t).strip()


def parse_salary_phrases(value: Any) -> list[str]:
    """Frases válidas de un texto con una por línea: sin repetir, sin las que se quedan en
    nada al quitar el «VIR SEPA» (coincidirían con todo) y como mucho MAX_SALARY_PHRASES."""
    out, seen = [], set()
    for line in str(value or "").replace("\r", "\n").split("\n"):
        phrase = " ".join(line.split())[:MAX_SALARY_PHRASE].strip()
        key = salary_norm(phrase)
        if len(key) < MIN_SALARY_PHRASE or key in seen:
            continue
        seen.add(key)
        out.append(phrase)
    return out[:MAX_SALARY_PHRASES]


def salary_phrases() -> list[str]:
    """Las frases guardadas en el ajuste `salary_match` (lista vacía si no hay)."""
    return parse_salary_phrases(get_setting("salary_match", ""))


def set_salary_phrases(value: Any) -> list[str]:
    """Guarda las frases (texto con una por línea, o lista). Devuelve las que quedan."""
    phrases = parse_salary_phrases("\n".join(value) if isinstance(value, (list, tuple)) else value)
    set_setting("salary_match", "\n".join(phrases))
    return phrases


def salary_phrase_in(texts: Iterable[Any], phrases: Iterable[str]) -> str | None:
    """La primera frase que aparece en alguno de los textos, o None. No toca la base de datos.
    Aparece = sus palabras están en el texto, enteras y seguidas (nunca un trozo de palabra)."""
    norms = [f" {n} " for n in (salary_norm(x) for x in texts if x) if n]
    for phrase in phrases:
        key = salary_norm(phrase)
        if len(key) >= MIN_SALARY_PHRASE and any(f" {key} " in n for n in norms):
            return phrase
    return None


def is_salary(tx: dict, phrases: Iterable[str] | None = None) -> str | None:
    """Frase de `salary_match` con la que coincide el movimiento, o None si no es la nómina.
    `tx` necesita kind, amount_cents, pending, account_key y los tres textos."""
    if tx.get("kind") != "ingreso" or tx.get("pending") or (tx.get("amount_cents") or 0) <= 0 \
            or tx.get("account_key") != SALARY_ACCOUNT:
        return None
    if phrases is None:
        phrases = salary_phrases()
    return salary_phrase_in((tx.get("description"), tx.get("raw_description"), tx.get("bank_party")), phrases)


def _tag_salary(rows: list[dict]) -> list[dict]:
    """Pone `salary_phrase` en las filas que son la nómina (una sola lectura del ajuste)."""
    if any(r["kind"] == "ingreso" and r.get("account_key") == SALARY_ACCOUNT for r in rows):
        phrases = salary_phrases()
        if phrases:
            for r in rows:
                r["salary_phrase"] = is_salary(r, phrases)
    return rows


def salary_mode(phrases: list[str] | None = None) -> str:
    """'concepto' (hay frase guardada), 'falta' (Boursobank llega del banco y nadie ha dicho
    cuál es la nómina) o 'manual' (Boursobank se lleva a mano: cuentan todos sus ingresos)."""
    if phrases is None:
        phrases = salary_phrases()
    if phrases:
        return "concepto"
    with db.connect() as con:
        fed = con.execute(
            "SELECT EXISTS(SELECT 1 FROM bank_accounts WHERE hucha_account = ?)"
            " OR EXISTS(SELECT 1 FROM transactions t JOIN accounts a ON a.id = t.account_id"
            "           WHERE a.key = ? AND t.kind = 'ingreso'"
            "           AND (t.external_id LIKE 'eb:%' OR t.external_id LIKE 'ebp:%'))",
            (SALARY_ACCOUNT, SALARY_ACCOUNT)).fetchone()[0]
    return "falta" if fed else "manual"


def _salary_incomes(start: date | str | None = None, end: date | str | None = None) -> list[dict]:
    """Ingresos asentados de Boursobank en el rango (inclusive), del más antiguo al más nuevo."""
    sql = ("SELECT t.id, t.date, t.amount_cents, t.kind, t.pending, t.description, t.raw_description,"
           " t.bank_party, t.bank_code, t.bank_auto, t.external_id, a.key AS account_key"
           " FROM transactions t JOIN accounts a ON a.id = t.account_id"
           " WHERE a.key = ? AND t.kind = 'ingreso' AND t.pending = 0 AND t.amount_cents > 0")
    args: list[Any] = [SALARY_ACCOUNT]
    if start is not None:
        sql, args = sql + " AND t.date >= ?", args + [as_date(start).isoformat()]
    if end is not None:
        sql, args = sql + " AND t.date <= ?", args + [as_date(end).isoformat()]
    with db.connect() as con:
        return [dict(r) for r in con.execute(sql + " ORDER BY t.date, t.id", args)]


def salary_rows(start: date | str | None = None, end: date | str | None = None,
                phrases: list[str] | None = None) -> list[dict]:
    """Los movimientos que cuentan como nómina en el rango, según la regla de arriba: con
    frase, los que coinciden (cada uno con su `salary_phrase`); en modo 'manual', todos los
    ingresos de Boursobank; en modo 'falta', ninguno."""
    if phrases is None:
        phrases = salary_phrases()
    mode = salary_mode(phrases)
    if mode == "falta":
        return []
    out = []
    for r in _salary_incomes(start, end):
        r["salary_phrase"] = is_salary(r, phrases) if mode == "concepto" else None
        if mode == "manual" or r["salary_phrase"]:
            out.append(r)
    return out


def salary_matches(phrases: Iterable[str]) -> list[dict]:
    """Todos los ingresos de Boursobank que coinciden con esas frases (para enseñar qué
    reconocería un concepto antes de guardarlo), del más antiguo al más nuevo."""
    phrases = list(phrases)
    return [r for r in _salary_incomes() if is_salary(r, phrases)]


def salary_matches_any() -> bool:
    """¿Hay algún ingreso asentado en Boursobank con el que comparar un concepto?"""
    with db.connect() as con:
        return bool(con.execute(
            "SELECT EXISTS(SELECT 1 FROM transactions t JOIN accounts a ON a.id = t.account_id"
            " WHERE a.key = ? AND t.kind = 'ingreso' AND t.pending = 0 AND t.amount_cents > 0)",
            (SALARY_ACCOUNT,)).fetchone()[0])


def salary_received(start: date, end: date) -> dict:
    """La nómina del periodo de nómina [start, end]: {'mode', 'cents', 'count', 'date' (día en
    que llegó la última, o None), 'phrases', 'no_match' (hay frase pero no reconoce ningún
    ingreso desde el periodo anterior)}. Con frase guardada la ventana se adelanta
    SALARY_GRACE_DAYS días (ver la regla de arriba); a mano es el periodo tal cual."""
    phrases = salary_phrases()
    mode = salary_mode(phrases)
    shift = timedelta(days=SALARY_GRACE_DAYS if mode == "concepto" else 0)
    rows = salary_rows(start - shift, end - shift, phrases)
    # ¿Hay frase guardada pero no reconoce nada, ni en este periodo ni en el anterior? Entonces
    # lo más probable es que esté mal escrita (o lleve una referencia que cambia cada mes).
    no_match = (mode == "concepto" and not rows
                and not salary_rows(start - shift - timedelta(days=35), end, phrases))
    return {"mode": mode, "cents": sum(r["amount_cents"] for r in rows), "count": len(rows),
            "date": date.fromisoformat(rows[-1]["date"]) if rows else None, "phrases": phrases,
            "no_match": no_match}


def _median(values: list[int]) -> int:
    ordered = sorted(values)
    mid = len(ordered) // 2
    return ordered[mid] if len(ordered) % 2 else (ordered[mid - 1] + ordered[mid]) // 2


def _salary_phrase_from(description: str) -> str:
    """De «VIR SEPA ACME SARL 11/2026» -> «ACME SARL»: sin el prefijo y solo el tramo más
    largo de palabras sin cifras (las cifras suelen ser referencias que cambian cada mes)."""
    words = " ".join(str(description or "").split()).split(" ")
    while words and db.norm_text(words[0]) in _SALARY_PREFIX_WORDS:
        words.pop(0)
    best: list[str] = []
    run: list[str] = []
    for w in words + ["0"]:
        if any(ch.isdigit() for ch in w):
            if len(run) > len(best):
                best = run
            run = []
        else:
            run.append(w)
    return " ".join(best)[:MAX_SALARY_PHRASE].strip()


def salary_candidates(today: date | None = None, limit: int = 5) -> list[dict]:
    """Quién podría ser la nómina, calculado aquí con los datos (sin Claude): los ordenantes
    de ingresos de Boursobank del último año que se repiten más o menos una vez al mes con
    importes parecidos. Primero el que más dinero trae.

    Cada uno: {'n' (1, 2, …), 'phrase' (la frase que se guardaría), 'count', 'months',
    'typical_cents' (mediana), 'typical_day' (día del mes habitual), 'last_date' (date),
    'matched' (ya lo reconoce una frase guardada), 'last' (su último movimiento)}.

    Criterio: al menos 2 meses distintos, no más de 1,5 ingresos por mes con ingreso, presente
    en al menos el 60 % de los meses entre el primero y el último, y al menos el 60 % de los
    importes a ±25 % de la mediana."""
    today = today or date.today()
    groups: dict[str, list[dict]] = {}
    for r in _salary_incomes(today - timedelta(days=400), today):
        text = r["description"] or r["raw_description"] or r["bank_party"] or ""
        key = " ".join(re.sub(r"\S*\d\S*", " ", salary_norm(text)).split())
        if len(key) >= MIN_SALARY_PHRASE:
            groups.setdefault(key, []).append(r)
    phrases = salary_phrases()
    out = []
    for key, rows in groups.items():
        months = sorted({r["date"][:7] for r in rows})
        if len(months) < 2 or len(rows) > 1.5 * len(months):
            continue
        (y0, m0), (y1, m1) = (map(int, months[0].split("-")), map(int, months[-1].split("-")))
        span = (y1 - y0) * 12 + (m1 - m0) + 1
        if len(months) < 0.6 * span:
            continue
        amounts = [r["amount_cents"] for r in rows]
        typical = _median(amounts)
        near = sum(1 for a in amounts if abs(a - typical) <= 0.25 * typical)
        if near < 0.6 * len(amounts):
            continue
        last = rows[-1]
        texts = (last["description"], last["raw_description"], last["bank_party"])
        phrase = _salary_phrase_from(last["description"] or last["raw_description"] or last["bank_party"] or "")
        if len(salary_norm(phrase)) < MIN_SALARY_PHRASE or not salary_phrase_in(texts, [phrase]):
            phrase = key
        out.append({
            "phrase": phrase, "count": len(rows), "months": len(months), "typical_cents": typical,
            "typical_day": _median([int(r["date"][8:10]) for r in rows]),
            "last_date": date.fromisoformat(last["date"]), "last": last,
            "matched": bool(phrases) and all(is_salary(r, phrases) for r in rows),
        })
    out.sort(key=lambda c: (-c["typical_cents"] * c["months"], c["phrase"].lower()))
    out = out[:max(0, int(limit))]
    for n, c in enumerate(out, 1):
        c["n"] = n
    return out


# ───────────────────────── colchón real y reparto ─────────────────────────

def colchon_real(today: date | None = None) -> dict:
    """Colchón real de Boursobank = saldo − suscripciones que aún se cobrarán
    este mes en Boursobank − cuotas aplazadas sin pagar que vencen este mes en
    Boursobank.

    Devuelve {'balance_cents', 'subs_due_cents', 'deferred_due_cents',
    'committed_cents', 'colchon_cents', 'subs_due' (lista), 'installments_due' (lista),
    'missing_fx' (bool), 'missing_fx_names' (lista)}. Si `missing_fx` es True hay
    suscripciones pendientes en una moneda sin tipo de cambio: no están restadas y
    el colchón sale más alto de lo real (avísalo en pantalla).
    """
    today = today or date.today()
    acc = account("boursobank")
    balance = acc["balance_cents"] if acc else 0
    subs_cents, subs = subscription_charges_due("Boursobank", today)
    inst_cents, insts = installments_due("Boursobank", today)
    return {
        "balance_cents": balance,
        "subs_due_cents": subs_cents,
        "deferred_due_cents": inst_cents,
        "committed_cents": subs_cents + inst_cents,
        "colchon_cents": balance - subs_cents - inst_cents,
        "subs_due": subs,
        "installments_due": insts,
        "missing_fx": any(s["eur_cents"] is None for s in subs),
        "missing_fx_names": [s["name"] for s in subs if s["eur_cents"] is None],
    }


def reparto(today: date | None = None) -> dict:
    """Estado del reparto de la nómina en el periodo de nómina en curso
    (`pay_period`). Para cada pieza: lo esperado (de los ajustes), lo hecho y
    si está completa.

    {'start', 'end',
     'salary':  {'expected_cents', 'done_cents', 'done',    # la nómina: ver `salary_received`
                 'mode' ('concepto' | 'falta' | 'manual'), 'needs_match' (bool: falta decir cuál
                 es la nómina), 'no_match' (bool: el concepto guardado no reconoce ningún ingreso
                 reciente), 'count', 'date' (día en que llegó la última, o None), 'phrases'},
     'mom':     {...},   # gastos de la categoría Familia desde Boursobank
     'savings': {..., 'in_cents', 'out_cents', 'net_cents'},   # `done_cents` es NETO: lo que entró al
                 ahorro menos lo que salió de él en el periodo (nunca menos de 0)
     'revolut': {..., 'weekly_cents', 'expected_count', 'done_count'}}  # traspasos Boursobank → Revolut
    """
    today = today or date.today()
    start, end = pay_period(today)
    s, e = start.isoformat(), end.isoformat()
    cfg = all_settings()

    def cents(key: str) -> int:
        try:
            return int(cfg.get(key) or 0)
        except ValueError:
            return 0

    with db.connect() as con:
        ids = {r["key"]: r["id"] for r in con.execute("SELECT id, key FROM accounts")}
        bourso, revolut = ids.get("boursobank"), ids.get("revolut")
        mom = con.execute(
            "SELECT IFNULL(SUM(-t.amount_cents), 0) FROM transactions t"
            " JOIN categories c ON c.id = t.category_id"
            " WHERE t.kind = 'gasto' AND t.pending = 0 AND c.key = 'familia' AND t.account_id = ?"
            " AND t.date >= ? AND t.date <= ?", (bourso, s, e)).fetchone()[0]
        saved_in, saved_out = _savings_flow(con, s, e)
        row = con.execute(
            "SELECT COUNT(*) AS n, IFNULL(SUM(-amount_cents), 0) AS total FROM transactions"
            " WHERE kind = 'traspaso' AND account_id = ? AND counterpart_account_id = ?"
            " AND date >= ? AND date <= ?", (bourso, revolut, s, e)).fetchone()

    def piece(expected: int, done: int) -> dict:
        return {"expected_cents": expected, "done_cents": done,
                "done": done > 0 and done >= round(expected * 0.9)}

    weekly = cents("revolut_weekly_cents")
    weeks = max(1, round(((end - start).days + 1) / 7))
    revolut_piece = piece(weekly * weeks, row["total"]) | {
        "weekly_cents": weekly, "expected_count": weeks, "done_count": row["n"]}
    revolut_piece["done"] = row["n"] >= weeks
    sal = salary_received(start, end)
    salary = piece(cents("salary_cents"), sal["cents"]) | {
        "mode": sal["mode"], "needs_match": sal["mode"] == "falta", "count": sal["count"],
        "date": sal["date"], "phrases": sal["phrases"], "no_match": sal["no_match"]}
    return {
        "start": start, "end": end,
        "salary": salary,
        "mom": piece(cents("mom_cents"), mom),
        # Lo ahorrado en el periodo es NETO: lo que entró al ahorro menos lo que salió de él. Meter
        # 900 y sacar 700 no es haber apartado 900 (con las libretas que no enseña el banco hay
        # muchas idas y vueltas). `in_cents` / `out_cents` dan las dos partes para decirlo.
        "savings": piece(cents("savings_cents"), max(0, saved_in - saved_out)) | {
            "in_cents": saved_in, "out_cents": saved_out, "net_cents": saved_in - saved_out},
        "revolut": revolut_piece,
    }


# ───────────────────────── datos de ejemplo y chat ─────────────────────────

def has_demo() -> bool:
    """True si queda alguna fila de ejemplo (is_demo = 1) en la base de datos."""
    with db.connect() as con:
        return bool(con.execute(
            "SELECT EXISTS(SELECT 1 FROM transactions WHERE is_demo = 1)"
            " OR EXISTS(SELECT 1 FROM subscriptions WHERE is_demo = 1)"
            " OR EXISTS(SELECT 1 FROM deferred_plans WHERE is_demo = 1)"
            " OR EXISTS(SELECT 1 FROM savings_withdrawals WHERE is_demo = 1)").fetchone()[0])


def chat_messages(limit: int = 100) -> list[dict]:
    """Últimos mensajes del asistente, del más antiguo al más reciente."""
    with db.connect() as con:
        rows = con.execute(
            "SELECT * FROM chat_messages ORDER BY id DESC LIMIT ?", (int(limit),)).fetchall()
    return [dict(r) for r in rows][::-1]


def add_chat_message(role: str, content: str) -> int:
    with db.connect() as con:
        return con.execute(
            "INSERT INTO chat_messages (role, content) VALUES (?, ?)", (role, content)).lastrowid


def clear_chat() -> None:
    with db.connect() as con:
        con.execute("DELETE FROM chat_messages")
        con.execute("DELETE FROM assistant_proposals")      # las tarjetas del asistente van con la conversación


_NOT_COUNTABLE = "este movimiento no se puede sacar de los totales desde aquí"


def set_counted(tx_id: int, counted: bool) -> bool:
    """«No contar» / «volver a contar» un movimiento en los totales, sin tocar ningún saldo.

    No contar: un gasto, ingreso o reembolso pasa a ser un traspaso sin otra cuenta (dinero que
    solo pasa por la cuenta: una fianza, algo que se adelanta); conserva su importe con su signo,
    su cuenta y su fecha, y deja de sumar como gasto o ingreso. Volver a contar: ese traspaso sin
    otra cuenta vuelve a ser gasto (si salió) o ingreso (si entró), sin categoría.
    Devuelve False si no existe; ValueError si está pendiente en el banco, es parte de una
    retirada del ahorro o es un traspaso entre dos cuentas de Hucha."""
    with db.connect() as con:
        old = con.execute("SELECT * FROM transactions WHERE id = ?", (tx_id,)).fetchone()
        if old is None:
            return False
        if old["pending"]:
            raise ValueError(_PENDING_EDIT)
        link, _w = _linked_withdrawal(con, old)
        if link or _claimed_withdrawal(con, old) is not None:
            raise ValueError(_LINKED_EDIT)
        if counted:
            if old["kind"] != "traspaso" or old["counterpart_account_id"]:
                raise ValueError(_NOT_COUNTABLE)
            kind = "gasto" if old["amount_cents"] < 0 else "ingreso"
        else:
            if old["kind"] not in ("gasto", "ingreso", "reembolso"):
                raise ValueError(_NOT_COUNTABLE)
            kind = "traspaso"
        con.execute("UPDATE transactions SET kind = ?, category_id = NULL, counterpart_account_id = NULL"
                    " WHERE id = ?", (kind, tx_id))
    return True
