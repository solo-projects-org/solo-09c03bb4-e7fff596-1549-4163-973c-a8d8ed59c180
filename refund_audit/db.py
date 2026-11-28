"""SQLite connection and schema management.

The ledger is append-only: a posted batch stores only the per-store deltas it
introduced.  No table stores a per-batch copy of the whole ledger.  Cumulative
balances are derived with SQL/Python whenever they are needed.
"""

from __future__ import annotations

import sqlite3
from pathlib import Path

from flask import current_app, g

SCHEMA = """
CREATE TABLE IF NOT EXISTS batches (
    id           INTEGER PRIMARY KEY AUTOINCREMENT,
    seq          INTEGER UNIQUE,           -- NULL while 补账中/失败, assigned at commit
    status       TEXT NOT NULL CHECK (status IN ('in_progress', 'posted', 'failed')),
    -- 'supplementary' = ordinary 补账 (the source of transferable movements)
    -- 'migration'     = 迁账 batch created by a confirmed transfer preview
    kind         TEXT NOT NULL DEFAULT 'supplementary'
                 CHECK (kind IN ('supplementary', 'migration')),
    biz_date     TEXT,                     -- the day whose deltas this batch carries
    note         TEXT NOT NULL DEFAULT '',
    created_at   TEXT NOT NULL,
    committed_at TEXT,
    failed_at    TEXT
);

-- At most one supplementary batch may be open at a time.  This keeps the
-- "post the next consecutive batch" workflow unambiguous.
CREATE UNIQUE INDEX IF NOT EXISTS ux_batches_one_active
    ON batches(status) WHERE status = 'in_progress';

CREATE TABLE IF NOT EXISTS batch_deltas (
    batch_id    INTEGER NOT NULL REFERENCES batches(id) ON DELETE CASCADE,
    store_code  TEXT NOT NULL,
    delta_cents INTEGER NOT NULL,
    PRIMARY KEY (batch_id, store_code)
);

CREATE INDEX IF NOT EXISTS ix_batch_deltas_store
    ON batch_deltas(store_code);

CREATE TABLE IF NOT EXISTS audit_runs (
    id                   INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at           TEXT NOT NULL,
    watermark            INTEGER NOT NULL,
    source_filename      TEXT NOT NULL,
    page_count           INTEGER NOT NULL,
    row_count            INTEGER NOT NULL,
    full_export          INTEGER NOT NULL,
    earliest_break_page  INTEGER,
    earliest_break_reason TEXT,
    same_batch_possible  INTEGER NOT NULL,
    same_batch_intervals TEXT NOT NULL,
    pages_json           TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_observations (
    run_id       INTEGER NOT NULL REFERENCES audit_runs(id) ON DELETE CASCADE,
    page_no      INTEGER NOT NULL,
    store_code   TEXT NOT NULL,
    amount_cents INTEGER NOT NULL,
    PRIMARY KEY (run_id, page_no, store_code)
);

CREATE INDEX IF NOT EXISTS ix_audit_observations_run
    ON audit_observations(run_id, page_no);

-- ---------------------------------------------------------------- transfers
-- A transfer preview (迁账预览) is a read-only snapshot: it records the
-- wrong-store movements found in one posted batch range and their total.
-- It does not touch the ledger and never occupies a batch number.
CREATE TABLE IF NOT EXISTS transfer_runs (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    created_at    TEXT NOT NULL,
    from_store    TEXT NOT NULL,          -- 错记门店
    to_store      TEXT NOT NULL,          -- 正确门店
    start_seq     INTEGER NOT NULL,       -- 起批号（含）
    end_seq       INTEGER NOT NULL,       -- 止批号（含）
    total_cents   INTEGER NOT NULL,
    status        TEXT NOT NULL CHECK (status IN ('preview', 'committed')),
    batch_id      INTEGER REFERENCES batches(id),
    committed_at  TEXT
);

CREATE TABLE IF NOT EXISTS transfer_items (
    run_id      INTEGER NOT NULL REFERENCES transfer_runs(id) ON DELETE CASCADE,
    batch_id    INTEGER NOT NULL REFERENCES batches(id),
    batch_seq   INTEGER NOT NULL,
    delta_cents INTEGER NOT NULL,
    PRIMARY KEY (run_id, batch_id)
);

-- One original movement = one (source batch, store) delta.  A row here is
-- written only when a transfer actually posts, inside the same transaction
-- that allocates the migration batch number.
CREATE TABLE IF NOT EXISTS transfer_claims (
    batch_id   INTEGER NOT NULL REFERENCES batches(id),
    store_code TEXT NOT NULL,
    run_id     INTEGER NOT NULL REFERENCES transfer_runs(id) ON DELETE CASCADE,
    PRIMARY KEY (batch_id, store_code)
);
"""


def connect(path: str) -> sqlite3.Connection:
    """Open one SQLite connection with the settings this app relies on."""
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(path, timeout=15, isolation_level=None)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA busy_timeout = 15000")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def get_db() -> sqlite3.Connection:
    if "db" not in g:
        g.db = connect(current_app.config["DATABASE_PATH"])
    return g.db


def close_db(_exc: BaseException | None = None) -> None:
    conn = g.pop("db", None)
    if conn is not None:
        conn.close()


def init_db() -> None:
    conn = get_db()
    conn.executescript(SCHEMA)
    _migrate(conn)


def _migrate(conn: sqlite3.Connection) -> None:
    """Add columns introduced after the first release of the schema.

    Gunicorn workers each call ``init_db`` on boot, so another worker may win
    the ALTER race; a duplicate-column error is harmless in that case.
    """
    columns = {row["name"] for row in conn.execute("PRAGMA table_info(batches)")}
    if "biz_date" not in columns:  # pragma: no cover - only for old databases
        try:
            conn.execute("ALTER TABLE batches ADD COLUMN biz_date TEXT")
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
    if "kind" not in columns:  # pragma: no cover - only for old databases
        try:
            conn.execute(
                "ALTER TABLE batches ADD COLUMN kind TEXT NOT NULL DEFAULT 'supplementary'"
            )
        except sqlite3.OperationalError as exc:
            if "duplicate column" not in str(exc).lower():
                raise
