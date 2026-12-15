"""Run numbered migrations once, recording them in schema_migrations.

Add migrations as NNNN_description.py with a migrate(conn) function.
"""

from __future__ import annotations

import importlib
import re
import sqlite3
from pathlib import Path

import aiosqlite

_MIGRATION_RE = re.compile(r"^\d{4}_")

MIGRATIONS: list[str] = sorted(p.stem for p in Path(__file__).parent.glob("*.py") if _MIGRATION_RE.match(p.name))

_CREATE_TABLE_SQL = """
    CREATE TABLE IF NOT EXISTS schema_migrations (
        id       TEXT PRIMARY KEY,
        applied_at TEXT NOT NULL DEFAULT (datetime('now'))
    )
"""


async def stamp_all(conn: aiosqlite.Connection) -> None:
    """Record the fresh-install baseline without importing or running migrations.

    The caller owns the transaction: schema, seeds and this ledger must commit together so a failed first start can retry
    without entering the upgrade path. Never stamp an existing database; it may still need schema or data upgrades.
    """
    await conn.execute(_CREATE_TABLE_SQL)
    await conn.executemany("INSERT INTO schema_migrations (id) VALUES (?)", [(n,) for n in MIGRATIONS])


def _ensure_table(conn: sqlite3.Connection) -> None:
    conn.execute(_CREATE_TABLE_SQL)
    conn.commit()


def run_pending(db_path: str | Path) -> int:
    """Apply all unapplied migrations against db_path.

    Returns the number of migrations applied (0 when already current), so a caller holding a private copy (restore_full) can
    skip its post-migration VACUUM when nothing changed.
    """
    conn = sqlite3.connect(db_path)
    try:
        # Rebuild migrations drop whole tables. Where the build defaults secure_delete to ON, every freed page of those tables
        # would be zero-filled: hundreds of MB of extra writes. Synchronous stays at its default, so migrations keep durability.
        conn.execute("PRAGMA secure_delete=FAST")
        _ensure_table(conn)

        applied = {row[0] for row in conn.execute("SELECT id FROM schema_migrations")}

        count = 0
        for name in MIGRATIONS:
            if name in applied:
                continue
            mod = importlib.import_module(f"backend.database.migrations.{name}")
            mod.migrate(conn)
            conn.execute("INSERT INTO schema_migrations (id) VALUES (?)", (name,))
            conn.commit()
            print(f"[migrations] Applied: {name}")
            count += 1
        return count

    finally:
        conn.close()
