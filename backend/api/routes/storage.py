"""Storage inspection and age-based cleanup routes."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from datetime import UTC, datetime, timedelta

from fastapi import APIRouter

from ...core.locks import maintenance_lock
from ...database import checkpoint_wal, current_db_path, logs_size_before, wipe_logs_older_than
from ...workflows.attachment_cache import aged_artifact_size, evict_older_than
from ..schemas import CleanupRequest

router = APIRouter()
logger = logging.getLogger(__name__)


def needs_startup_vacuum(free: int, total: int) -> bool:
    """Only rewrite the file automatically if at most four bytes remain per byte reclaimed."""
    return free > 32 * 1024 * 1024 and free * 5 >= total


def _database_page_usage(conn: sqlite3.Connection) -> tuple[int, int]:
    """Free and total bytes including pages in the WAL that have yet to be checkpointed."""
    size = int(conn.execute("PRAGMA page_size").fetchone()[0])
    free = int(conn.execute("PRAGMA freelist_count").fetchone()[0])
    total = int(conn.execute("PRAGMA page_count").fetchone()[0])
    return free * size, total * size


def compact_on_startup(conn: sqlite3.Connection) -> None:
    """A busy writer or insufficient temporary space can defer optional compaction."""
    try:
        if needs_startup_vacuum(*_database_page_usage(conn)):
            conn.execute("VACUUM")
    except sqlite3.OperationalError as exc:
        # Extended SQLite codes keep the primary result in the low byte.
        code = getattr(exc, "sqlite_errorcode", 0) & 0xFF
        if code not in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED, sqlite3.SQLITE_FULL):
            raise
        logger.warning("Skipped automatic storage cleanup: %s", exc)


def _db_bytes() -> int:
    path = current_db_path()
    return os.path.getsize(path) if os.path.exists(path) else 0


def _cutoff(days: int) -> str | None:
    """ISO-8601 UTC cutoff for ``days`` back; None (= no age limit) for 0."""
    if days <= 0:
        return None
    return (datetime.now(UTC) - timedelta(days=days)).isoformat()


def free_bytes(db_path: str | None = None) -> int:
    """Bytes on the database freelist, available for reuse by SQLite."""
    db_path = current_db_path() if db_path is None else db_path
    if not os.path.exists(db_path):
        return 0
    conn = sqlite3.connect(db_path)
    try:
        return _database_page_usage(conn)[0]
    finally:
        conn.close()


def vacuum_sync(db_path: str | None = None) -> bool:
    """Vacuum a SQLite database synchronously."""
    db_path = current_db_path() if db_path is None else db_path
    vac = sqlite3.connect(db_path, isolation_level=None)
    try:
        vac.execute("PRAGMA busy_timeout = 5000")
        vac.execute("VACUUM")
    except sqlite3.OperationalError:
        return False
    finally:
        vac.close()
    # VACUUM rewrites every page through the WAL, and the lifespan anchor means no last-close checkpoint follows this connection
    # out. Reclaim it here, or the compaction the user just asked for hands the space straight back to a database-sized WAL.
    checkpoint_wal(db_path)
    return True


@router.get("/api/storage")
async def api_storage(days: int = 0):
    """What a cleanup at this cutoff would reclaim. ``days=0`` means everything."""
    cutoff = _cutoff(days)
    art_count, art_bytes = await aged_artifact_size(cutoff)
    log_count, log_bytes = await logs_size_before(cutoff)
    return {
        "artifacts": {"count": art_count, "bytes": art_bytes},
        "logs": {"count": log_count, "bytes": log_bytes},
        "db_bytes": _db_bytes(),
        "free_bytes": free_bytes(),
    }


@router.post("/api/storage/cleanup")
async def api_storage_cleanup(data: CleanupRequest):
    """Compact on request at any size. Only remove media or logs when explicitly selected."""
    cutoff = _cutoff(data.days)
    artifacts_evicted = bytes_freed = logs_wiped = 0
    async with maintenance_lock():
        if data.artifacts:
            artifacts_evicted, bytes_freed = await evict_older_than(cutoff)
        if data.logs:
            logs_wiped = await wipe_logs_older_than(cutoff)
        before = _db_bytes()
        compacted = await asyncio.to_thread(vacuum_sync)
        after = _db_bytes()
    return {
        "artifacts_evicted": artifacts_evicted,
        "logs_wiped": logs_wiped,
        # What the user actually got back on disk. Falls back to the eviction's own byte count when the VACUUM lost its race,
        # since those pages are available to SQLite even when the file could not shrink.
        "bytes_reclaimed": max(before - after, 0) if compacted else bytes_freed,
        "compacted": compacted,
    }
