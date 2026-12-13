"""Read and write workflow attachment rows."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
import sqlite3
import tempfile
from collections.abc import Iterable, Sequence
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, cast

import aiosqlite

from ...core import scrub_log
from ..connection import get_db, select_rows
from ..models import WorkflowAttachmentMeta, WorkflowAttachmentRow

logger = logging.getLogger(__name__)

# Sentinel string written into ``data_b64`` when an artifact's bytes are evicted (the other columns stay intact so a later
# rehydrate can recover the bytes from stored parameters). Defined here -- in the database boundary -- because it describes the
# persisted shape of the column, not cache policy. ``backend.workflows.attachment_cache`` re-exports it for the eviction layer.
EVICTED_MARKER = "[evicted]"

assert "'" not in EVICTED_MARKER  # interpolated as a SQL literal below
# A plain ``data_b64 = marker`` still loads every clip's bytes to compare them. octet_length (SQLite 3.43+) reads only the
# stored size, so the CASE compares just the rows whose size matches the marker: 10 ms -> 2 ms on a 160-clip chat.
EVICTED_SQL = (
    f"CASE WHEN octet_length(data_b64) = {len(EVICTED_MARKER.encode())} THEN data_b64 = '{EVICTED_MARKER}' ELSE 0 END"
    if sqlite3.sqlite_version_info >= (3, 43, 0)
    else f"data_b64 = '{EVICTED_MARKER}'"
)

# Unaliased workflow_attachments in each reader. Correlate by the unique FK
# so newer access history wins over the value stored at birth or before 0113.
RECENT_ACCESSES = (
    "COALESCE((SELECT recent_accesses FROM workflow_attachment_access "
    "WHERE attachment_id = workflow_attachments.id), workflow_attachments.recent_accesses) AS recent_accesses"
)

# Match idx_artifact_size exactly. An evicted attachment contributes no bytes,
# and the padding adjustment keeps one- and two-byte artifacts exact.
_SIZE = (
    f"CASE WHEN data_b64 = '{EVICTED_MARKER}' THEN NULL "
    "ELSE (length(data_b64) / 4) * 3 - (length(data_b64) - length(rtrim(data_b64, '='))) END"
)


async def occupied_bytes(db: aiosqlite.Connection) -> int:
    rows = await db.execute_fetchall(f"SELECT COALESCE(SUM({_SIZE}), 0) FROM workflow_attachments INDEXED BY idx_artifact_size")  # nosec B608
    return int(list(rows)[0][0])


async def cached_artifacts(db: aiosqlite.Connection, *, cutoff: str | None = None, recency: bool = False):
    """Load candidate metadata only when eviction or cleanup needs it."""
    columns = f", {RECENT_ACCESSES}" if recency else ""
    sql = (
        f"SELECT id, {_SIZE} AS size, seed, generation_metadata{columns} "  # nosec B608 -- fixed SQL fragments
        f"FROM workflow_attachments INDEXED BY idx_artifact_size WHERE {_SIZE} IS NOT NULL"
    )
    if cutoff is not None:
        sql += " AND created_at < ?"
    # Equal access counts are evicted oldest id first, regardless of index order.
    if recency:
        sql += " ORDER BY id"
    return await db.execute_fetchall(sql, (cutoff,) if cutoff is not None else ())


async def eviction_metadata(db: aiosqlite.Connection, attachment_id: int) -> sqlite3.Row | None:
    rows = list(
        await db.execute_fetchall(
            f"SELECT {EVICTED_SQL} AS evicted, seed, generation_metadata FROM workflow_attachments WHERE id = ?",
            (attachment_id,),
        )
    )
    return rows[0] if rows else None


async def mark_evicted(db: aiosqlite.Connection, attachment_ids: Iterable[int]) -> None:
    """Replace bytes only for victims checked for recovery within this same write transaction."""
    updates = [(EVICTED_MARKER, aid) for aid in attachment_ids]
    if updates:
        await db.executemany("UPDATE workflow_attachments SET data_b64 = ? WHERE id = ?", updates)


async def store_accesses(db: aiosqlite.Connection, attachment_ids: list[int], first: int) -> None:
    """Assign counters in input order, including repeated ids, and write once per existing row."""
    counters: dict[int, list[int]] = {}
    for counter, aid in enumerate(attachment_ids, first):
        counters.setdefault(aid, []).append(counter)
    ids = list(counters)
    for start in range(0, len(ids), 900):
        chunk = ids[start : start + 900]
        marks = ",".join("?" * len(chunk))
        rows = await db.execute_fetchall(
            f"SELECT id, {RECENT_ACCESSES} FROM workflow_attachments WHERE id IN ({marks})",
            chunk,  # nosec B608
        )
        updates = []
        for row in rows:
            aid = row["id"]
            recent = decode_recent_accesses(row["recent_accesses"]) or []
            updates.append((aid, json.dumps((counters[aid][::-1] + recent)[:3])))
        await db.executemany(
            "INSERT INTO workflow_attachment_access(attachment_id, recent_accesses) VALUES (?, ?) "
            "ON CONFLICT(attachment_id) DO UPDATE SET recent_accesses = excluded.recent_accesses",
            updates,
        )


def decode_recent_accesses(raw: Any) -> list[int] | None:
    """Ignore malformed legacy counters."""
    try:
        parsed = json.loads(raw)
    except (TypeError, ValueError):
        return None
    return parsed if isinstance(parsed, list) and all(isinstance(v, int) for v in parsed) else None


def staging_root() -> str:
    """Root for file-path attachments.

    Each open/stat validates realpath containment inline so CodeQL can trace the guard to the sink.
    """
    configured = os.environ.get("ORB_WORKFLOW_STAGING_DIR") or tempfile.gettempdir()
    return os.path.realpath(configured)


def encode_metadata_field(value: object, field_name: str, workflow_id: str, filename: str) -> str | None:
    """Strictly JSON-encode dict metadata, otherwise return None.

    Log serialization failures, including non-finite numbers, and store NULL
    so malformed metadata does not prevent inserting the attachment.
    """
    if not isinstance(value, dict):
        return None
    try:
        return json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        logger.warning(
            "workflow %r attachment %r %s contains non-JSON-serializable values; storing NULL",
            scrub_log(workflow_id),
            scrub_log(filename),
            field_name,
        )
        return None


async def get_workflow_attachment_by_id(att_id: int) -> WorkflowAttachmentRow | None:
    rows = await select_rows(
        "SELECT id, message_id, mime_type, data_b64, filename, created_at, "
        "workflow_id, parent_attachment_id, annotation, seed, generation_metadata, "
        f"consumption_metadata, active_sibling_id, {RECENT_ACCESSES} "
        "FROM workflow_attachments WHERE id = ?",
        (att_id,),
    )
    return cast(WorkflowAttachmentRow, dict(rows[0])) if rows else None


async def conversation_attachment_ids(cid: str, ids: Sequence[int]) -> set[int]:
    """The subset of *ids* that are attachments on messages of conversation *cid*."""
    if not ids:
        return set()
    placeholders = ",".join("?" * len(ids))
    rows = await select_rows(
        "SELECT wa.id FROM workflow_attachments wa JOIN messages m ON m.id = wa.message_id "  # nosec B608 -- placeholders only
        f"WHERE m.conversation_id = ? AND wa.id IN ({placeholders})",
        (cid, *ids),
    )
    return {int(row["id"]) for row in rows}


async def message_workflow_attachment_ids(message_id: int, workflow_id: str) -> list[int]:
    """The ids of one workflow's attachments on a message, oldest first, without reading their bytes."""
    rows = await select_rows(
        "SELECT id FROM workflow_attachments WHERE message_id = ? AND workflow_id = ? ORDER BY id", (message_id, workflow_id)
    )
    return [int(row["id"]) for row in rows]


