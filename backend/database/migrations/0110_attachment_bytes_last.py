"""Move data_b64 to the last column of user_attachments and workflow_attachments.

The chat's message listing reads every attachment column except the bytes. With data_b64 mid-row, each of those columns sat
behind the bytes' overflow chain, so opening a chat with spoken replies walked every clip: one 300-message chat read ~53 MB
to list 160 attachments (89 ms cold, 10 ms warm, against ~1 ms with the bytes last). Same rebuild as 0073; queries name their
columns, startup VACUUM reclaims the old pages, and a rerun is a no-op.
"""

from __future__ import annotations

import re
import sqlite3

from backend.database import schema

_TABLES = ("user_attachments", "workflow_attachments")
_BYTES = "data_b64"


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})").fetchall()]


def _index_sql(table: str) -> list[str]:
    """The table's CREATE INDEX statements from the canonical schema."""
    return re.findall(rf"^CREATE (?:UNIQUE )?INDEX IF NOT EXISTS \w+ ON {table}\(.*?\);$", schema.CREATE_TABLES_SQL, re.M)


def migrate(conn: sqlite3.Connection) -> None:
    pending = [t for t in _TABLES if (cols := _columns(conn, t)) and cols[-1] != _BYTES]
    if not pending:
        return
    # As in 0073: PRAGMA foreign_keys is a no-op inside a transaction, and dropping workflow_attachments under enforcement
    # would cascade through its own parent/sibling references.
    conn.commit()
    had_fk = conn.execute("PRAGMA foreign_keys").fetchone()[0]
    conn.execute("PRAGMA foreign_keys=OFF")
    try:
        # One transaction for both tables, so a failure leaves no *_new table behind to block the retry.
        conn.execute("BEGIN")
        try:
            for table in pending:
                old_cols = set(_columns(conn, table))
                block = schema.table_create_sql(table)
                conn.execute(block.replace(f"CREATE TABLE IF NOT EXISTS {table}", f"CREATE TABLE {table}_new", 1))
                cols = ", ".join(c for c in _columns(conn, f"{table}_new") if c in old_cols)
                conn.execute(f"INSERT INTO {table}_new ({cols}) SELECT {cols} FROM {table}")  # nosec B608 -- schema-derived identifiers
                conn.execute(f"DROP TABLE {table}")
                conn.execute(f"ALTER TABLE {table}_new RENAME TO {table}")
                # The DROP took the indexes with it. init_db's schema pass would recreate them at startup, but a backup restore
                # migrates a private copy and swaps it in without that pass, and the listing scans every clip without them.
                for statement in _index_sql(table):
                    conn.execute(statement)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
    finally:
        if had_fk:
            conn.execute("PRAGMA foreign_keys=ON")
    print(f"[migrations] 0110: rebuilt {', '.join(pending)} with {_BYTES} last")
