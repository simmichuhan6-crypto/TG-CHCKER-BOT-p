"""SQLite schema shared by the bot, backup validation, and migration."""

import sqlite3

APPLICATION_ID = 0x57495A33
SCHEMA_VERSION = 1

SCHEMA_SQL = """
CREATE TABLE IF NOT EXISTS users (
    user_id    INTEGER PRIMARY KEY,
    username   TEXT,
    credits    INTEGER DEFAULT 0,
    cc_checked INTEGER DEFAULT 0,
    cc_charged INTEGER DEFAULT 0,
    joined_at  TIMESTAMP,
    first_name TEXT,
    is_premium INTEGER DEFAULT 0,
    premium_expiry TIMESTAMP,
    cc_charged_lifetime INTEGER DEFAULT 0,
    cc_approved_lifetime INTEGER DEFAULT 0,
    cc_declined_lifetime INTEGER DEFAULT 0,
    cards_generated INTEGER DEFAULT 0,
    fake_generated INTEGER DEFAULT 0,
    site_lookups INTEGER DEFAULT 0,
    sk_checked INTEGER DEFAULT 0,
    sk_charged INTEGER DEFAULT 0
);

CREATE TABLE IF NOT EXISTS proxies (
    id       INTEGER PRIMARY KEY AUTOINCREMENT,
    user_id  BIGINT NOT NULL,
    proxy    TEXT NOT NULL,
    added_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS gate_status (
    gate       TEXT PRIMARY KEY,
    is_enabled BOOLEAN DEFAULT TRUE,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS global_proxies (
    id             INTEGER PRIMARY KEY AUTOINCREMENT,
    proxy          TEXT UNIQUE NOT NULL,
    status         TEXT DEFAULT 'active',
    fail_count     INTEGER DEFAULT 0,
    success_count  INTEGER DEFAULT 0,
    cooldown_until TIMESTAMP,
    last_used      TIMESTAMP,
    created_at     TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS receipts (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    receipt_id   TEXT UNIQUE,
    user_id      BIGINT,
    plan         TEXT,
    amount_paid  REAL,
    purchased_on TIMESTAMP,
    expires_on   TIMESTAMP
);

CREATE TABLE IF NOT EXISTS codes (
    code       TEXT PRIMARY KEY,
    credits    INTEGER,
    claimed_by BIGINT,
    claimed_at TIMESTAMP,
    plan_name TEXT,
    duration_seconds BIGINT,
    created_by BIGINT,
    expires_at TIMESTAMP
);

CREATE TABLE IF NOT EXISTS banned_users (
    user_id   INTEGER PRIMARY KEY,
    banned_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bot_settings (
    key   TEXT PRIMARY KEY,
    value TEXT
);

CREATE TABLE IF NOT EXISTS payment_tracks (
    track_id    TEXT PRIMARY KEY,
    user_id     BIGINT,
    plan        TEXT,
    price_usd   REAL,
    pay_amount  TEXT,
    currency    TEXT,
    network     TEXT,
    address     TEXT,
    invoice_url TEXT,
    order_id    TEXT,
    status      TEXT DEFAULT 'Pending',
    created_at  TIMESTAMP DEFAULT CURRENT_TIMESTAMP,
    paid_at     TIMESTAMP
);

CREATE TABLE IF NOT EXISTS bot_state (
    key        TEXT PRIMARY KEY,
    value      TEXT NOT NULL,
    updated_at TIMESTAMP DEFAULT CURRENT_TIMESTAMP
);

CREATE TABLE IF NOT EXISTS clean_ops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id       TEXT UNIQUE,
    user_id     INTEGER,
    input_name  TEXT,
    total_lines INTEGER,
    valid       INTEGER,
    invalid     INTEGER,
    duplicates  INTEGER,
    expired     INTEGER,
    ts          TEXT
);

CREATE TABLE IF NOT EXISTS split_ops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id       TEXT UNIQUE,
    user_id     INTEGER,
    source_name TEXT,
    total_cards INTEGER,
    chunk_size  INTEGER,
    chunks      INTEGER,
    ts          TEXT
);

CREATE TABLE IF NOT EXISTS shuffle_ops (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    op_id       TEXT UNIQUE,
    user_id     INTEGER,
    source_name TEXT,
    card_count  INTEGER,
    ts          TEXT
);

CREATE INDEX IF NOT EXISTS idx_payment_tracks_user ON payment_tracks(user_id);
CREATE INDEX IF NOT EXISTS idx_payment_tracks_status ON payment_tracks(status);
CREATE INDEX IF NOT EXISTS idx_receipts_user_purchase ON receipts(user_id, purchased_on DESC, id DESC);
"""


def initialize_schema(connection):
    if sqlite3.sqlite_version_info < (3, 35, 0):
        raise RuntimeError("SQLite 3.35 or newer is required")
    app_id = connection.execute("PRAGMA application_id").fetchone()[0]
    version = connection.execute("PRAGMA user_version").fetchone()[0]
    if (app_id, version) == (APPLICATION_ID, SCHEMA_VERSION):
        return
    if app_id or version or connection.execute("SELECT 1 FROM sqlite_schema LIMIT 1").fetchone():
        raise ValueError("The configured SQLite file has an unsupported schema")
    connection.executescript(
        f"BEGIN IMMEDIATE;\n{SCHEMA_SQL}\n"
        f"PRAGMA application_id = {APPLICATION_ID};\n"
        f"PRAGMA user_version = {SCHEMA_VERSION};\nCOMMIT;"
    )
