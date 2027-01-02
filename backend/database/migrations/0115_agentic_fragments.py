"""Agentic fragments: their settings, the grants the user gives them on this machine, and a record of their runs."""

from __future__ import annotations

import sqlite3

from .helpers import add_columns

_TABLES = """
CREATE TABLE IF NOT EXISTS agentic_grants (
    owner_kind TEXT NOT NULL CHECK (owner_kind IN ('profile', 'card')),
    owner_id TEXT NOT NULL,
    fragment_id TEXT NOT NULL,
    definition_digest TEXT NOT NULL,
    granted_at TEXT NOT NULL,
    PRIMARY KEY (owner_kind, owner_id, fragment_id)
);
CREATE TABLE IF NOT EXISTS agentic_runs (
    id TEXT NOT NULL,
    conversation_id TEXT NOT NULL REFERENCES conversations(id) ON DELETE CASCADE,
    fragment_key TEXT NOT NULL,
    anchor_message_id INTEGER NOT NULL REFERENCES messages(id) ON DELETE CASCADE,
    input_digest TEXT NOT NULL,
    status TEXT NOT NULL,
    answer TEXT DEFAULT NULL,
    sources TEXT NOT NULL DEFAULT '[]',
    trace TEXT NOT NULL DEFAULT '{}',
    created_at TEXT NOT NULL,
    finished_at TEXT DEFAULT NULL,
    PRIMARY KEY (conversation_id, id)
);
CREATE INDEX IF NOT EXISTS idx_agentic_runs_anchor ON agentic_runs(anchor_message_id, fragment_key);
"""


def migrate(conn: sqlite3.Connection) -> None:
    for table, declaration in (
        ("interactive_fragments", "agentic TEXT DEFAULT NULL"),
        ("conversation_logs", "agentic_report TEXT NOT NULL DEFAULT '{}'"),
    ):
        if conn.execute(f"PRAGMA table_info({table})").fetchall():  # nosec B608 -- names from this module
            add_columns(conn, table, declaration, migration="0115")
    for statement in _TABLES.split(";"):
        if statement.strip():
            conn.execute(statement)
