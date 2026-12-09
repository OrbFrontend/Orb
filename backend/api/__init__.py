"""FastAPI application factory and lifecycle."""

from __future__ import annotations

import asyncio
import logging
import os
import sqlite3
from contextlib import asynccontextmanager

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles

from ..database import close_wal_anchor, current_db_path, init_db, open_wal_anchor
from ..features import slop_suggestions
from ..features.backups import schema_safety_problems as preset_schema_safety_problems
from ..features.cards import focus_ready
from ..features.cards import http_session as card_http_session
from ..inference.local_models import onnx_runtime
from ..inference.local_models.llama_server import manager
from .access_gate import AccessGateMiddleware
from .admission import DatasetAdmissionMiddleware
from .assistant import flush_transcripts
from .cache_control import CacheControlMiddleware
from .compression import TextGZipMiddleware
from .deps import FRONTEND_DIR
from .errors import register_error_handlers
from .request_guard import RequestGuardMiddleware
from .routes import ROUTERS
from .routes.storage import VACUUM_FREE_BYTES, free_bytes

logger = logging.getLogger(__name__)


async def _warm_detector() -> None:
    """Settle the head detector's readiness while the browser is still opening.

    The first character listing asks it, and with the detector downloaded that imports onnxruntime (~60 ms) on the page's
    critical path; without the detector it is one stat. Started at once, the import would hold the GIL through uvicorn's
    last startup steps and delay the launcher's readiness check by as much, so it waits for that check to be answered.
    """
    await asyncio.sleep(0.05)
    await asyncio.to_thread(focus_ready)


@asynccontextmanager
async def lifespan(app: FastAPI):
    migrated = await init_db()
    db_path = current_db_path()
    # Reclaim pages from rebuild migrations or accumulated deletions. Gate VACUUM
    # to avoid rewriting on ordinary boots; before yield, no request holds a connection.
    if migrated or free_bytes(db_path) > VACUUM_FREE_BYTES:
        vac = sqlite3.connect(db_path, isolation_level=None)
        try:
            vac.execute("VACUUM")
        finally:
            vac.close()
    # Schema safety check for the preset/backup engine. Non-fatal at startup: it guards backup integrity, not normal queries, so
    # a developer schema change that left the live schema uncovered or unlike a fresh install must warn loudly (naming the
    # constant/migration to fix) rather than block boot. The preset ops themselves still call assert_schema_safe and fail hard
    # on the same problems.
    conn = sqlite3.connect(db_path)
    try:
        problems = preset_schema_safety_problems(conn)
    finally:
        conn.close()
    if problems:
        logger.error(
            "Preset/backup schema safety check failed; exports, snapshots and restores "
            "will be refused until this is fixed:\n  - " + "\n  - ".join(problems)
        )
    logger.info("Database initialized")
    # One idle connection held for the life of the process, so the transient per-query connections are never the last WAL
    # connection and stop paying 32 KiB of wal-index teardown each (see open_wal_anchor). Opened last: migrations, init_db and
    # the VACUUM above all want the file to themselves, and the anchor is only useful once requests start.
    await open_wal_anchor()
    warm_detector = asyncio.create_task(_warm_detector())
    try:
        async with card_http_session():
            yield
    finally:
        warm_detector.cancel()
        await asyncio.gather(warm_detector, return_exceptions=True)
        try:
            # A conversation held by a run cut off at shutdown is stored before the database closes.
            await flush_transcripts()
            await slop_suggestions.shutdown()
            # Every supervised llama-server child. Without this teardown an orphan keeps its model resident and holds the GPU
            # after Orb exits. A process that never imported a workflow or feature that owns one has an empty registry and
            # nothing to do.
            await manager.shutdown_all()
            # ONNX sessions are not subprocesses, but a 385 MB graph held past shutdown is the same class of leak as an orphaned
            # child, and the release is what lets a model file be replaced on the next start.
            onnx_runtime.release()
        finally:
            # Nested so a child that refuses to die still releases the anchor,
            # whose close is what performs the final WAL checkpoint.
            await close_wal_anchor()


def build_app() -> FastAPI:
    """Construct and return the configured FastAPI application."""
    app = FastAPI(
        title="Orb",
        lifespan=lifespan,
        docs_url=None,
        redoc_url=None,
        telemetry={"tracing": False, "metrics": False, "logs": False, "operation_spans": False, "auto_configure": False},
    )

    # Level 6 rather than Starlette's 9: on a 900 KB conversation list, 9 costs ~20% more CPU for a body about 1% smaller.
    app.add_middleware(TextGZipMiddleware, minimum_size=1024, compresslevel=6)
    app.add_middleware(CacheControlMiddleware)
    app.add_middleware(DatasetAdmissionMiddleware)
    # Inside the gate: strangers to a locked server still get only its anonymous page.
    app.add_middleware(RequestGuardMiddleware)
    app.add_middleware(AccessGateMiddleware)

    # Static first: no route lives under /static, and the router matches in order, so an asset last in line would test all
    # ~220 API routes first -- ~0.4 ms per file, on the ~120 modules and stylesheets every page load revalidates.
    if os.path.isdir(FRONTEND_DIR):
        app.mount("/static", StaticFiles(directory=FRONTEND_DIR), name="static")

    # Routes join the app directly rather than through include_router, which builds every route a second time, its own copy,
    # on the first request that walks past it -- ~40 ms of the first page load's requests. A router's own prefix, tags and
    # dependencies are already in its routes from decoration; the copy would add only app.dependency_overrides, unused here.
    for router in ROUTERS:
        app.router.routes.extend(router.routes)

    register_error_handlers(app)

    return app
