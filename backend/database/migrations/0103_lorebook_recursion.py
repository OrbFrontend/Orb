"""0103_lorebook_recursion -- recursive keyword scan: a settings switch, on by default, and three per-entry recursion flags."""

from __future__ import annotations

import sqlite3

from .helpers import add_columns


def migrate(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "settings" in tables:
        add_columns(conn, "settings", "lorebook_recursive_scan INTEGER NOT NULL DEFAULT 1", migration="0103")
    if "lorebook_entries" in tables:
        add_columns(
            conn,
            "lorebook_entries",
            "exclude_recursion INTEGER NOT NULL DEFAULT 0",
            "prevent_recursion INTEGER NOT NULL DEFAULT 0",
            "delay_until_recursion INTEGER NOT NULL DEFAULT 0",
            migration="0103",
        )
