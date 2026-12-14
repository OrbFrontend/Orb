"""Store the models each turn ran on, for the reply's info popover."""

import sqlite3

from .helpers import add_columns


def migrate(conn: sqlite3.Connection) -> None:
    if conn.execute("PRAGMA table_info(conversation_logs)").fetchall():
        add_columns(conn, "conversation_logs", "models TEXT", migration="0114")
