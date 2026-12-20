"""Esquema: una base creada con el esquema antiguo se migra sola, sin perder datos, las veces que haga falta."""
import sqlite3
from pathlib import Path

OLD_SCHEMA = Path(__file__).parent / "fixtures" / "esquema_antiguo.sql"

NEW_TABLES = {
    "sessions": {"token_hash", "created_at", "last_seen", "expires_at", "user_agent"},
    "login_attempts": {"id", "at", "ok", "client"},
    "category_rules": {"id", "pattern", "category_id", "source", "hits", "created_at", "updated_at", "origin"},
    "weekly_summaries": {"week_start", "text", "model", "figures_hash", "created_at"},
    "bank_connections": {"id", "account_key", "aspsp_name", "aspsp_country", "session_id", "valid_until", "status",
                         "psu_headers", "created_at", "authorized_at", "last_sync", "next_sync_after",
                         "last_error", "history_from"},
    "bank_accounts": {"id", "connection_id", "uid", "identification_hash", "iban_tail", "name", "product",
                      "cash_account_type", "currency", "hucha_account", "balance_cents", "balance_at"},
    "bank_auth_states": {"state", "account_key", "aspsp_name", "aspsp_country", "authorization_id",
                         "redirect_url", "valid_until", "created_at"},
    "bank_ignored": {"external_id", "reason", "created_at"},
    "bank_party_rules": {"id", "party", "debit", "label", "kind", "other_account", "undo", "created_at", "updated_at"},
}
NEW_SETTINGS = {"auth_password_hash": "", "ai_auto_categorize": "1", "ai_weekly_summary": "1",
                "eb_app_id": "", "eb_redirect_url": ""}


def _columns(con, table):
    return {r[1] for r in con.execute(f"PRAGMA table_info({table})")}


def _old_database(path):
    con = sqlite3.connect(path)
    con.executescript(OLD_SCHEMA.read_text(encoding="utf-8"))
    con.execute("INSERT INTO accounts (id, key, name, kind, balance_cents) VALUES (1, 'revolut', 'Revolut', 'pago', 12345)")
    con.execute("INSERT INTO categories (id, key, name) VALUES (1, 'comida', 'Comida')")
    con.execute("INSERT INTO transactions (id, account_id, date, description, amount_cents, category_id, kind, external_id)"
                " VALUES (7, 1, '2026-12-01', 'Panadería', -250, 1, 'gasto', 'x:1')")
    con.execute("INSERT INTO settings (key, value) VALUES ('salary_cents', '199900'), ('anthropic_api_key', 'no-tocar')")
    con.commit()
    con.close()


def test_old_database_migrates_and_keeps_data(db_path):
    from app import db, repo
    _old_database(db_path)
    con = sqlite3.connect(db_path)
    assert "pending" not in _columns(con, "transactions") and "sessions" not in \
        {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    con.close()

    db.init()
    db.init()          # idempotente
    db.init()

    con = sqlite3.connect(db_path)
    assert {"category_source", "raw_description", "pending", "balance_applied", "bank_code", "bank_claim"} \
        <= _columns(con, "transactions")
    for table, columns in NEW_TABLES.items():
        assert _columns(con, table) == columns, table
    # lo que ya había se queda como «fila normal»: sus saldos se movieron al apuntarla
    assert con.execute("SELECT balance_applied, bank_code FROM transactions WHERE id = 7").fetchone() == (None, None)
    row = con.execute("SELECT description, amount_cents, category_id, category_source, raw_description, pending,"
                      " external_id FROM transactions WHERE id = 7").fetchone()
    assert row == ("Panadería", -250, 1, None, None, 0, "x:1")
    assert con.execute("SELECT balance_cents FROM accounts WHERE key = 'revolut'").fetchone()[0] == 12345
    settings = dict(con.execute("SELECT key, value FROM settings"))
    assert settings["salary_cents"] == "199900" and settings["anthropic_api_key"] == "no-tocar"   # no se pisan
    for key, value in NEW_SETTINGS.items():
        assert settings[key] == value, key
    indexes = {r[0] for r in con.execute("SELECT name FROM sqlite_master WHERE type = 'index'")}
    assert {"ix_tx_pending", "ix_tx_uncategorised", "ix_sessions_expires"} <= indexes
    con.close()

    t = repo.transaction(7)
    assert t["category_source"] is None and t["raw_description"] is None and t["pending"] is False
    assert repo.transactions()[0]["pending"] is False


def test_new_database_has_the_same_shape(empty_db):
    """Una base nueva y una migrada acaban con las mismas columnas."""
    con = sqlite3.connect(empty_db)
    assert {"category_source", "raw_description", "pending", "balance_applied", "bank_code", "bank_claim"} \
        <= _columns(con, "transactions")
    for table, columns in NEW_TABLES.items():
        assert _columns(con, table) == columns, table
    con.close()


def test_new_columns_are_exposed_and_constraints_hold(empty_db):
    from app import db, repo
    import pytest
    tx = repo.add_transaction("revolut", 1200, "CB CARREFOUR 1234")
    with db.connect() as con:
        con.execute("UPDATE transactions SET category_source = 'claude', raw_description = 'CARTE 12/12 CARREFOUR',"
                    " pending = 1 WHERE id = ?", (tx,))
    t = repo.transaction(tx)
    assert (t["category_source"], t["raw_description"], t["pending"]) == ("claude", "CARTE 12/12 CARREFOUR", True)
    assert repo.transactions()[0]["pending"] is True
    with db.connect() as con:
        con.execute("INSERT INTO bank_connections (account_key, aspsp_name, aspsp_country) VALUES ('revolut', 'Revolut', 'FR')")
        cid = con.execute("SELECT id, status, psu_headers FROM bank_connections").fetchone()
        assert (cid["status"], cid["psu_headers"]) == ("pendiente", "[]")
        con.execute("INSERT INTO bank_accounts (connection_id, uid, identification_hash) VALUES (?, 'u', 'h')", (cid["id"],))
        con.execute("DELETE FROM bank_connections")      # ON DELETE CASCADE
        assert con.execute("SELECT COUNT(*) FROM bank_accounts").fetchone()[0] == 0
    for sql in ["INSERT INTO bank_connections (account_key, aspsp_name, aspsp_country) VALUES ('swile', 'x', 'FR')",
                "INSERT INTO category_rules (pattern, category_id, source) VALUES ('x', 1, 'otra')"]:
        with pytest.raises(sqlite3.IntegrityError):
            with db.connect() as con:
                con.execute(sql)


def test_password_hash_is_not_in_all_settings(empty_db):
    from app import auth, repo
    auth.set_password("frase-inventada-7")
    assert auth.has_password()
    assert "auth_password_hash" not in repo.all_settings()
