"""Local SQLite connections and the bot's database operations."""

import logging
import os
import sqlite3
import time
from datetime import datetime
from pathlib import Path

from sqlite_schema import initialize_schema

DB_PATH = Path(
    os.environ.get("SQLITE_DB_PATH") or Path(__file__).resolve().parent / "data" / "wiz.sqlite3"
).expanduser().resolve()

OWNER_IDS = {8662263918}


def is_owner_user(user_id) -> bool:
    try:
        return int(user_id) in OWNER_IDS
    except (TypeError, ValueError):
        return False


def dict_row(cursor, row):
    return {column[0]: value for column, value in zip(cursor.description, row)}


class DictCursor(sqlite3.Cursor):
    def __init__(self, connection):
        super().__init__(connection)
        self.row_factory = dict_row


class Connection(sqlite3.Connection):
    def __exit__(self, *_):
        # The bot commits explicitly. Closing rolls back any unfinished work.
        self.close()


sqlite3.register_adapter(datetime, lambda value: value.isoformat(sep=" "))
sqlite3.register_converter("TIMESTAMP", lambda value: datetime.fromisoformat(value.decode()))


def get_db_connection() -> Connection:
    conn = sqlite3.connect(
        DB_PATH, uri=True, timeout=10, detect_types=sqlite3.PARSE_DECLTYPES, factory=Connection
    )
    conn.execute("PRAGMA foreign_keys = ON")
    return conn


# IN-PROCESS TTL CACHES
# Cuts DB round-trips for hot read paths.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

_gate_cache:    dict = {}
_gate_cache_ttl    = 30   # seconds — gate on/off rarely changes


_premium_cache: dict = {}
_premium_cache_ttl = 60   # seconds — used by sub.py

# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# USER FUNCTIONS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def get_user(user_id: int):
    with get_db_connection() as conn:
        cur = conn.cursor(factory=DictCursor)
        cur.execute("SELECT * FROM users WHERE user_id = ?", (user_id,))
        return cur.fetchone()


def create_user(user_id: int, username: str, first_name: str = None):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO users (user_id, username, first_name, credits, joined_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT (user_id) DO NOTHING
        """, (user_id, username, first_name, 150, datetime.now()))
        conn.commit()


def set_first_name(user_id: int, first_name: str):
    name = str(first_name or "").strip()[:64]
    if not name:
        return
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE users SET first_name=? WHERE user_id=?", (name, user_id))
        conn.commit()


def get_user_credits(user_id: int) -> int:
    with get_db_connection() as conn:
        row = conn.execute("SELECT credits FROM users WHERE user_id = ?", (user_id,)).fetchone()
        return row[0] if row else 0


def update_credits(user_id: int, new_credits: int):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE users SET credits = ? WHERE user_id = ?", (new_credits, user_id))
        conn.commit()


def deduct_credits_atomic(user_id: int, amount: int) -> int:
    """
    Atomically deducts `amount` credits in one SQL round-trip (floor 0).
    Replaces the racy get_user_credits() + update_credits() pattern.
    Returns new balance.
    """
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE users
               SET credits = MAX(credits - ?, 0)
             WHERE user_id = ?
         RETURNING credits
        """, (amount, user_id))
        row = cur.fetchone()
        conn.commit()
        new_credits = row[0] if row else 0
    return new_credits


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# STATS FUNCTIONS
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def update_user_stats(user_id: int, is_charged: bool):
    """Single combined query instead of two separate ones."""
    with get_db_connection() as conn:
        cur = conn.cursor()
        if is_charged:
            cur.execute("""
                UPDATE users
                   SET cc_checked = cc_checked + 1,
                       cc_charged = cc_charged + 1
                 WHERE user_id = ?
            """, (user_id,))
        else:
            cur.execute(
                "UPDATE users SET cc_checked = cc_checked + 1 WHERE user_id = ?",
                (user_id,)
            )
        conn.commit()


