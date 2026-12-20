"""Base de datos SQLite de Hucha. Todos los importes se guardan en céntimos.

Este módulo es dueño del esquema. Nadie más crea ni altera tablas: si falta
una columna se añade aquí, en `_migrate`, con una migración idempotente.

La ruta se lee en cada `connect()` de la variable de entorno HUCHA_DB, para
que los tests puedan apuntar a una base temporal sin recargar módulos.
"""
import os
import sqlite3
import unicodedata
from pathlib import Path

DEFAULT_DB_PATH = Path(__file__).resolve().parent.parent / "data" / "hucha.db"

SCHEMA = """
CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE
        CHECK (key IN ('revolut','swile','boursobank','lep','livret_a')),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pago','tickets','nomina','ahorro')),
    balance_cents INTEGER NOT NULL DEFAULT 0,      -- saldo actual
    monthly_allowance_cents INTEGER,               -- p. ej. la recarga mensual de Swile
    connection TEXT NOT NULL DEFAULT 'manual'
        CHECK (connection IN ('manual','csv','enable_banking','swile')),
    connection_status TEXT NOT NULL DEFAULT 'sin_conectar'
        CHECK (connection_status IN ('sin_conectar','conectada','caducada')),
    last_sync TEXT,                                -- ISO 8601 o NULL
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS categories (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE,
    name TEXT NOT NULL,
    icon TEXT NOT NULL DEFAULT 'category',         -- nombre de Material Symbols
    color TEXT NOT NULL DEFAULT '#85948B',         -- hex
    monthly_limit_cents INTEGER,                   -- NULL = sin límite
    sort INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS transactions (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    date TEXT NOT NULL,                            -- AAAA-MM-DD
    description TEXT NOT NULL DEFAULT '',
    amount_cents INTEGER NOT NULL,                 -- negativo = sale dinero de account_id
    category_id INTEGER REFERENCES categories(id) ON DELETE SET NULL,
    kind TEXT NOT NULL DEFAULT 'gasto'
        CHECK (kind IN ('gasto','ingreso','traspaso','reembolso')),
    counterpart_account_id INTEGER REFERENCES accounts(id),  -- destino de un traspaso
    note TEXT,
    external_id TEXT UNIQUE,                       -- id del banco / enlace interno
    is_demo INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS savings_withdrawals (
    id INTEGER PRIMARY KEY,
    account_id INTEGER NOT NULL REFERENCES accounts(id),
    date TEXT NOT NULL,                            -- AAAA-MM-DD
    amount_cents INTEGER NOT NULL,                 -- positivo: lo que se sacó
    reason TEXT NOT NULL DEFAULT '',
    expects_refund INTEGER NOT NULL DEFAULT 0,
    refund_expected_cents INTEGER NOT NULL DEFAULT 0,
    refund_received_cents INTEGER NOT NULL DEFAULT 0,
    refunded_at TEXT,                              -- AAAA-MM-DD o NULL
    is_demo INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS settings (
    key TEXT PRIMARY KEY,
    value TEXT NOT NULL DEFAULT ''
);

CREATE TABLE IF NOT EXISTS chat_messages (
    id INTEGER PRIMARY KEY,
    role TEXT NOT NULL,                            -- 'user' | 'assistant'
    content TEXT NOT NULL,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS subscriptions (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    price_cents INTEGER NOT NULL,          -- en la moneda original
    currency TEXT NOT NULL DEFAULT 'EUR',
    country TEXT NOT NULL DEFAULT 'FR',
    billing_day INTEGER NOT NULL DEFAULT 1,
    account TEXT NOT NULL DEFAULT 'Revolut',
    shared INTEGER NOT NULL DEFAULT 0,
    platform TEXT,
    received_cents INTEGER NOT NULL DEFAULT 0,   -- EUR que recibo al mes por compartir
    refund_pct INTEGER NOT NULL DEFAULT 0,       -- % que me devuelve la empresa
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    is_demo INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS deferred_plans (
    id INTEGER PRIMARY KEY,
    name TEXT NOT NULL,
    provider TEXT NOT NULL DEFAULT 'Klarna',
    total_cents INTEGER NOT NULL,
    account TEXT NOT NULL DEFAULT 'Revolut',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    is_demo INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS deferred_installments (
    id INTEGER PRIMARY KEY,
    plan_id INTEGER NOT NULL REFERENCES deferred_plans(id) ON DELETE CASCADE,
    due_date TEXT NOT NULL,                -- AAAA-MM-DD
    amount_cents INTEGER NOT NULL,
    paid INTEGER NOT NULL DEFAULT 0
);

CREATE TABLE IF NOT EXISTS fx_rates (
    currency TEXT PRIMARY KEY,
    per_eur REAL NOT NULL,                 -- unidades de la moneda por 1 EUR
    fetched_at TEXT NOT NULL
);

-- ─── acceso (una sola contraseña, la del dueño) ───
CREATE TABLE IF NOT EXISTS sessions (
    token_hash TEXT PRIMARY KEY,           -- SHA-256 del token; el token solo vive en la cookie
    created_at TEXT,
    last_seen TEXT,
    expires_at TEXT,
    user_agent TEXT
);

CREATE TABLE IF NOT EXISTS login_attempts (
    id INTEGER PRIMARY KEY,
    at TEXT NOT NULL,                      -- ISO 8601 (UTC)
    ok INTEGER NOT NULL DEFAULT 0
);

-- ─── categorización y resumen con Claude ───
CREATE TABLE IF NOT EXISTS category_rules (
    id INTEGER PRIMARY KEY,
    pattern TEXT NOT NULL UNIQUE,
    category_id INTEGER NOT NULL REFERENCES categories(id) ON DELETE CASCADE,
    source TEXT NOT NULL DEFAULT 'manual' CHECK (source IN ('manual','claude','base')),
    hits INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now'))
);

CREATE TABLE IF NOT EXISTS weekly_summaries (
    week_start TEXT PRIMARY KEY,           -- lunes, AAAA-MM-DD
    text TEXT NOT NULL,
    model TEXT NOT NULL DEFAULT '',
    figures_hash TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- ─── conexión con los bancos (Enable Banking). La clave privada NO está aquí:
--     vive en un fichero junto a la base de datos (enablebanking.pem) ───
CREATE TABLE IF NOT EXISTS bank_connections (
    id INTEGER PRIMARY KEY,
    account_key TEXT NOT NULL UNIQUE CHECK (account_key IN ('boursobank','revolut')),
    aspsp_name TEXT NOT NULL,
    aspsp_country TEXT NOT NULL,
    session_id TEXT,
    valid_until TEXT,
    status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (status IN ('pendiente','conectada','caducada','error')),
    psu_headers TEXT NOT NULL DEFAULT '[]',
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    authorized_at TEXT,
    last_sync TEXT,
    next_sync_after TEXT,
    last_error TEXT,
    history_from TEXT
);

CREATE TABLE IF NOT EXISTS bank_accounts (
    id INTEGER PRIMARY KEY,
    connection_id INTEGER NOT NULL REFERENCES bank_connections(id) ON DELETE CASCADE,
    uid TEXT NOT NULL,
    identification_hash TEXT NOT NULL,
    iban_tail TEXT NOT NULL DEFAULT '',
    name TEXT NOT NULL DEFAULT '',
    product TEXT NOT NULL DEFAULT '',
    cash_account_type TEXT NOT NULL DEFAULT '',
    currency TEXT NOT NULL DEFAULT 'EUR',
    hucha_account TEXT,                    -- una de las cinco claves de cuenta, o NULL = no se usa
    balance_cents INTEGER,
    balance_at TEXT,
    UNIQUE(connection_id, identification_hash)
);

CREATE TABLE IF NOT EXISTS bank_auth_states (
    state TEXT PRIMARY KEY,
    account_key TEXT NOT NULL,
    aspsp_name TEXT NOT NULL,
    aspsp_country TEXT NOT NULL,
    authorization_id TEXT,
    redirect_url TEXT NOT NULL,
    valid_until TEXT,
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Movimientos del banco que no deben importarse nunca más (fusionados en un
-- traspaso, o borrados por el dueño).
CREATE TABLE IF NOT EXISTS bank_ignored (
    external_id TEXT PRIMARY KEY,
    reason TEXT NOT NULL DEFAULT '',
    created_at TEXT NOT NULL DEFAULT (datetime('now'))
);

-- Lo que el asistente PROPONE guardar, cambiar o borrar (app/assistant_actions.py). Nada se
-- escribe hasta que el dueño pulsa «Guardar» en la tarjeta: la ruta vuelve a validar `args`.
CREATE TABLE IF NOT EXISTS assistant_proposals (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    tool TEXT NOT NULL,                    -- nombre de la herramienta
    args TEXT NOT NULL,                    -- JSON: lo que pidió el modelo, tal cual
    data TEXT NOT NULL,                    -- JSON: lo ya validado (céntimos, fechas, estado previo)
    title TEXT NOT NULL,                   -- texto de la tarjeta
    lines TEXT NOT NULL DEFAULT '[]',      -- JSON: líneas de la tarjeta
    destructive INTEGER NOT NULL DEFAULT 0,
    status TEXT NOT NULL DEFAULT 'pendiente'
        CHECK (status IN ('pendiente','ejecutando','guardada','cancelada','deshecha','fallida')),
    result TEXT,                           -- JSON: enlace y lo necesario para deshacer
    error TEXT,
    created_at TEXT NOT NULL,              -- ISO 8601 (UTC)
    expires_at TEXT NOT NULL,
    resolved_at TEXT
);

-- Lo que el dueño ha decidido sobre los movimientos del banco de UNA otra parte (app/bank_sync.py,
-- «aprender»): al cambiar el tipo de uno en su hoja y decir «hacer lo mismo con los demás», los
-- que lleguen después de esa otra parte entran ya con ese tipo. `party`: el nombre normalizado
-- (minúsculas, sin acentos); `label`: tal como lo da el banco (solo se enseña en la app, nunca
-- sale de aquí); `debit`: 1 = dinero que sale hacia ella, 0 = que llega de ella.
CREATE TABLE IF NOT EXISTS bank_party_rules (
    id INTEGER PRIMARY KEY,
    party TEXT NOT NULL,
    debit INTEGER NOT NULL DEFAULT 1,
    label TEXT NOT NULL DEFAULT '',
    kind TEXT NOT NULL CHECK (kind IN ('gasto','ingreso','traspaso','reembolso')),
    other_account TEXT,                    -- en un traspaso: la otra cuenta de Hucha; NULL = fuera de Hucha
    undo TEXT,                             -- JSON: cómo estaban las filas que cambió y la regla anterior
    created_at TEXT NOT NULL DEFAULT (datetime('now')),
    updated_at TEXT NOT NULL DEFAULT (datetime('now')),
    UNIQUE(party, debit)
);
"""

