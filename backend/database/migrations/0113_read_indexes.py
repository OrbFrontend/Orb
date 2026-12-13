"""Index chat statistics and decoded artifact sizes. Keep playback updates off the media rows."""

from __future__ import annotations

import sqlite3


def migrate(conn: sqlite3.Connection) -> None:
    # Some older installs lack entire tables. Bootstrap creates those with
    # their indexes after migrations, while a restored snapshot runs only migrations.
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "messages" in tables:
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_messages_lineage ON messages(
                id, parent_id, role, created_at, speaker_member_id, CASE WHEN role = 'user' THEN length(content) ELSE 0 END
            )"""
        )
    if "conversation_logs" in tables:
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_logs_turn ON conversation_logs(conversation_id, turn_index, agent_latency_ms)"
        )
    if "workflow_attachments" in tables:
        conn.execute(
            """CREATE INDEX IF NOT EXISTS idx_artifact_size ON workflow_attachments(
                CASE WHEN data_b64 = '[evicted]' THEN NULL
                     ELSE (length(data_b64) / 4) * 3 - (length(data_b64) - length(rtrim(data_b64, '='))) END
            )"""
        )
    conn.execute(
        """CREATE TABLE IF NOT EXISTS workflow_attachment_access (
            id INTEGER PRIMARY KEY,
            attachment_id INTEGER NOT NULL UNIQUE REFERENCES workflow_attachments(id) ON DELETE CASCADE,
            recent_accesses TEXT NOT NULL
        )"""
    )
