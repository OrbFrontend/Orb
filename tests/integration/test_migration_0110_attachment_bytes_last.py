"""Migration 0110 moves data_b64 to the end of both attachment tables.

A column stored after the bytes is reachable only by walking their overflow chain, so listing a chat's attachments read
every clip it never served.
"""

import importlib
import sqlite3
from contextlib import closing
from pathlib import Path

from backend.database import schema
from backend.database.migrations import run_pending

_migration = importlib.import_module("backend.database.migrations.0110_attachment_bytes_last")

_BASELINE = Path(__file__).parent.parent / "fixtures" / "schema_pre_group_chats.sql"
_TABLES = ("user_attachments", "workflow_attachments")


def _legacy_schema() -> str:
    """Today's schema with data_b64 back in its pre-0110 place, right after mime_type."""
    sql = schema.CREATE_TABLES_SQL
    for table in _TABLES:
        block = schema.table_create_sql(table)
        head, marker, _ = block.partition("    -- Last on purpose")
        assert marker, f"the {table}.data_b64 comment moved; update this fixture"
        legacy = head.rstrip().rstrip(",") + "\n)"
        legacy = legacy.replace("    mime_type TEXT NOT NULL,", "    mime_type TEXT NOT NULL,\n    data_b64 TEXT NOT NULL,", 1)
        sql = sql.replace(block, legacy, 1)
    return sql


def _columns(conn: sqlite3.Connection, table: str) -> list[str]:
    return [r[1] for r in conn.execute(f"PRAGMA table_info({table})")]


def _rows(conn: sqlite3.Connection, table: str) -> list[dict]:
    cols = _columns(conn, table)
    return [dict(zip(cols, row, strict=True)) for row in conn.execute(f"SELECT * FROM {table} ORDER BY id")]


def _legacy_db() -> sqlite3.Connection:
    conn = sqlite3.connect(":memory:")
    conn.executescript(_legacy_schema())
    conn.execute("PRAGMA foreign_keys=ON")
    conn.execute(
        "INSERT INTO conversations (id, title, created_at, updated_at) VALUES ('c1', 'Chat', '2026-01-01', '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO messages (id, conversation_id, role, content, turn_index, created_at) "
        "VALUES (1, 'c1', 'assistant', 'Hi', 0, '2026-01-01')"
    )
    conn.execute(
        "INSERT INTO user_attachments (message_id, mime_type, data_b64, filename, size, created_at) "
        "VALUES (1, 'image/png', 'QUJD', 'a.png', 3, '2026-01-01')"
    )
    insert_clip = (
        "INSERT INTO workflow_attachments (id, message_id, mime_type, data_b64, created_at, workflow_id, parent_attachment_id, "
        "active_sibling_id, generation_metadata) VALUES (?, 1, 'audio/wav', ?, '2026-01-01', 'tts', ?, ?, '{\"v\": 1}')"
    )
    conn.execute(insert_clip, (1, "UklGRg==", None, None))
    conn.execute(insert_clip, (2, "[evicted]", 1, None))
    conn.execute("UPDATE workflow_attachments SET active_sibling_id = 2 WHERE id = 1")
    conn.commit()
    return conn


def test_fresh_schema_stores_the_bytes_last():
    conn = sqlite3.connect(":memory:")
    conn.executescript(schema.CREATE_TABLES_SQL)
    for table in _TABLES:
        assert _columns(conn, table)[-1] == "data_b64"


def test_rebuild_moves_the_bytes_last_and_keeps_every_value_and_link():
    conn = _legacy_db()
    before = {table: _rows(conn, table) for table in _TABLES}

    _migration.migrate(conn)

    for table in _TABLES:
        assert _columns(conn, table)[-1] == "data_b64"
        assert _rows(conn, table) == before[table]
    # The rebuild restores its own indexes: a backup restore swaps the migrated file in without init_db's schema pass.
    indexes = {
        r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type = 'index' AND name LIKE 'idx_%attachments%'")
    }
    assert indexes == {
        "idx_user_attachments_message",
        "idx_workflow_attachments_message",
        "idx_workflow_attachments_parent",
        "idx_workflow_attachments_active_sibling",
    }
    # Dropping the table under enforcement would have cascaded through the clip's own parent link.
    assert conn.execute("PRAGMA foreign_keys").fetchone()[0] == 1
    assert conn.execute("PRAGMA foreign_key_check").fetchall() == []
    # The rebuilt table still cascades from its message and through its parent link.
    conn.execute("DELETE FROM messages WHERE id = 1")
    assert conn.execute("SELECT count(*) FROM workflow_attachments").fetchone()[0] == 0
    assert conn.execute("SELECT count(*) FROM user_attachments").fetchone()[0] == 0


def test_rerun_is_a_no_op():
    conn = _legacy_db()
    _migration.migrate(conn)
    ddl = conn.execute("SELECT name, sql FROM sqlite_master WHERE name IN (?, ?) ORDER BY name", _TABLES).fetchall()
    _migration.migrate(conn)
    assert conn.execute("SELECT name, sql FROM sqlite_master WHERE name IN (?, ?) ORDER BY name", _TABLES).fetchall() == ddl


def test_the_upgrade_chain_ends_with_the_bytes_last(tmp_path: Path):
    db = tmp_path / "upgraded.db"
    conn = sqlite3.connect(db)
    conn.executescript(_BASELINE.read_text())
    conn.close()
    run_pending(db)
    with closing(sqlite3.connect(db)) as conn:
        for table in _TABLES:
            assert _columns(conn, table)[-1] == "data_b64"
