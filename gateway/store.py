"""SQLite storage: the apps allowed to call the gateway, and one row per request and attempt.

Prompts and answers are never stored, only sizes, costs, timings and outcomes.
"""
import hashlib
import secrets
import sqlite3
from contextlib import closing
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

SCHEMA = """
CREATE TABLE IF NOT EXISTS apps (
    name TEXT PRIMARY KEY,
    key_hash TEXT NOT NULL UNIQUE,
    requests_per_minute INTEGER NOT NULL,
    daily_budget_usd REAL NOT NULL,
    created_at TEXT NOT NULL
);
CREATE TABLE IF NOT EXISTS requests (
    request_id TEXT PRIMARY KEY,
    created_at TEXT NOT NULL,
    app TEXT NOT NULL,
    route TEXT NOT NULL,
    status INTEGER NOT NULL,         -- HTTP status the app received
    served_by TEXT,                  -- target name, NULL if nothing answered
    used_fallback INTEGER NOT NULL,
    input_tokens INTEGER NOT NULL,
    output_tokens INTEGER NOT NULL,
    cost_usd REAL NOT NULL,
    latency_ms INTEGER NOT NULL
);
CREATE TABLE IF NOT EXISTS attempts (
    request_id TEXT NOT NULL REFERENCES requests(request_id),
    position INTEGER NOT NULL,
    target TEXT NOT NULL,
    outcome TEXT NOT NULL,
    latency_ms INTEGER NOT NULL,
    PRIMARY KEY (request_id, position)
);
CREATE INDEX IF NOT EXISTS requests_by_time ON requests(created_at);
"""


@dataclass(frozen=True)
class App:
    name: str
    requests_per_minute: int
    daily_budget_usd: float


def hash_key(key: str) -> str:
    # Plain SHA-256 is enough because keys are long and random. Passwords would need a slow hash.
    return hashlib.sha256(key.encode()).hexdigest()


def utc_now() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="milliseconds")


class Store:
    def __init__(self, path: str):
        self.path = path
        Path(path).parent.mkdir(parents=True, exist_ok=True)
        with closing(self._connect()) as db:
            db.execute("PRAGMA journal_mode=WAL")  # lets reports read while requests are written
            db.executescript(SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        db = sqlite3.connect(self.path, timeout=5)
        db.row_factory = sqlite3.Row
        db.execute("PRAGMA synchronous=NORMAL")
        return db

    def create_app(self, name: str, requests_per_minute: int, daily_budget_usd: float) -> str:
        """Returns the new key. Only its hash is saved, so it can't be shown again."""
        key = "gw_" + secrets.token_urlsafe(32)
        with closing(self._connect()) as db, db:
            db.execute("INSERT INTO apps VALUES (?, ?, ?, ?, ?)",
                       (name, hash_key(key), requests_per_minute, daily_budget_usd, utc_now()))
        return key

    def delete_app(self, name: str) -> bool:
        with closing(self._connect()) as db, db:
            return db.execute("DELETE FROM apps WHERE name = ?", (name,)).rowcount > 0

    def list_apps(self) -> list[App]:
        with closing(self._connect()) as db:
            rows = db.execute("SELECT name, requests_per_minute, daily_budget_usd FROM apps ORDER BY name")
            return [App(**row) for row in rows]

    def find_app(self, key: str) -> App | None:
        with closing(self._connect()) as db:
            row = db.execute("SELECT name, requests_per_minute, daily_budget_usd FROM apps "
                             "WHERE key_hash = ?", (hash_key(key),)).fetchone()
        return App(**row) if row else None

    def log_request(self, row: dict, attempts: list):
        with closing(self._connect()) as db, db:
            db.execute(
                "INSERT INTO requests VALUES (:request_id, :created_at, :app, :route, :status, :served_by,"
                " :used_fallback, :input_tokens, :output_tokens, :cost_usd, :latency_ms)", row)
            db.executemany("INSERT INTO attempts VALUES (?, ?, ?, ?, ?)",
                           [(row["request_id"], i, a.target, str(a.outcome), a.latency_ms)
                            for i, a in enumerate(attempts)])

    def query(self, sql: str, params=()) -> list[dict]:
        with closing(self._connect()) as db:
            return [dict(r) for r in db.execute(sql, params)]
