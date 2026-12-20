"""SQLite storage. One connection guarded by a lock: simple, durable (WAL) and plenty for one city node.

The schema mirrors what an ICCC needs to keep: the device registry, a short telemetry window for charts
and analytics, incidents with SLA timestamps, and an append-only audit trail of who did what.
"""

from __future__ import annotations

import json
import sqlite3
import threading
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS devices (
    id TEXT PRIMARY KEY,
    type TEXT NOT NULL,
    name TEXT NOT NULL,
    zone TEXT NOT NULL,
    lat REAL NOT NULL,
    lon REAL NOT NULL,
    meta TEXT NOT NULL DEFAULT '{}',
    health TEXT NOT NULL DEFAULT 'ok',          -- ok | warning | fault | offline
    last_seen REAL,
    last_values TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_devices_type ON devices(type);

CREATE TABLE IF NOT EXISTS telemetry (
    device_id TEXT NOT NULL,
    ts REAL NOT NULL,
    metric TEXT NOT NULL,
    value REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS ix_telemetry ON telemetry(device_id, metric, ts);
CREATE INDEX IF NOT EXISTS ix_telemetry_ts ON telemetry(ts);

CREATE TABLE IF NOT EXISTS incidents (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    ref TEXT UNIQUE,
    type TEXT NOT NULL,
    category TEXT NOT NULL,
    severity TEXT NOT NULL,                     -- low | medium | high | critical
    status TEXT NOT NULL,                       -- open | acknowledged | dispatched | resolved
    source TEXT NOT NULL,                       -- rule | ai | citizen | video | system
    title TEXT NOT NULL,
    description TEXT NOT NULL DEFAULT '',
    device_id TEXT,
    zone TEXT,
    lat REAL,
    lon REAL,
    team TEXT NOT NULL,
    dedup_key TEXT,
    occurrences INTEGER NOT NULL DEFAULT 1,
    opened_at REAL NOT NULL,
    due_at REAL NOT NULL,
    acknowledged_at REAL,
    dispatched_at REAL,
    resolved_at REAL,
    last_seen_at REAL NOT NULL,
    details TEXT NOT NULL DEFAULT '{}'
);
CREATE INDEX IF NOT EXISTS ix_incidents_status ON incidents(status, severity);
CREATE INDEX IF NOT EXISTS ix_incidents_dedup ON incidents(dedup_key, status);

CREATE TABLE IF NOT EXISTS incident_log (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    incident_id INTEGER NOT NULL REFERENCES incidents(id),
    ts REAL NOT NULL,
    actor TEXT NOT NULL,
    action TEXT NOT NULL,
    note TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS ix_log_incident ON incident_log(incident_id);

CREATE TABLE IF NOT EXISTS work_orders (
    id INTEGER PRIMARY KEY AUTOINCREMENT,
    kind TEXT NOT NULL,
    created_at REAL NOT NULL,
    payload TEXT NOT NULL
);

-- audit rows can be added, never changed: an ICCC record must hold up later
CREATE TRIGGER IF NOT EXISTS incident_log_no_update BEFORE UPDATE ON incident_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
CREATE TRIGGER IF NOT EXISTS incident_log_no_delete BEFORE DELETE ON incident_log
BEGIN SELECT RAISE(ABORT, 'audit log is append-only'); END;
"""


class Database:
    def __init__(self, path: str | Path = ":memory:"):
        if str(path) != ":memory:":
            Path(path).parent.mkdir(parents=True, exist_ok=True)
        self.conn = sqlite3.connect(str(path), check_same_thread=False, isolation_level=None)
        self.conn.row_factory = sqlite3.Row
        self.lock = threading.RLock()
        with self.lock:
            self.conn.execute("PRAGMA journal_mode=WAL")
            self.conn.execute("PRAGMA synchronous=NORMAL")
            self.conn.execute("PRAGMA foreign_keys=ON")
            self.conn.executescript(SCHEMA)

    def execute(self, sql: str, params: tuple | dict = ()) -> sqlite3.Cursor:
        with self.lock:
            return self.conn.execute(sql, params)

    def executemany(self, sql: str, rows) -> None:
        with self.lock:
            self.conn.execute("BEGIN")
            try:
                self.conn.executemany(sql, rows)
                self.conn.execute("COMMIT")
            except Exception:
                self.conn.execute("ROLLBACK")
                raise

    def all(self, sql: str, params: tuple | dict = ()) -> list[dict[str, Any]]:
        with self.lock:
            return [dict(r) for r in self.conn.execute(sql, params).fetchall()]

    def one(self, sql: str, params: tuple | dict = ()) -> dict[str, Any] | None:
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
            return dict(row) if row else None

    def scalar(self, sql: str, params: tuple | dict = ()):
        with self.lock:
            row = self.conn.execute(sql, params).fetchone()
            return row[0] if row else None

    def transaction(self):
        db = self

        class _Tx:
            def __enter__(self):
                db.lock.acquire()
                db.conn.execute("BEGIN IMMEDIATE")
                return db

            def __exit__(self, exc_type, *exc):
                try:
                    db.conn.execute("ROLLBACK" if exc_type else "COMMIT")
                finally:
                    db.lock.release()

        return _Tx()


def dumps(obj) -> str:
    return json.dumps(obj, separators=(",", ":"), default=str)


def loads(text: str | None):
    return json.loads(text) if text else {}
