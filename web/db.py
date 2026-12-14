"""DB backend: SQLite (local file, default) or Postgres (DATABASE_URL set).

Vercel's serverless functions have no persistent filesystem, so hosted mode
on Vercel needs Postgres (e.g. Vercel Postgres / Neon, or Supabase) instead
of the SQLite file. Local mode keeps using the SQLite file unchanged - it
runs on your own machine, which does have a persistent disk.

This module is a thin portability shim, not an ORM: it translates the `?`
placeholders and sqlite3.Row/.lastrowid conventions the rest of app.py
already uses onto whichever backend is active, so app.py's query text and
call sites don't need two copies.
"""
from __future__ import annotations

import os
import re
import sqlite3

DATABASE_URL = os.environ.get("DATABASE_URL", "").strip()
IS_PG = DATABASE_URL.startswith(("postgres://", "postgresql://"))

if IS_PG:
    import psycopg
    from psycopg.rows import dict_row
    IntegrityError = psycopg.IntegrityError
else:
    IntegrityError = sqlite3.IntegrityError

_PLACEHOLDER = re.compile(r"\?")


class Row(dict):
    """dict with both row['col'] and row.col access, matching sqlite3.Row call sites."""
    def __getattr__(self, name):
        try:
            return self[name]
        except KeyError as e:
            raise AttributeError(name) from e


class PgCursor:
    """Wraps a psycopg cursor so call sites written for sqlite3 work unchanged:
    '?' placeholders, .fetchone()/.fetchall() as dict-like Row, .lastrowid via
    RETURNING id (only for the INSERT statements in this app, all of which
    target a table with an `id` primary key)."""
    def __init__(self, cur):
        self._cur = cur
        self.lastrowid = None
        self.rowcount = 0

    def execute(self, sql, params=()):
        sql = _PLACEHOLDER.sub("%s", sql)
        stripped = sql.strip().upper()
        if stripped.startswith("INSERT") and "RETURNING" not in stripped:
            sql += " RETURNING id"
        self._cur.execute(sql, params)
        self.rowcount = self._cur.rowcount
        if stripped.startswith("INSERT"):
            row = self._cur.fetchone()
            self.lastrowid = row["id"] if row else None
        return self

    def fetchone(self):
        row = self._cur.fetchone()
        return Row(row) if row is not None else None

    def fetchall(self):
        return [Row(r) for r in self._cur.fetchall()]


class PgConn:
    """Wraps a psycopg connection to match the sqlite3.Connection calls app.py makes."""
    def __init__(self, conn):
        self._conn = conn

    def execute(self, sql, params=()):
        if sql.strip().upper() == "BEGIN IMMEDIATE":
            return self  # psycopg starts a transaction implicitly; nothing to do
        return PgCursor(self._conn.cursor()).execute(sql, params)

    def commit(self):
        self._conn.commit()

    def rollback(self):
        self._conn.rollback()

    def close(self):
        self._conn.close()


def connect():
    """Open one connection for this request/process. Call sites treat the
    result like a sqlite3.Connection (see PgConn/PgCursor above)."""
    if IS_PG:
        conn = psycopg.connect(DATABASE_URL, row_factory=dict_row, autocommit=False)
        return PgConn(conn)
    if os.environ.get("VERCEL"):
        # Vercel's filesystem is read-only outside /tmp, and /tmp is wiped
        # between invocations - a SQLite file there would silently lose all
        # data on every cold start instead of giving a clear error.
        raise RuntimeError(
            "Running on Vercel without DATABASE_URL set - set it to a Postgres "
            "connection string (e.g. Vercel Postgres / Neon, or Supabase). "
            "SQLite has no persistent disk on Vercel."
        )
    conn = sqlite3.connect(os.environ.get("DATABASE_PATH") or "buddy.db", isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


SQLITE_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id INTEGER PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  credits INTEGER NOT NULL DEFAULT 0, profile TEXT NOT NULL DEFAULT '',
  signup_ip TEXT, created_at TEXT DEFAULT CURRENT_TIMESTAMP,
  tier TEXT NOT NULL DEFAULT 'free',
  dodo_customer_id TEXT, dodo_subscription_id TEXT,
  free_credits_renewed_at TEXT, pro_credits_renewed_at TEXT);
