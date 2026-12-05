"""0104_lorebook_probability -- per-entry Trigger %: the chance an activated lorebook entry is inserted."""

from __future__ import annotations

import sqlite3

from .helpers import add_columns


def migrate(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "lorebook_entries" in tables:
        add_columns(conn, "lorebook_entries", "probability INTEGER NOT NULL DEFAULT 100", migration="0104")
