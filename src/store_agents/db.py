"""Database access. SQLite for local runs and tests, Postgres (Cloud SQL) in the
cloud; both through SQLAlchemy Core with plain SQL, so the queries stay
readable. Times are stored as ISO 8601 UTC strings."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, text
from sqlalchemy.engine import Engine

SCHEMA = [
    """CREATE TABLE IF NOT EXISTS proposals (
        id TEXT PRIMARY KEY,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        agent TEXT NOT NULL,
        action TEXT NOT NULL,
        subject TEXT NOT NULL,
        order_id TEXT NOT NULL,
        params TEXT NOT NULL,
        amount REAL,
        currency TEXT,
        summary TEXT NOT NULL,
        rationale TEXT NOT NULL,
        evidence TEXT NOT NULL,
        status TEXT NOT NULL,
        decided_by TEXT,
        decided_at TEXT,
        decision_note TEXT,
        result TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS proposals_status ON proposals (status)",
    "CREATE INDEX IF NOT EXISTS proposals_subject ON proposals (subject)",
    """CREATE TABLE IF NOT EXISTS approval_links (
        token_hash TEXT PRIMARY KEY,
        proposal_id TEXT NOT NULL,
        approver_email TEXT NOT NULL,
        created_at TEXT NOT NULL,
        expires_at TEXT NOT NULL,
        used_at TEXT
    )""",
    "CREATE INDEX IF NOT EXISTS approval_links_proposal ON approval_links (proposal_id)",
    """CREATE TABLE IF NOT EXISTS audit_events (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        source TEXT NOT NULL,
        event TEXT NOT NULL
    )""",
    """CREATE TABLE IF NOT EXISTS reports (
        id INTEGER PRIMARY KEY,
        at TEXT NOT NULL,
        agent TEXT NOT NULL,
        ok INTEGER NOT NULL,
        cost_usd REAL,
        body TEXT NOT NULL
    )""",
]

_engines: dict[str, Engine] = {}


def now() -> datetime:
    return datetime.now(timezone.utc)


def engine(url: str) -> Engine:
    if url not in _engines:
        if url.startswith("sqlite:///"):
            Path(url.removeprefix("sqlite:///")).parent.mkdir(parents=True, exist_ok=True)
        eng = create_engine(url, pool_pre_ping=True)
        with eng.begin() as conn:
            schema = SCHEMA
            if eng.dialect.name == "postgresql":  # auto-increment ids
                schema = [s.replace("id INTEGER PRIMARY KEY", "id BIGSERIAL PRIMARY KEY") for s in SCHEMA]
            for stmt in schema:
                conn.execute(text(stmt))
        _engines[url] = eng
    return _engines[url]


def rows(eng: Engine, sql: str, **params: Any) -> list[dict]:
    with eng.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(text(sql), params)]


def one(eng: Engine, sql: str, **params: Any) -> dict | None:
    found = rows(eng, sql, **params)
    return found[0] if found else None


def execute(eng: Engine, sql: str, **params: Any) -> int:
    """Run a write; returns the number of rows affected."""
    with eng.begin() as conn:
        return conn.execute(text(sql), params).rowcount


def audit(eng: Engine, source: str, event: dict) -> None:
    execute(eng, "INSERT INTO audit_events (at, source, event) VALUES (:at, :source, :event)",
            at=now().isoformat(), source=source, event=json.dumps(event, default=str))
    # Also to stdout as one JSON line, so Cloud Logging has it.
    print(json.dumps({"audit": source, **event}, default=str), flush=True)