def increment_lifetime_stats(user_id: int, charged: int = 0, approved: int = 0, declined: int = 0):
    """
    Atomically increment the lifetime counter columns for a user in a single
    SQL round-trip.  Pass keyword arguments only for the counters that changed.

    CHARGED  — funds were actually deducted from the card.
    APPROVED — card is valid but no funds were deducted (auth-only / 3DS, etc.).
    DECLINED — card was rejected by the issuer.
    """
    if charged == 0 and approved == 0 and declined == 0:
        return  # nothing to do

    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            UPDATE users
               SET cc_charged_lifetime  = cc_charged_lifetime  + ?,
                   cc_approved_lifetime = cc_approved_lifetime + ?,
                   cc_declined_lifetime = cc_declined_lifetime + ?
             WHERE user_id = ?
        """, (charged, approved, declined, user_id))
        conn.commit()


def get_user_lifetime_stats(user_id: int) -> dict:
    """
    Return the lifetime checker statistics for a single user.
    Keys: cc_charged_lifetime, cc_approved_lifetime, cc_declined_lifetime.
    Returns zeros if the user row doesn't exist.
    """
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT cc_charged_lifetime, cc_approved_lifetime, cc_declined_lifetime
              FROM users
             WHERE user_id = ?
        """, (user_id,))
        row = cur.fetchone()
    if row:
        return {
            "cc_charged_lifetime":  row[0] or 0,
            "cc_approved_lifetime": row[1] or 0,
            "cc_declined_lifetime": row[2] or 0,
        }
    return {"cc_charged_lifetime": 0, "cc_approved_lifetime": 0, "cc_declined_lifetime": 0}


def get_all_lifetime_stats_totals() -> dict:
    """
    Return the sum of all lifetime counters across every user, plus the total
    user count.  Used by the /all admin command.
    """
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            SELECT
                COUNT(*)                          AS total_users,
                COALESCE(SUM(cc_charged_lifetime),  0) AS total_charged,
                COALESCE(SUM(cc_approved_lifetime), 0) AS total_approved,
                COALESCE(SUM(cc_declined_lifetime), 0) AS total_declined
              FROM users
        """)
        row = cur.fetchone()
    if row:
        return {
            "total_users":    row[0] or 0,
            "total_charged":  row[1] or 0,
            "total_approved": row[2] or 0,
            "total_declined": row[3] or 0,
        }
    return {"total_users": 0, "total_charged": 0, "total_approved": 0, "total_declined": 0}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GATE FUNCTIONS  — cached
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

def is_gate_enabled(gate: str) -> bool:
    now = time.monotonic()
    cached = _gate_cache.get(gate)
    if cached and now < cached[1]:
        return cached[0]

    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO gate_status (gate, is_enabled)
            VALUES (?, TRUE)
            ON CONFLICT (gate) DO NOTHING
        """, (gate,))
        cur.execute("SELECT is_enabled FROM gate_status WHERE gate = ?", (gate,))
        row = cur.fetchone()
        conn.commit()
        status = bool(row[0]) if row else True

    _gate_cache[gate] = (status, now + _gate_cache_ttl)
    return status


def set_gate_status(gate: str, enabled: bool):
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("""
            INSERT INTO gate_status (gate, is_enabled)
            VALUES (?, ?)
            ON CONFLICT (gate)
            DO UPDATE SET
                is_enabled = EXCLUDED.is_enabled,
                updated_at = CURRENT_TIMESTAMP
        """, (gate, enabled))
        conn.commit()
    _gate_cache[gate] = (enabled, time.monotonic() + _gate_cache_ttl)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GATE REGISTRY + BULK OPERATIONS
# ALL_GATES is the canonical list of gate keys. Keep in sync with
# every is_gate_enabled("<key>") call site in gates/, mass_gates/,
# tools/ and split.py.
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━

