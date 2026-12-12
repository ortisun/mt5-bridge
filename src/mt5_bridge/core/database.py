"""VM-local SQLite (WAL) storage shared by ``OrderJournal`` and ``SequenceLog``.

A single connection, guarded by a lock, so the worker thread and the async
API layer can both use it safely. ``transaction()`` is how a caller composes
an atomic multi-table write (e.g. updating the journal and appending a
sequence-log row together) — the "share a local transaction" requirement in
plan §114.
"""

import os
import sqlite3
import stat
import threading
from collections.abc import Generator
from contextlib import contextmanager

_OWNER_READ_WRITE = stat.S_IRUSR | stat.S_IWUSR

_SCHEMA = """
CREATE TABLE IF NOT EXISTS order_journal (
    client_order_id TEXT PRIMARY KEY,
    payload_hash TEXT NOT NULL,
    symbol TEXT NOT NULL,
    side TEXT NOT NULL,
    order_type TEXT NOT NULL,
    volume TEXT NOT NULL,
    price TEXT,
    notional_price TEXT,
    time_in_force TEXT NOT NULL,
    magic INTEGER NOT NULL,
    state TEXT NOT NULL,
    ticket INTEGER,
    mt5_retcode INTEGER,
    mt5_last_error TEXT,
    reason TEXT,
    operation_id TEXT,
    replaces_client_order_id TEXT,
    replaced_by_client_order_id TEXT,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS replace_operations (
    operation_id TEXT PRIMARY KEY,
    original_client_order_id TEXT NOT NULL,
    new_client_order_id TEXT NOT NULL,
    payload_hash TEXT NOT NULL,
    outcome TEXT NOT NULL,
    created_at TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sequence_log (
    stream TEXT NOT NULL,
    seq INTEGER NOT NULL,
    payload_json TEXT NOT NULL,
    ts_utc TEXT NOT NULL,
    PRIMARY KEY (stream, seq)
);

CREATE TABLE IF NOT EXISTS dead_man_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    expires_at_ms INTEGER,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS sequence_log_floor (
    stream TEXT PRIMARY KEY,
    floor_seq INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS audit_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ts_utc TEXT NOT NULL,
    account_id TEXT,
    method TEXT NOT NULL,
    path TEXT NOT NULL,
    payload_hash TEXT,
    outcome TEXT NOT NULL,
    detail TEXT,
    src_host TEXT,
    src_port INTEGER
);

CREATE TABLE IF NOT EXISTS kill_switch_state (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    state TEXT NOT NULL,
    reason TEXT,
    updated_at TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS dead_man_lease (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    expires_at_ms INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS poller_cursors (
    name TEXT PRIMARY KEY,
    cursor_epoch INTEGER NOT NULL
);

CREATE TABLE IF NOT EXISTS daily_loss_baseline (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    account_id TEXT NOT NULL,
    trading_day TEXT NOT NULL,
    baseline_equity TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
-- One trading-day baseline per account (audit F1), since the terminal can be
-- switched between accounts (core.account_switch). Replaces the single row
-- of daily_loss_baseline, whose row is copied here once (_migrate).
CREATE TABLE IF NOT EXISTS daily_loss_baselines (
    account_id TEXT PRIMARY KEY,
    trading_day TEXT NOT NULL,
    baseline_equity TEXT NOT NULL,
    updated_at TEXT NOT NULL
);

-- The catalogue account the process was last bound to (core.account_switch):
-- what boot logs the terminal in to, so a restart stays on the account the
-- journal belongs to.
CREATE TABLE IF NOT EXISTS active_account (
    id INTEGER PRIMARY KEY CHECK (id = 1),
    alias TEXT NOT NULL,
    login INTEGER NOT NULL,
    server TEXT NOT NULL,
    updated_at TEXT NOT NULL
);
"""

# Columns added after a table first shipped: (table, column, declaration).
# The audit trail gained the request's peer address with the OCSF mapping
# (docs/ocsf.md): API Activity requires a source endpoint.
# ``_SCHEMA`` keeps each table as it first shipped; a new column is declared
# only here, so a fresh file and an upgraded one end with the same columns.
_ADDED_COLUMNS = (
    ("audit_log", "src_host", "TEXT"),
    ("audit_log", "src_port", "INTEGER"),
    # The limit price of a STOP_LIMIT order, which also bounds its exposure.
    ("order_journal", "stop_limit_price", "TEXT"),
    # The position an order closes or reduces, and the opposite position of
    # a close-by (hedging accounts).
    ("order_journal", "position_ticket", "INTEGER"),
    ("order_journal", "position_by_ticket", "INTEGER"),
    # What one unit of price is worth for one unit of volume, recorded at
    # submit so the open notional of a future counts in money after a restart.
    ("order_journal", "point_value", "TEXT"),
    # Whether the bridge called order_send for the order: a row the bridge
    # refused before sending stays 0 and leaves the order rate. A row from
    # before this column counts as sent.
    ("order_journal", "sent_to_terminal", "INTEGER NOT NULL DEFAULT 1"),
    # The login the order was sent from, so the order rate restarts with an
    # account switch. A row from before this column has none and counts for
    # every account.
    ("order_journal", "account", "TEXT"),
)


class BridgeDatabase:
    """Owns the one SQLite connection the bridge process keeps open."""

    def __init__(self, path: str) -> None:
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        with self._lock, self._conn:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.executescript(_SCHEMA)
            self._add_missing_columns()
            self._migrate()
        self._restrict_file_permissions(path)

    def _add_missing_columns(self) -> None:
        """``CREATE TABLE IF NOT EXISTS`` leaves a table from an earlier
        version as it was; add the columns that version did not have."""
        for table, column, declaration in _ADDED_COLUMNS:
            present = {row["name"] for row in self._conn.execute(f"PRAGMA table_info({table})")}
            if column not in present:
                self._conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")

    def _migrate(self) -> None:
        """Copy the single daily-loss row of an earlier version into the
        per-account table, once; the old table is left as it was."""
        self._conn.execute(
            "INSERT OR IGNORE INTO daily_loss_baselines "
            "(account_id, trading_day, baseline_equity, updated_at) "
            "SELECT account_id, trading_day, baseline_equity, updated_at "
            "FROM daily_loss_baseline WHERE id = 1 "
            "AND NOT EXISTS (SELECT 1 FROM daily_loss_baselines)"
        )

    @staticmethod
    def _restrict_file_permissions(path: str) -> None:
        """Plan §112: the journal/audit trail holds order and account detail,
        so its file (and WAL-mode's ``-wal``/``-shm`` sidecars) must not be
        group- or world-readable — 0600, owner-only, set right after the
        schema is created. Skipped for ``:memory:`` and other non-file
        SQLite URIs, which have no filesystem path to restrict."""
        if path in (":memory:", ""):
            return
        for candidate in (path, f"{path}-wal", f"{path}-shm"):
            if os.path.exists(candidate):
                os.chmod(candidate, _OWNER_READ_WRITE)

    @contextmanager
    def transaction(self) -> Generator[sqlite3.Connection]:
        """Run a block atomically: commits on success, rolls back on error."""
        with self._lock, self._conn:
            yield self._conn

    def fetchall(self, sql: str, params: tuple[object, ...] = ()) -> list[sqlite3.Row]:
        with self._lock:
            return list(self._conn.execute(sql, params))

    def fetchone(self, sql: str, params: tuple[object, ...] = ()) -> sqlite3.Row | None:
        with self._lock:
            return self._conn.execute(sql, params).fetchone()

    def close(self) -> None:
        with self._lock:
            self._conn.close()