async def get_workflow_attachment_meta(att_id: int) -> WorkflowAttachmentMeta | None:
    """One row without its bytes, for a reader that may never need them."""
    rows = await select_rows(
        "SELECT id, message_id, mime_type, filename, created_at, "
        "workflow_id, parent_attachment_id, annotation, seed, generation_metadata, "
        f"consumption_metadata, active_sibling_id, {RECENT_ACCESSES} "
        "FROM workflow_attachments WHERE id = ?",
        (att_id,),
    )
    return cast(WorkflowAttachmentMeta, dict(rows[0])) if rows else None


async def get_workflow_attachment_bytes(att_id: int) -> bytes | None:
    """One row's stored bytes, or None when the row is gone or its bytes are evicted."""
    rows = await select_rows("SELECT data_b64 FROM workflow_attachments WHERE id = ?", (att_id,))
    if not rows or rows[0]["data_b64"] == EVICTED_MARKER:
        return None
    return base64.b64decode(rows[0]["data_b64"])


async def insert_workflow_attachment_row(
    message_id: int,
    attachment: dict,
    *,
    db: aiosqlite.Connection | None = None,
    insert_as_evicted: bool = False,
    first_access: int | None = None,
) -> int:
    """Insert one workflow attachment row."""
    workflow_id = attachment.get("workflow_id")
    if not isinstance(workflow_id, str) or not workflow_id:
        raise ValueError(f"workflow_id must be a non-empty string; got {workflow_id!r}")

    has_data = "data" in attachment
    has_path = "path" in attachment
    if has_data == has_path:
        raise ValueError("attachment must have exactly one of 'data' or 'path'")

    # Validate emptiness up front so marker-mode inserts skip byte materialization entirely -- reading multi-GB artifacts only
    # to discard them for EVICTED_MARKER would block unrelated writes while the enclosing BEGIN IMMEDIATE transaction is open.
    # Path-branch emptiness check is stat-driven, matching attachment_cache's _estimate_size and
    # validate_workflow_attachment_shape.
    safe_path: str | None = None
    if has_path:
        path = attachment["path"]
        if not isinstance(path, str):
            raise ValueError(f"path must be a string; got {type(path).__name__}")
        # Confine to the staging root before any stat/open (see staging_root).
        resolved = os.path.realpath(path)
        if not resolved.startswith(staging_root() + os.sep):
            raise ValueError("path escapes the workflow staging root")
        safe_path = resolved
        if os.path.getsize(safe_path) == 0:
            raise ValueError("attachment data is empty")
    else:
        raw = attachment["data"]
        if not isinstance(raw, (bytes, bytearray)):
            raise ValueError(f"data must be bytes; got {type(raw).__name__}")
        if not raw:
            raise ValueError("attachment data is empty")

    if insert_as_evicted:
        data_b64 = EVICTED_MARKER
    elif has_path:
        assert safe_path is not None
        # Read off the event loop: a large artifact would otherwise stall every live stream for the whole read.
        data_b64 = base64.b64encode(await asyncio.to_thread(Path(safe_path).read_bytes)).decode("ascii")
    else:
        data_b64 = base64.b64encode(bytes(attachment["data"])).decode("ascii")

    filename = attachment.get("filename")
    if not isinstance(filename, str):
        raise ValueError(f"filename must be a string; got {type(filename).__name__}")

    mime = attachment.get("mime")
    if not isinstance(mime, str):
        raise ValueError(f"mime must be a string; got {type(mime).__name__}")

    parent_attachment_id = attachment.get("parent_attachment_id")
    annotation = attachment.get("annotation")
    seed = attachment.get("seed")
    generation_metadata_json = encode_metadata_field(
        attachment.get("generation_metadata"), "generation_metadata", workflow_id, filename
    )
    consumption_metadata_json = encode_metadata_field(
        attachment.get("consumption_metadata"), "consumption_metadata", workflow_id, filename
    )

    async def _write(conn: aiosqlite.Connection) -> int:
        rows = list(await conn.execute_fetchall("SELECT id FROM messages WHERE id = ?", (message_id,)))
        if not rows:
            raise LookupError(f"message_id {message_id!r} does not exist")
        now = datetime.now(UTC).isoformat()
        cur = await conn.execute(
            """INSERT INTO workflow_attachments
               (message_id, mime_type, data_b64, filename, created_at,
                workflow_id, parent_attachment_id, annotation, seed,
                generation_metadata, consumption_metadata, recent_accesses)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                message_id,
                mime,
                data_b64,
                filename,
                now,
                workflow_id,
                parent_attachment_id,
                annotation,
                seed,
                generation_metadata_json,
                consumption_metadata_json,
                json.dumps([first_access]) if first_access is not None else None,
            ),
        )
        att_id = cur.lastrowid
        assert att_id is not None
        return att_id

    if db is not None:
        return await _write(db)
    async with get_db() as own_db:
        att_id = await _write(own_db)
        await own_db.commit()
        return att_id