ALL_GATES: tuple = (
    # ── Single auth / charge gates ──
    "st",    # Stripe 1$
    "sh",    # Shopify
    "sp",    # Shopify 1$
    "pg",    # Payglocal 0.10$
    "hc",    # Shopify 5$
    "pf",    # PayFast
    "vbv",   # 3DS / VBV lookup
    "ft",    # FatZebra
    "bl",    # BluePay
    "pp",    # PayPal
    "at",    # Authorize.Net
    "pw",    # Payway
    "rz",    # Razorpay
    "pyu",   # PayU
    "b3",    # Braintree
    "py",    # Pyyup
    "nmi",   # NMI
    "nmi2",  # Payflow
    "sk",    # SK based
    "chk",   # Chk auth
    "ch",    # Chase auth
    "cl",    # Chargebee
    # ── Mass gates ──
    "msh",   # Mass Stripe / SK hit
    "mst",   # Mass Stripe
    "msk",   # Mass SK
    "mchk",  # Mass check
    "mrz",   # Mass Razorpay
    "mpp",   # Mass PayPal
    # ── Tools ──
    "scr",   # Telegram scraper
    "clean", # Card cleaner / splitter / shuffler
)


def is_known_gate(gate: str) -> bool:
    return gate in ALL_GATES


def get_all_gate_status() -> dict:
    """Return {gate: is_enabled} for every known gate."""
    status = {g: True for g in ALL_GATES}
    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.execute("SELECT gate, is_enabled FROM gate_status")
        rows = cur.fetchall()
    now = time.monotonic()
    for gate, enabled in rows:
        enabled = bool(enabled)
        status[gate] = enabled
        _gate_cache[gate] = (enabled, now + _gate_cache_ttl)
    return status


def set_gate_status_bulk(enabled: bool, gates=None) -> list:
    """
    Set every gate in `gates` (default: ALL_GATES) to `enabled`.
    Returns the list of gate names that were changed.
    """
    targets = list(ALL_GATES if gates is None else gates)
    if not targets:
        return []

    with get_db_connection() as conn:
        cur = conn.cursor()
        cur.executemany("""
            INSERT INTO gate_status (gate, is_enabled)
            VALUES (?, ?)
            ON CONFLICT (gate) DO UPDATE SET
                is_enabled = EXCLUDED.is_enabled,
                updated_at = CURRENT_TIMESTAMP
        """, [(g, enabled) for g in targets])
        conn.commit()

    now = time.monotonic()
    for g in targets:
        _gate_cache[g] = (enabled, now + _gate_cache_ttl)
    return targets


def clear_gate_cache(gate: str = None):
    """Drop cached gate status for one gate, or all gates if None."""
    if gate is None:
        _gate_cache.clear()
    else:
        _gate_cache.pop(gate, None)


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━
# GLOBAL PROXY POOL  — owner-managed, shared across all users
# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━



def add_global_proxy(proxy: str) -> str:
    """
    Insert a proxy into global_proxies (UNIQUE constraint prevents duplicates).
    Returns 'added' if new, 'exists' if already present.
    """
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                INSERT INTO global_proxies (proxy)
                VALUES (?)
                ON CONFLICT (proxy) DO NOTHING
            """, (proxy,))
            inserted = cur.rowcount
            conn.commit()
        return 'added' if inserted else 'exists'
    except Exception as e:
        logging.error(f"[DB] add_global_proxy error: {e}")
        return 'error'


def remove_global_proxy(proxy: str) -> bool:
    """Remove a specific proxy from the global pool. Returns True if deleted."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("DELETE FROM global_proxies WHERE proxy = ?", (proxy,))
            deleted = cur.rowcount
            conn.commit()
        return deleted > 0
    except Exception as e:
        logging.error(f"[DB] remove_global_proxy error: {e}")
        return False