CREATE TABLE IF NOT EXISTS applications (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  company TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'drafted',
  fit_score INTEGER, posting TEXT DEFAULT '', evaluation TEXT DEFAULT '',
  cover_letter TEXT DEFAULT '', cv_bullets TEXT DEFAULT '', notes TEXT DEFAULT '',
  created_at TEXT DEFAULT CURRENT_TIMESTAMP);
CREATE TABLE IF NOT EXISTS ledger (
  id INTEGER PRIMARY KEY, user_id INTEGER NOT NULL, delta INTEGER NOT NULL,
  reason TEXT NOT NULL, ref TEXT UNIQUE, created_at TEXT DEFAULT CURRENT_TIMESTAMP);
"""

PG_SCHEMA = """
CREATE TABLE IF NOT EXISTS users (
  id SERIAL PRIMARY KEY, email TEXT UNIQUE NOT NULL, pw_hash TEXT NOT NULL,
  credits INTEGER NOT NULL DEFAULT 0, profile TEXT NOT NULL DEFAULT '',
  signup_ip TEXT, created_at TIMESTAMPTZ DEFAULT now(),
  tier TEXT NOT NULL DEFAULT 'free',
  dodo_customer_id TEXT, dodo_subscription_id TEXT,
  free_credits_renewed_at DATE, pro_credits_renewed_at DATE);
CREATE TABLE IF NOT EXISTS applications (
  id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL REFERENCES users(id),
  company TEXT NOT NULL, role TEXT NOT NULL, status TEXT NOT NULL DEFAULT 'drafted',
  fit_score INTEGER, posting TEXT DEFAULT '', evaluation TEXT DEFAULT '',
  cover_letter TEXT DEFAULT '', cv_bullets TEXT DEFAULT '', notes TEXT DEFAULT '',
  created_at TIMESTAMPTZ DEFAULT now());
CREATE TABLE IF NOT EXISTS ledger (
  id SERIAL PRIMARY KEY, user_id INTEGER NOT NULL, delta INTEGER NOT NULL,
  reason TEXT NOT NULL, ref TEXT UNIQUE, created_at TIMESTAMPTZ DEFAULT now());