# Se crean después de las migraciones: alguno usa columnas añadidas con ALTER.
INDEXES = """
CREATE INDEX IF NOT EXISTS ix_tx_date ON transactions(date DESC, id DESC);
CREATE INDEX IF NOT EXISTS ix_tx_account_date ON transactions(account_id, date DESC);
CREATE INDEX IF NOT EXISTS ix_tx_counterpart ON transactions(counterpart_account_id, date DESC);
CREATE INDEX IF NOT EXISTS ix_tx_category_date ON transactions(category_id, date DESC);
CREATE INDEX IF NOT EXISTS ix_tx_kind_date ON transactions(kind, date DESC);
CREATE INDEX IF NOT EXISTS ix_tx_demo ON transactions(is_demo);
CREATE INDEX IF NOT EXISTS ix_withdrawals_account_date ON savings_withdrawals(account_id, date DESC);
CREATE INDEX IF NOT EXISTS ix_installments_plan ON deferred_installments(plan_id, due_date);
CREATE INDEX IF NOT EXISTS ix_installments_due ON deferred_installments(due_date, paid);
CREATE INDEX IF NOT EXISTS ix_chat_created ON chat_messages(created_at, id);
CREATE INDEX IF NOT EXISTS ix_tx_pending ON transactions(pending) WHERE pending = 1;
CREATE INDEX IF NOT EXISTS ix_tx_uncategorised ON transactions(date DESC) WHERE category_id IS NULL;
CREATE INDEX IF NOT EXISTS ix_sessions_expires ON sessions(expires_at);
CREATE INDEX IF NOT EXISTS ix_login_attempts_at ON login_attempts(id DESC);
CREATE INDEX IF NOT EXISTS ix_tx_balance_review ON transactions(balance_applied) WHERE balance_applied < 0;
CREATE INDEX IF NOT EXISTS ix_bank_accounts_connection ON bank_accounts(connection_id);
CREATE INDEX IF NOT EXISTS ix_category_rules_category ON category_rules(category_id);
"""

