-- Esquema de Hucha ANTES de la contraseña, Claude y los bancos (commit 0e84296, app/db.py).
-- Lo usa tests/test_esquema.py para comprobar que una base antigua se migra sin perder nada.
-- No editar.

CREATE TABLE IF NOT EXISTS accounts (
    id INTEGER PRIMARY KEY,
    key TEXT NOT NULL UNIQUE
        CHECK (key IN ('revolut','swile','boursobank','lep','livret_a')),
    name TEXT NOT NULL,
    kind TEXT NOT NULL CHECK (kind IN ('pago','tickets','nomina','ahorro')),
    balance_cents INTEGER NOT NULL DEFAULT 0,      -- saldo actual
    monthly_allowance_cents INTEGER,               -- p. ej. Swile: 24000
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