ALTER TABLE users ADD COLUMN IF NOT EXISTS signup_ip TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS tier TEXT NOT NULL DEFAULT 'free';
ALTER TABLE users ADD COLUMN IF NOT EXISTS dodo_customer_id TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS dodo_subscription_id TEXT;
ALTER TABLE users ADD COLUMN IF NOT EXISTS free_credits_renewed_at DATE;
ALTER TABLE users ADD COLUMN IF NOT EXISTS pro_credits_renewed_at DATE;
"""

# Columns added after the first SQLite release of this app - CREATE TABLE IF
# NOT EXISTS silently skips an existing table, so each must be migrated in
# by hand (Postgres gets these for free via ADD COLUMN IF NOT EXISTS above).
_SQLITE_MIGRATIONS = {
    "signup_ip": "ALTER TABLE users ADD COLUMN signup_ip TEXT",
    "tier": "ALTER TABLE users ADD COLUMN tier TEXT NOT NULL DEFAULT 'free'",
    "dodo_customer_id": "ALTER TABLE users ADD COLUMN dodo_customer_id TEXT",
    "dodo_subscription_id": "ALTER TABLE users ADD COLUMN dodo_subscription_id TEXT",
    "free_credits_renewed_at": "ALTER TABLE users ADD COLUMN free_credits_renewed_at TEXT",
    "pro_credits_renewed_at": "ALTER TABLE users ADD COLUMN pro_credits_renewed_at TEXT",
}


def init_db(local_mode: bool):
    conn = connect()
    if IS_PG:
        for stmt in PG_SCHEMA.strip().split(";"):
            if stmt.strip():
                conn.execute(stmt)
        conn.commit()
    else:
        with sqlite3.connect(os.environ.get("DATABASE_PATH") or "buddy.db") as raw:
            raw.executescript(SQLITE_SCHEMA)
            cols = {r[1] for r in raw.execute("PRAGMA table_info(users)")}
            for col, stmt in _SQLITE_MIGRATIONS.items():
                if col not in cols:
                    raw.execute(stmt)
            if local_mode:
                raw.execute(
                    "INSERT OR IGNORE INTO users (id, email, pw_hash, credits) VALUES (1, 'local@localhost', '!', 0)"
                )
        return
    if local_mode:
        existing = conn.execute("SELECT id FROM users WHERE id=1", ()).fetchone()
        if not existing:
            conn.execute(
                "INSERT INTO users (id, email, pw_hash, credits) VALUES (1, 'local@localhost', '!', 0)", ()
            )
            conn.commit()


def refill_free_credits(conn, user_id: int, amount: int):
    """Top up a free-tier user's credits once per calendar month.

    One UPDATE with the gate in its own WHERE clause - no read-then-write
    race to guard against, unlike the signup cap (which checks a count
    across other rows). Resets to `amount` rather than adding, matching a
    subscription-style monthly allowance.
    """
    if IS_PG:
        conn.execute(
            "UPDATE users SET credits=?, free_credits_renewed_at=CURRENT_DATE "
            "WHERE id=? AND tier='free' AND "
            "(free_credits_renewed_at IS NULL OR free_credits_renewed_at < date_trunc('month', CURRENT_DATE)::date)",
            (amount, user_id),
        )
    else:
        conn.execute(
            "UPDATE users SET credits=?, free_credits_renewed_at=date('now') "
            "WHERE id=? AND tier='free' AND "
            "(free_credits_renewed_at IS NULL OR free_credits_renewed_at < date('now','start of month'))",
            (amount, user_id),
        )
    conn.commit()


def apply_pro_renewal(conn, email: str, subscription_id: str, credits: int) -> int:
    """Reset a user to Pro with a fresh monthly credit allowance, gated to
    once per day (see billing.py / app.py webhook handler for why: two
    Dodo events can land for the same billing cycle). Returns rowcount -
    0 means it already ran today for this email, or the stored
    subscription id belongs to a different subscription than this event
    (never overwritten here - a stale/wrong id would silently break the
    cancel webhook's later lookup by subscription id). 1 means it applied.
    """
    if IS_PG:
        cur = conn.execute(
            "UPDATE users SET tier='pro', dodo_subscription_id=?, credits=?, pro_credits_renewed_at=CURRENT_DATE "
            "WHERE email=? AND (dodo_subscription_id IS NULL OR dodo_subscription_id=?) "
            "AND (pro_credits_renewed_at IS NULL OR pro_credits_renewed_at < CURRENT_DATE)",
            (subscription_id, credits, email, subscription_id),
        )
    else:
        cur = conn.execute(
            "UPDATE users SET tier='pro', dodo_subscription_id=?, credits=?, pro_credits_renewed_at=date('now') "
            "WHERE email=? AND (dodo_subscription_id IS NULL OR dodo_subscription_id=?) "
            "AND (pro_credits_renewed_at IS NULL OR pro_credits_renewed_at < date('now'))",
            (subscription_id, credits, email, subscription_id),
        )
    return cur.rowcount


def signups_today_for_ip(conn, ip: str) -> int:
    """Portable replacement for sqlite's date(created_at)=date('now').

    On Postgres, first take a per-IP advisory lock for this transaction:
    unlike sqlite's BEGIN IMMEDIATE (a whole-database write lock), a plain
    Postgres transaction at the default READ COMMITTED isolation would let
    two concurrent signups from the same IP both read "under the cap"
    before either commits (the row they'd otherwise lock doesn't exist
    yet). The advisory lock serializes signups sharing an IP, same effect.
    """
    if IS_PG:
        conn.execute("SELECT pg_advisory_xact_lock(hashtext(?))", (ip,))
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE signup_ip=? AND created_at::date = CURRENT_DATE", (ip,)
        ).fetchone()
    else:
        row = conn.execute(
            "SELECT COUNT(*) AS n FROM users WHERE signup_ip=? AND date(created_at)=date('now')", (ip,)
        ).fetchone()
    return row["n"]
