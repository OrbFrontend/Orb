"""Keep rolling summaries separate from the message tree."""

from __future__ import annotations

import sqlite3

from ..schema import table_create_sql
from .helpers import add_columns


def migrate(conn: sqlite3.Connection) -> None:
    add_columns(conn, "conversations", "summary_threshold INTEGER DEFAULT NULL")
    conn.execute(table_create_sql("rolling_summaries"))
    conn.execute("CREATE INDEX IF NOT EXISTS idx_rolling_summaries_message ON rolling_summaries(message_id)")