def clear_global_proxies() -> int:
    """Delete all proxies from the global pool. Returns count deleted."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM global_proxies")
            count = cur.fetchone()[0]
            cur.execute("DELETE FROM global_proxies")
            conn.commit()
        return count
    except Exception as e:
        logging.error(f"[DB] clear_global_proxies error: {e}")
        return 0


def get_global_proxies() -> list:
    """Return all proxy strings from the global pool (status = active)."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT proxy FROM global_proxies
                WHERE status = 'active'
                   OR cooldown_until IS NULL
                   OR cooldown_until <= CURRENT_TIMESTAMP
                ORDER BY id
            """)
            rows = cur.fetchall()
        return [row[0] for row in rows]
    except Exception as e:
        logging.error(f"[DB] get_global_proxies error: {e}")
        return []


def get_global_proxy_count() -> int:
    """Return total count of proxies in the global pool."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("SELECT COUNT(*) FROM global_proxies")
            return cur.fetchone()[0]
    except Exception as e:
        logging.error(f"[DB] get_global_proxy_count error: {e}")
        return 0


def mark_proxy_success(proxy: str):
    """Increment success_count and clear any cooldown for a proxy."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE global_proxies
                   SET success_count  = success_count + 1,
                       status         = 'active',
                       cooldown_until = NULL,
                       last_used      = CURRENT_TIMESTAMP
                 WHERE proxy = ?
            """, (proxy,))
            conn.commit()
    except Exception as e:
        logging.error(f"[DB] mark_proxy_success error: {e}")


def mark_proxy_failed(proxy: str, cooldown_seconds: int = 300):
    """Increment fail_count and set a cooldown_until timestamp."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE global_proxies
                   SET fail_count     = fail_count + 1,
                       status         = 'cooldown',
                       cooldown_until = datetime('now', printf('%+d seconds', ?)),
                       last_used      = CURRENT_TIMESTAMP
                 WHERE proxy = ?
            """, (cooldown_seconds, proxy))
            conn.commit()
    except Exception as e:
        logging.error(f"[DB] mark_proxy_failed error: {e}")


def reset_failed_proxies():
    """Reset all proxies whose cooldown has expired back to active."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                UPDATE global_proxies
                   SET status         = 'active',
                       cooldown_until = NULL
                 WHERE status = 'cooldown'
                   AND cooldown_until <= CURRENT_TIMESTAMP
            """)
            reset_count = cur.rowcount
            conn.commit()
        return reset_count
    except Exception as e:
        logging.error(f"[DB] reset_failed_proxies error: {e}")
        return 0


def proxy_statistics() -> dict:
    """Return aggregate statistics for the global proxy pool."""
    try:
        with get_db_connection() as conn:
            cur = conn.cursor()
            cur.execute("""
                SELECT
                    COUNT(*)                                         AS total,
                    SUM(CASE WHEN status = 'active' THEN 1 ELSE 0 END) AS active,
                    SUM(CASE WHEN status = 'cooldown'
                              AND cooldown_until > CURRENT_TIMESTAMP THEN 1 ELSE 0 END) AS on_cooldown,
                    AVG(fail_count)                                  AS avg_fail_count
                FROM global_proxies
            """)
            row = cur.fetchone()
        if row:
            return {
                "total":         row[0] or 0,
                "active":        row[1] or 0,
                "on_cooldown":   row[2] or 0,
                "avg_fail_count": float(row[3] or 0),
            }
        return {}
    except Exception as e:
        logging.error(f"[DB] proxy_statistics error: {e}")
        return {}


# ━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━━


def clear_database_caches():
    _gate_cache.clear()
    _premium_cache.clear()


DB_PATH.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
DB_PATH.touch(mode=0o600, exist_ok=True)
with get_db_connection() as conn:
    initialize_schema(conn)
    if conn.execute("PRAGMA journal_mode = WAL").fetchone()[0] != "wal":
        raise RuntimeError("SQLite needs a filesystem that supports WAL")