# Columnas añadidas a tablas que ya existían en data/hucha.db: (tabla, columna, definición)
ADDED_COLUMNS = [
    ("subscriptions", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
    ("deferred_plans", "is_demo", "INTEGER NOT NULL DEFAULT 0"),
    # Movimientos: quién puso la categoría (NULL | 'manual' | 'regla' | 'claude'),
    # el texto original del banco (NULL si se escribió a mano) y si el banco aún no lo ha asentado.
    ("transactions", "category_source", "TEXT"),
    ("transactions", "raw_description", "TEXT"),
    ("transactions", "pending", "INTEGER NOT NULL DEFAULT 0"),
    # Freno de intentos por cliente: 'd:<dispositivo conocido>', 's:<sesión>', 'ip:<dirección>' (app/auth.py).
    ("login_attempts", "client", "TEXT NOT NULL DEFAULT ''"),
    # Movimientos importados del banco (external_id 'eb:…'): a qué saldo llevado A MANO se aplicó
    # la fila al importarla. NULL = fila normal (repo ajustó los saldos al crearla); 0 = a ninguno
    # (los saldos de las cuentas del banco los fija el banco); 1 = a la cuenta `account_id`;
    # 2 = a la contrapartida; -1 / -2 = ese lado está por decidir (traspaso del mismo día en que
    # se puso el saldo a mano o se conectó el banco). Ver repo._applied_effect y app/bank_sync.py.
    ("transactions", "balance_applied", "INTEGER"),
    # Tipo de operación según el banco (bank_transaction_code), p. ej. 'CARD_PAYMENT'. NULL si no lo da.
    ("transactions", "bank_code", "TEXT"),
    # Suscripciones con periodo gratis: día en que acaba (AAAA-MM-DD). Desde hoy hasta el primer
    # cobro de ese día en adelante la suscripción cuesta 0. NULL = sin periodo gratis
    # (repo.load_subscriptions).
    ("subscriptions", "trial_until", "TEXT"),
    # Movimientos del banco: nombre de la otra parte tal como lo da el banco (acreedor en una
    # salida, deudor en una entrada). No se enseña: sirve para volver a clasificar la fila.
    ("transactions", "bank_party", "TEXT"),
    # Movimientos del banco: 'tipo|descripción' que puso la importación la última vez. Si ya no
    # coincide con la fila, el dueño la ha cambiado a mano y la reclasificación no la toca.
    ("transactions", "bank_auto", "TEXT"),
    # Movimientos del banco: tipo de comercio (merchant_category_code, 4 cifras) que el banco da
    # en los pagos con tarjeta. NULL si no lo da. Lo lee la categorización (categorizer.MCC_CATEGORIES).
    ("transactions", "bank_mcc", "TEXT"),
    # Movimientos del banco: el día que la importación guardó la última vez (AAAA-MM-DD). Si la
    # fecha de la fila ya no es esa, la cambió el dueño y la importación no vuelve a tocarla.
    # NULL en las filas importadas antes de existir la columna (bank_sync._fix_known).
    ("transactions", "bank_date", "TEXT"),
    # Orden dentro del día de lo que llega del banco o de Swile: su posición en la lista que dan
    # (mayor = más reciente). NULL en lo apuntado a mano, que va arriba del día. Las filas
    # importadas antes de existir la columna reciben -id (se guardaron de la más nueva a la más
    # vieja, así que el id iba al revés); la siguiente sincronización les pone su posición real.
    ("transactions", "day_order", "INTEGER"),
    # Reglas de categorías que no puso el dueño (source 'claude'): de dónde salió la categoría.
    # NULL = la dijo Claude por el nombre; 'mcc' = el tipo de comercio que dice el banco;
    # 'busqueda' = Claude la buscó en internet. Solo cambia la etiqueta que se enseña
    # (app/categorizer.py); la precedencia sigue siendo la de `source`.
    ("category_rules", "origin", "TEXT"),
    # Traspaso con el ahorro que trajo el BANCO y que el dueño apuntó después a mano: por qué
    # apunte responde esa fila. NULL = por ninguno; 'retirada:<id>' = es el traspaso de esa
    # retirada del ahorro (no se creó otro); 'traspaso' = una aportación o traspaso apuntado a
    # mano (formulario o asistente). Cada fila responde por un solo apunte (repo._bank_twin).
    ("transactions", "bank_claim", "TEXT"),
]

# (key, name, icon, color, monthly_limit_cents)
DEFAULT_CATEGORIES = [
    ("comida", "Comida", "restaurant", "#5AF0B3", None),
    ("suscripciones", "Suscripciones", "autorenew", "#9DD2B6", None),
    ("transporte", "Transporte", "directions_bus", "#7DD3FC", None),
    ("ocio", "Ocio", "local_activity", "#C4B5FD", None),
    ("hogar", "Hogar", "home", "#FDE68A", None),
    ("ropa", "Ropa", "checkroom", "#F9A8D4", None),
    ("salud", "Salud", "medical_services", "#FCA5A5", None),
    ("familia", "Familia", "family_restroom", "#FDBA74", None),
    ("otros", "Otros", "category", "#85948B", None),
]

# El reparto mensual empieza SIN cifras (0 y día 1): cada dueño pone las suyas en Ajustes →
# Reparto. Aquí no va nunca el presupuesto de nadie (este fichero es público); los datos de
# ejemplo traen el suyo, inventado (seed.DEMO_REPARTO). tests/test_seguridad.py lo vigila.
REPARTO_SETTINGS = ("salary_cents", "mom_cents", "savings_cents", "revolut_weekly_cents",
                    "swile_monthly_cents", "payday")

DEFAULT_SETTINGS = {
    "salary_cents": "0",
    "mom_cents": "0",
    "savings_cents": "0",
    "revolut_weekly_cents": "0",
    "payday": "1",
    "swile_monthly_cents": "0",
    "anthropic_api_key": "",
    "anthropic_model": "",
    "auth_password_hash": "",     # scrypt; lo gestiona app/auth.py. Nunca se enseña.
    "ai_auto_categorize": "1",
    "ai_weekly_summary": "1",
    "eb_app_id": "",
    "eb_redirect_url": "",
    "theme": "claro",             # claro | oscuro | auto (el del dispositivo). Ver app/theme.py
    "proximos_aviso_dias": "5",   # Inicio → «Próximos pagos»: días de antelación del aviso (1-14). Ver app/proximos.py
    "salary_match": "",           # frases (una por línea) que identifican la transferencia de la nómina. Ver repo.is_salary
    "bank_savings_default": "lep",  # libreta (lep | livret_a) de los traspasos del banco que no dicen cuál. Ver bank_sync.classify
}


def db_path() -> Path:
    """Ruta de la base de datos; HUCHA_DB manda si está definida."""
    return Path(os.environ.get("HUCHA_DB") or DEFAULT_DB_PATH)


class _Connection(sqlite3.Connection):
    """Conexión que, usada con `with`, confirma (o deshace) y además se cierra."""

    def __exit__(self, exc_type, exc, tb):
        try:
            return super().__exit__(exc_type, exc, tb)
        finally:
            self.close()


def norm_text(value) -> str:
    """Texto para comparar sin distinguir mayúsculas ni acentos: 'Óptica' -> 'optica'.
    Disponible en SQL como `norm(columna)` en todas las conexiones de `connect()`."""
    if value is None:
        return ""
    text = unicodedata.normalize("NFKD", str(value))
    return "".join(ch for ch in text if not unicodedata.combining(ch)).casefold()


def connect() -> sqlite3.Connection:
    """Uso: `with db.connect() as con: ...` — lee las filas (fetchall/list) dentro del bloque."""
    path = db_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    con = sqlite3.connect(path, factory=_Connection, timeout=10)
    con.row_factory = sqlite3.Row
    con.execute("PRAGMA foreign_keys = ON")
    con.create_function("norm", 1, norm_text, deterministic=True)
    return con


def _columns(con: sqlite3.Connection, table: str) -> set[str]:
    return {r["name"] for r in con.execute(f"PRAGMA table_info({table})")}


def _migrate(con: sqlite3.Connection) -> None:
    for table, column, ddl in ADDED_COLUMNS:
        if column not in _columns(con, table):
            con.execute(f"ALTER TABLE {table} ADD COLUMN {column} {ddl}")
            if (table, column) == ("transactions", "day_order"):
                # Los pendientes se vuelven a guardar en cada sincronización (id alto) y suelen ser
                # lo último del día: arriba.
                con.execute("UPDATE transactions SET day_order = CASE WHEN pending = 1 THEN id ELSE -id END"
                            " WHERE is_demo = 0 AND ("
                            "external_id LIKE 'eb:%' OR external_id LIKE 'ebp:%'"
                            " OR external_id LIKE 'sw:%' OR external_id LIKE 'swp:%')")


def init() -> None:
    """Crea lo que falte. Se puede llamar todas las veces que se quiera."""
    with connect() as con:
        con.executescript(SCHEMA)
        _migrate(con)
        con.executescript(INDEXES)
        for sort, (key, name, icon, color, limit) in enumerate(DEFAULT_CATEGORIES):
            con.execute(
                "INSERT OR IGNORE INTO categories (key, name, icon, color, monthly_limit_cents, sort)"
                " VALUES (?,?,?,?,?,?)",
                (key, name, icon, color, limit, sort),
            )
        for key, value in DEFAULT_SETTINGS.items():
            con.execute("INSERT OR IGNORE INTO settings (key, value) VALUES (?, ?)", (key, value))
