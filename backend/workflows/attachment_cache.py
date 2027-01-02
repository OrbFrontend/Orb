"""Cache workflow attachment bytes with size accounting and recovery-aware eviction."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import os
from collections.abc import Collection, Mapping, Sequence
from typing import Any

import aiosqlite

from ..database.connection import get_db, read_db
from ..database.queries.messages import register_workflow_attachment_persister
from ..database.queries.workflow_attachments import (
    EVICTED_MARKER as EVICTED_MARKER,
)
from ..database.queries.workflow_attachments import (
    cached_artifacts,
    decode_recent_accesses,
    encode_metadata_field,
    eviction_metadata,
    insert_workflow_attachment_row,
    mark_evicted,
    occupied_bytes,
    staging_root,
    store_accesses,
)
from .registry import get_workflow

logger = logging.getLogger(__name__)

# EVICTED_MARKER is re-exported from the database boundary above (where it describes the persisted ``data_b64`` shape) so
# eviction's callers -- the routes, toolkit, and image_gen references -- import it from this module.


class RehydrateAlreadyDoneError(ValueError):
    """Raised by ``rehydrate_attachment`` when the row already holds bytes.

    Subclass of ``ValueError`` so broader ``except ValueError`` handlers in the rehydrate path still catch it as a write-refusal
    class; the HTTP route catches it specifically and maps to 409 (race lost: a concurrent rehydrate already restored the
    bytes).
    """


# Attachment rejection reasons are response strings displayed by frontend chips. Oversized entries without seed/metadata cannot
# recover and are dropped; workflows must declare produces_artifacts to persist attachments. Routes also report
# validator-specific rejection reasons verbatim.
OVERSIZE_NO_METADATA_REASON = "too large to cache and missing the settings needed to restore it"
WORKFLOW_NOT_PRODUCES_ARTIFACTS_REASON = "this workflow does not support attachments"


def project_rejected_attachment(a: Mapping[str, Any], originating_attachment_id: int | None) -> dict:
    """Client-facing projection of one rejected-attachment record.

    The HTTP routes and the SSE persistence layer both surface rejections in this shape. ``reason`` falls back to
    ``OVERSIZE_NO_METADATA_REASON`` for helper-class entries that carry none; ``originating_attachment_id`` is the group root
    the rejection relates to (``None`` for first-write rejections, which have no DB row yet).
    """
    return {
        "filename": a.get("filename"),
        "workflow_id": a.get("workflow_id"),
        "mime": a.get("mime"),
        "reason": a.get("reason") or OVERSIZE_NO_METADATA_REASON,
        "originating_attachment_id": originating_attachment_id,
    }


def _is_produces_artifacts_workflow(workflow_id: str) -> bool:
    """True iff ``workflow_id`` resolves to a registered workflow whose ``produces_artifacts`` is True. Unregistered ids return
    False so an attachment carrying a stale workflow_id is refused at the cache boundary.
    """
    w = get_workflow(workflow_id)
    return bool(w and w.produces_artifacts)


def _lru3_key(c: dict) -> float:
    """Sort eviction by the oldest recorded access counter, smallest first.

    Missing/empty access lists sort last via infinity, defensively preserving malformed or legacy rows.
    """
    ra = c.get("recent_accesses")
    if not ra:
        return float("inf")
    return float(ra[-1])


def _plan_eviction(candidates: list[dict], shortfall: int) -> list[dict]:
    """Oldest-first (LRU-3) eviction prefix covering *shortfall* bytes.

    Returns the victim candidate dicts in eviction order; empty when *shortfall* is already non-positive. Shared by the
    rehydrate, single-insert, and batch-insert paths so all three budget the cache with identical ordering. Candidates
    explicitly marked ``rehydratable=False`` are pinned and skipped.
    """
    victims: list[dict] = []
    if shortfall <= 0:
        return victims
    for victim in sorted(candidates, key=_lru3_key):
        if shortfall <= 0:
            break
        if not victim.get("rehydratable", True):
            continue
        victims.append(victim)
        shortfall -= victim["size"]
    return victims


async def _get_budget_bytes_on(db: aiosqlite.Connection) -> int:
    rows = list(await db.execute_fetchall("SELECT attachment_cache_budget_bytes FROM settings WHERE id = 1"))
    return int(rows[0]["attachment_cache_budget_bytes"]) if rows else 0


async def _byte_bearing_candidates_on(db: aiosqlite.Connection) -> list[dict]:
    rows = await cached_artifacts(db, recency=True)
    return [
        {
            "id": r["id"],
            "size": int(r["size"] or 0),
            "recent_accesses": decode_recent_accesses(r["recent_accesses"]),
            "rehydratable": _stored_rehydratable(r["seed"], r["generation_metadata"]),
        }
        for r in rows
    ]


def _covered(victims: list[dict], shortfall: int) -> bool:
    """Whether an eviction plan releases enough bytes for ``shortfall``."""
    return shortfall <= 0 or sum(v["size"] for v in victims) >= shortfall


async def rehydrate_attachment(attachment_id: int, data: bytes, *, consumption_metadata: dict | None = None) -> None:
    """Restore evicted bytes into an attachment row."""
    new_size = len(data)
    data_b64 = base64.b64encode(bytes(data)).decode("ascii")
    cm_json = (
        encode_metadata_field(consumption_metadata, "consumption_metadata", "<rehydrate>", "<rehydrate>")
        if consumption_metadata is not None
        else None
    )

    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await eviction_metadata(db, attachment_id)
        if row is None:
            raise LookupError(f"workflow_attachment {attachment_id!r} does not exist")
        if not row["evicted"]:
            raise RehydrateAlreadyDoneError(f"workflow_attachment {attachment_id!r} bytes are present; rehydrate refused")

        budget = await _get_budget_bytes_on(db)
        if new_size > budget:
            raise ValueError(
                f"workflow_attachment {attachment_id!r} size {new_size} exceeds cache budget {budget}; refusing to rehydrate"
            )

        shortfall = await occupied_bytes(db) + new_size - budget
        victims = _plan_eviction(await _byte_bearing_candidates_on(db), shortfall) if shortfall > 0 else []
        if not _covered(victims, shortfall):
            raise ValueError(f"workflow_attachment {attachment_id!r} cannot fit without evicting unrecoverable artifacts")
        await mark_evicted(db, (victim["id"] for victim in victims))

        # A rehydrated row starts a new access history, just like a fresh insert.
        first = await _reserve_accesses(db, 1)
        await db.execute("DELETE FROM workflow_attachment_access WHERE attachment_id = ?", (attachment_id,))
        await db.execute(
            "UPDATE workflow_attachments SET data_b64 = ?, recent_accesses = ?, "
            "consumption_metadata = CASE WHEN ? THEN ? ELSE consumption_metadata END WHERE id = ?",
            (
                data_b64,
                json.dumps([first]) if first is not None else None,
                consumption_metadata is not None,
                cm_json,
                attachment_id,
            ),
        )
        await db.commit()


async def evict(attachment_id: int) -> None:
    """Sentinel-mark the row: overwrite ``data_b64`` with EVICTED_MARKER, leave every other column intact. The preserved columns
    each carry weight on rehydration: ``seed`` + ``generation_metadata`` let the workflow regenerate the bytes
    deterministically; ``filename`` / ``mime_type`` / ``workflow_id`` / ``parent_attachment_id`` keep the row renderable +
    groupable while it is byteless. Byte count is not preserved -- it is derived from ``data_b64``'s length at read time, so
    an evicted row reports 0 (the sentinel decodes to 0 bytes) and rehydrate sizes itself against the bytes the caller
    provides.
    """
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        row = await eviction_metadata(db, attachment_id)
        if row is not None and not row["evicted"]:
            if not _stored_rehydratable(row["seed"], row["generation_metadata"]):
                raise ValueError(f"workflow_attachment {attachment_id!r} has no usable recovery metadata; eviction refused")
            await mark_evicted(db, [attachment_id])
        await db.commit()


async def _aged_candidates_on(db: aiosqlite.Connection, cutoff: str | None) -> list[tuple[int, int]]:
    """``(id, size)`` for every byte-bearing, evictable row older than ``cutoff``.

    ``cutoff`` is an ISO-8601 UTC string (None = no age limit). ``created_at`` is stored in that same format, so a plain string
    compare orders correctly -- the trick queries/stats.py already documents and relies on.

    ``_stored_rehydratable`` is applied here in Python rather than as SQL: it JSON-decodes ``generation_metadata`` and
    shape-checks it, which a ``seed IS NOT NULL`` test cannot approximate.
    """
    rows = await cached_artifacts(db, cutoff=cutoff)
    return [(int(r["id"]), int(r["size"] or 0)) for r in rows if _stored_rehydratable(r["seed"], r["generation_metadata"])]


async def aged_artifact_size(cutoff: str | None) -> tuple[int, int]:
    """``(count, bytes)`` that ``evict_older_than(cutoff)`` would release.

    Read-only preview for the cleanup UI, so the age choice is made against real numbers. Same candidate set as the evictor, so
    the preview cannot disagree with what the cleanup then does.
    """
    async with read_db() as db:
        candidates = await _aged_candidates_on(db, cutoff)
    return len(candidates), sum(size for _, size in candidates)


async def evict_older_than(cutoff: str | None) -> tuple[int, int]:
    """Sentinel-evict every evictable artifact created before ``cutoff`` (None = every artifact regardless of age). Returns
    ``(count, bytes_freed)``.

    Bulk counterpart to ``evict``: same marker, same preserved columns, so an age-based cleanup stays as reversible as a budget
    eviction -- the images come back through the normal rehydrate button.

    Rows without usable recovery metadata are skipped, not destroyed. Today that is TTS audio, which stores no seed.
    """
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        candidates = await _aged_candidates_on(db, cutoff)
        await mark_evicted(db, (attachment_id for attachment_id, _ in candidates))
        await db.commit()
    return len(candidates), sum(size for _, size in candidates)


async def _reserve_accesses(db: aiosqlite.Connection, n: int) -> int | None:
    """Reserve n consecutive counters in this transaction and return the first."""
    if not n:
        return None
    await db.execute("UPDATE settings SET attachment_access_counter = attachment_access_counter + ? WHERE id = 1", (n,))
    rows = list(await db.execute_fetchall("SELECT attachment_access_counter FROM settings WHERE id = 1"))
    return int(rows[0][0]) - n + 1 if rows else None


async def record_access(attachment_ids: list[int]) -> None:
    """Record an attachment access and update its recency."""
    if not attachment_ids:
        return
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        first = await _reserve_accesses(db, len(attachment_ids))
        if first is not None:
            await store_accesses(db, attachment_ids, first)
        await db.commit()


def _estimate_size(attachment: dict) -> int:
    """Size for the eviction-budget check, without reading the file twice.

    Inline-data attachments report exact byte counts via ``len``. Path-shape entries use ``os.path.getsize``; an unreadable path
    raises ``OSError`` up to the caller. The row helper's later ``open()`` would have raised on the same path -- surfacing the
    failure here means the eviction loop never runs for a doomed insert, so the cache never evicts real bytes to make room for a
    row that won't materialize.
    """
    raw = attachment.get("data")
    if isinstance(raw, (bytes, bytearray)):
        return len(raw)
    path = attachment.get("path")
    if isinstance(path, str):
        # Confine to the staging root before stat (see staging_root).
        resolved = os.path.realpath(path)
        if not resolved.startswith(staging_root() + os.sep):
            raise ValueError("path escapes the workflow staging root")
        return os.path.getsize(resolved)
    return 0


def _is_rehydratable(attachment: dict) -> bool:
    """Gate for marker-insertion: only atts carrying both seed (non-empty string) and strictly JSON-serializable
    generation_metadata (dict) can be safely stored as evicted markers, because rehydrate needs both to reproduce the bytes
    later. Atts lacking either field would become permanently unrecoverable rows if marker-stored, so they are refused
    (single-row) or dropped from the batch (batch). Empty-dict metadata is allowed -- some workflows regenerate
    deterministically from seed alone.
    """
    seed = attachment.get("seed")
    md = attachment.get("generation_metadata")
    return isinstance(seed, str) and bool(seed) and _serializable_metadata_dict(md)


def _serializable_metadata_dict(value: object) -> bool:
    """True for dicts that survive the strict JSON storage contract."""
    if not isinstance(value, dict):
        return False
    try:
        json.dumps(value, allow_nan=False)
    except (TypeError, ValueError):
        return False
    return True


def _stored_rehydratable(seed: object, generation_metadata: object) -> bool:
    """Apply the recovery contract to the database's encoded row shape."""
    if not isinstance(seed, str) or not seed or not isinstance(generation_metadata, str):
        return False
    try:
        decoded = json.loads(generation_metadata)
    except (TypeError, ValueError):
        return False
    return _serializable_metadata_dict(decoded)


def validate_workflow_attachment_shape(attachment: Any) -> tuple[bool, str | None]:
    """Validate a workflow-attachment payload."""
    if not isinstance(attachment, dict):
        return False, "not a dict"
    workflow_id = attachment.get("workflow_id")
    if not isinstance(workflow_id, str) or not workflow_id:
        return False, "workflow_id must be a non-empty string"
    filename = attachment.get("filename")
    if not isinstance(filename, str):
        return False, "filename must be a string"
    mime = attachment.get("mime")
    if not isinstance(mime, str):
        return False, "mime must be a string"
    has_data = "data" in attachment
    has_path = "path" in attachment
    if has_data == has_path:
        return False, "exactly one of 'data' or 'path' required"
    if has_data:
        data = attachment["data"]
        if not isinstance(data, (bytes, bytearray)):
            return False, "data must be bytes"
        if not data:
            return False, "data is empty"
    else:
        path = attachment["path"]
        if not isinstance(path, str):
            return False, "path must be a string"
        # Confine to the staging root before stat (see staging_root).
        resolved = os.path.realpath(path)
        if not resolved.startswith(staging_root() + os.sep):
            return False, "path is outside the workflow staging area"
        try:
            if not os.path.isfile(resolved):
                return False, "path does not exist or is not a regular file"
            if os.path.getsize(resolved) == 0:
                return False, "path points at an empty file"
        except OSError:
            return False, "path is not stat-able"
    return True, None


async def _check_flat_parent_on(db: aiosqlite.Connection, parent_id: int, expected_message_id: int) -> None:
    """Verify a parent attachment belongs to the expected message."""
    rows = list(
        await db.execute_fetchall(
            "SELECT parent_attachment_id, message_id FROM workflow_attachments WHERE id = ?", (parent_id,)
        )
    )
    if not rows:
        raise LookupError(f"parent_attachment_id {parent_id!r} does not exist")
    if rows[0]["parent_attachment_id"] is not None:
        raise ValueError(
            f"parent_attachment_id {parent_id!r} is itself a sibling "
            f"(its parent={rows[0]['parent_attachment_id']!r}); "
            f"workflow_attachments groups must stay flat -- pass the root id"
        )
    if rows[0]["message_id"] != expected_message_id:
        raise ValueError(
            f"parent_attachment_id {parent_id!r} belongs to message "
            f"{rows[0]['message_id']!r}, not {expected_message_id!r}; "
            f"workflow_attachments groups are intra-message -- the parent "
            f"root must be attached to the same message as the new sibling"
        )


async def variant_on_show(root_id: int) -> int | None:
    async with get_db() as db:
        return await _variant_on_show_on(db, root_id)


async def workflow_group_ids(root_id: int) -> list[int]:
    """The ids of *root_id*'s group, oldest first: the `group` a render hands `insert_workflow_variant`."""
    async with get_db() as db:
        rows = await db.execute_fetchall(
            "SELECT id FROM workflow_attachments WHERE id = ? OR parent_attachment_id = ? ORDER BY id", (root_id, root_id)
        )
    return [row["id"] for row in rows]


async def _may_activate_on(
    db: aiosqlite.Connection, message_id: int, attachment: Mapping[str, Any], on_show: int | None, shown: int | None
) -> bool:
    """Whether a new variant may take the screen: the user has not paged to
    another one since *shown*, and the message still reads as it was rendered."""
    if shown is not None and on_show != shown:
        return False
    metadata = attachment.get("generation_metadata")
    source = metadata.get("source_text") if isinstance(metadata, Mapping) else None
    if source is None:
        return True
    rows = list(await db.execute_fetchall("SELECT content FROM messages WHERE id = ?", (message_id,)))
    return bool(rows and rows[0][0] == source)


async def insert_workflow_attachment(
    message_id: int, attachment: dict, *, mark_active: bool = True, shown: int | None = None
) -> tuple[int | None, dict | None]:
    """Cache and insert one workflow attachment."""
    parent_id = attachment.get("parent_attachment_id")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        on_show = await _variant_on_show_on(db, parent_id) if shown is not None and isinstance(parent_id, int) else None
        new_id, rejected = await _insert_one_on(db, message_id, attachment)
        if (
            new_id is not None
            and mark_active
            and isinstance(parent_id, int)
            and not isinstance(parent_id, bool)
            and await _may_activate_on(db, message_id, attachment, on_show, shown)
        ):
            await _set_active_sibling_on(db, parent_id, new_id)
        await db.commit()
    return new_id, rejected


async def insert_workflow_variant(
    message_id: int, attachment: dict, *, group: Sequence[int] = (), shown: int | None = None
) -> tuple[int | None, dict | None]:
    """Insert a streamed render into its newest surviving group, or start a new one.

    Activate only if shown is None or still active, preserving mid-run swipes.
    Let an in-progress write commit before propagating Stop.
    """

    async def write() -> tuple[int | None, dict | None]:
        async with get_db() as db:
            await db.execute("BEGIN IMMEDIATE")
            root_id = await _surviving_root_on(db, message_id, group)
            on_show = await _variant_on_show_on(db, root_id) if root_id is not None else None
            new_id, rejected = await _insert_one_on(db, message_id, {**attachment, "parent_attachment_id": root_id})
            if (
                new_id is not None
                and root_id is not None
                and await _may_activate_on(db, message_id, attachment, on_show, shown)
            ):
                await _set_active_sibling_on(db, root_id, new_id)
            await db.commit()
        return new_id, rejected

    task = asyncio.ensure_future(write())
    try:
        return await asyncio.shield(task)
    except asyncio.CancelledError:
        await asyncio.wait({task})
        raise


async def _surviving_root_on(db: aiosqlite.Connection, message_id: int, group: Sequence[int]) -> int | None:
    for att_id in reversed(group):
        rows = list(
            await db.execute_fetchall(
                "SELECT id, parent_attachment_id FROM workflow_attachments WHERE id = ? AND message_id = ?",
                (att_id, message_id),
            )
        )
        if rows:
            return rows[0]["parent_attachment_id"] or rows[0]["id"]
    return None


async def _variant_on_show_on(db: aiosqlite.Connection, root_id: int) -> int | None:
    """The group member the renderer shows: the active one, else the newest."""
    rows = list(
        await db.execute_fetchall(
            "SELECT a.id FROM workflow_attachments a JOIN workflow_attachments r ON r.id = ? "
            "WHERE a.id = r.active_sibling_id AND (a.id = r.id OR a.parent_attachment_id = r.id)",
            (root_id,),
        )
    )
    if rows:
        return rows[0]["id"]
    rows = list(
        await db.execute_fetchall(
            "SELECT MAX(id) AS id FROM workflow_attachments WHERE id = ? OR parent_attachment_id = ?", (root_id, root_id)
        )
    )
    return rows[0]["id"] if rows else None


async def set_workflow_consumption_metadata(attachment_id: int, consumption_metadata: dict) -> None:
    """Rewrite one row's consumption metadata, for a verdict that arrives after its render."""
    encoded = encode_metadata_field(consumption_metadata, "consumption_metadata", "", str(attachment_id))
    async with get_db() as db:
        await db.execute("UPDATE workflow_attachments SET consumption_metadata = ? WHERE id = ?", (encoded, attachment_id))
        await db.commit()


async def _insert_one_on(db: aiosqlite.Connection, message_id: int, attachment: dict) -> tuple[int | None, dict | None]:
    """Evict for, then insert, one attachment inside the caller's write transaction."""
    parent_id = attachment.get("parent_attachment_id")
    new_size = _estimate_size(attachment)
    workflow_id = attachment.get("workflow_id") or ""

    if not _is_produces_artifacts_workflow(workflow_id):
        # Only declared artifact workflows may persist rows; reject before any DB writes so BEGIN IMMEDIATE rolls back clean.
        return (None, {**attachment, "reason": WORKFLOW_NOT_PRODUCES_ARTIFACTS_REASON})

    if isinstance(parent_id, int) and not isinstance(parent_id, bool):
        await _check_flat_parent_on(db, parent_id, message_id)

    budget = await _get_budget_bytes_on(db)
    insert_as_marker = new_size > budget
    if insert_as_marker and not _is_rehydratable(attachment):
        return (None, {**attachment, "reason": OVERSIZE_NO_METADATA_REASON})

    occupied = 0 if insert_as_marker else await occupied_bytes(db)
    shortfall = 0 if insert_as_marker else occupied + new_size - budget
    candidates = await _byte_bearing_candidates_on(db) if shortfall > 0 else []
    victims = _plan_eviction(candidates, shortfall)

    # Pinned legacy rows may leave too little safe capacity for this artifact. Preserve the new row as a marker when it is
    # recoverable; otherwise reject it instead of destroying an irreplaceable old row.
    if not insert_as_marker and not _covered(victims, shortfall):
        if not _is_rehydratable(attachment):
            return (None, {**attachment, "reason": OVERSIZE_NO_METADATA_REASON})
        insert_as_marker = True
        victims = _plan_eviction(candidates, occupied - budget)

    await mark_evicted(db, (victim["id"] for victim in victims))

    # Record birth in the INSERT. Updating even one byte later can rewrite the whole artifact.
    new_id = await insert_workflow_attachment_row(
        message_id, attachment, db=db, insert_as_evicted=insert_as_marker, first_access=await _reserve_accesses(db, 1)
    )
    return (new_id, None)


async def _set_active_sibling_on(db: aiosqlite.Connection, root_id: int, sibling_id: int | None) -> None:
    await db.execute("UPDATE workflow_attachments SET active_sibling_id = ? WHERE id = ?", (sibling_id, root_id))


async def insert_workflow_attachments(
    message_id: int,
    attachments: list[dict],
    *,
    db: aiosqlite.Connection | None = None,
    mark_active: bool = True,
    shown: int | None = None,
) -> tuple[list[int], list[dict]]:
    """Cache and insert workflow attachments atomically."""
    if not attachments:
        return [], []

    # Step 0: policy partition. Attachments whose workflow_id does not resolve to a produces_artifacts=True workflow are routed
    # to rejected_atts and excluded from byte accounting; they never touch the DB and never trigger eviction of valid
    # byte-bearing rows.
    rejected_idx_policy: set[int] = {
        i for i, att in enumerate(attachments) if not _is_produces_artifacts_workflow(att.get("workflow_id") or "")
    }
    effective_indices = [i for i in range(len(attachments)) if i not in rejected_idx_policy]

    # OSError on a bad path-shape size surfaces before any DB work (write-lock not yet taken), so the eviction loop never runs
    # for an insert that would have failed to materialize.
    sizes: dict[int, int] = {i: _estimate_size(attachments[i]) for i in effective_indices}
    new_total = sum(sizes.values())

    async def _run(conn: aiosqlite.Connection) -> tuple[list[int], list[dict]]:
        # Enforce the caller-owned-transaction contract: the read-then-evict-then-insert sequence below relies on the write
        # lock to keep the candidate snapshot stable. Self-managed branch below acquires BEGIN IMMEDIATE before calling in, so
        # this guard only ever fires for a caller-provided `db` that skipped it.
        if not getattr(conn, "in_transaction", False):
            raise RuntimeError(
                "insert_workflow_attachments: caller-provided db must hold "
                "an active write transaction (BEGIN IMMEDIATE) before "
                "invoking; the read-then-evict-then-insert sequence relies "
                "on the write lock to keep the candidate snapshot stable"
            )

        # Validate every supplied parent_attachment_id under the write lock before any plan or write. Same invariant as the
        # single-row path: siblings must hang off a root, never off another sibling. Dedup so repeated parents in one batch cost
        # a single SELECT. Policy-rejected entries are skipped -- they will never insert, so their parent ids do not need
        # verification.
        seen_parents: set[int] = set()
        for i in effective_indices:
            pid = attachments[i].get("parent_attachment_id")
            if not isinstance(pid, int) or isinstance(pid, bool):
                continue
            if pid in seen_parents:
                continue
            seen_parents.add(pid)
            await _check_flat_parent_on(conn, pid, message_id)

        initial_selection = {pid: await _variant_on_show_on(conn, pid) for pid in seen_parents} if shown is not None else {}
        budget = await _get_budget_bytes_on(conn)
        occupied = await occupied_bytes(conn)
        existing = await _byte_bearing_candidates_on(conn) if occupied + new_total > budget else []
        pinned_occupied = sum(c["size"] for c in existing if not c["rehydratable"])
        new_byte_capacity = max(0, budget - pinned_occupied)

        # Step A: marker/reject new atts biggest-first until the new byte-bearing total fits in budget. Markering one big new
        # att can spare many small existing rows from eviction, so this is the first lever to pull. Tie-break by input index for
        # determinism. Policy-rejected indices are excluded.
        plan_mark_new: set[int] = set()
        rejected_idx_oversize: set[int] = set()
        new_byte_total = new_total
        if new_byte_total > new_byte_capacity:
            indexed = sorted(effective_indices, key=lambda i: (-sizes[i], i))
            for i in indexed:
                if new_byte_total <= new_byte_capacity:
                    break
                if not _is_rehydratable(attachments[i]):
                    rejected_idx_oversize.add(i)
                else:
                    plan_mark_new.add(i)
                new_byte_total -= sizes[i]

        # Step B: evict existing oldest-first for any residual shortfall (occupied + new_byte_total > budget). Runtime
        # over-budget state (occupied alone > budget after a settings shrink) also converges here on the next write.
        victims = _plan_eviction(existing, (occupied + new_byte_total) - budget)
        await mark_evicted(conn, (victim["id"] for victim in victims))

        first = await _reserve_accesses(conn, len(effective_indices) - len(rejected_idx_oversize))
        new_ids_by_input_idx: dict[int, int] = {}
        rejected_atts: list[dict] = []
        for i, att in enumerate(attachments):
            if i in rejected_idx_policy:
                rejected_atts.append({**att, "reason": WORKFLOW_NOT_PRODUCES_ARTIFACTS_REASON})
                continue
            if i in rejected_idx_oversize:
                rejected_atts.append({**att, "reason": OVERSIZE_NO_METADATA_REASON})
                continue
            new_id = await insert_workflow_attachment_row(
                message_id,
                att,
                db=conn,
                insert_as_evicted=(i in plan_mark_new),
                first_access=first + len(new_ids_by_input_idx) if first is not None else None,
            )
            new_ids_by_input_idx[i] = new_id

        new_ids = [new_ids_by_input_idx[i] for i in sorted(new_ids_by_input_idx.keys())]

        if mark_active:
            for i, att in enumerate(attachments):
                if i not in new_ids_by_input_idx:
                    continue
                parent_id = att.get("parent_attachment_id")
                if (
                    isinstance(parent_id, int)
                    and not isinstance(parent_id, bool)
                    and await _may_activate_on(conn, message_id, att, initial_selection.get(parent_id), shown)
                ):
                    await _set_active_sibling_on(conn, parent_id, new_ids_by_input_idx[i])

        return new_ids, rejected_atts

    if db is not None:
        return await _run(db)
    async with get_db() as own_db:
        await own_db.execute("BEGIN IMMEDIATE")
        result = await _run(own_db)
        await own_db.commit()
        return result


async def set_active_sibling(root_id: int, sibling_id: int | None, *, expected_message_id: int | None = None) -> None:
    """Persist the active attachment variant."""
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        root_rows = list(
            await db.execute_fetchall(
                "SELECT id, parent_attachment_id, message_id FROM workflow_attachments WHERE id = ?", (root_id,)
            )
        )
        if not root_rows:
            raise LookupError(f"workflow_attachment root {root_id!r} does not exist")
        root_row = root_rows[0]
        if expected_message_id is not None and root_row["message_id"] != expected_message_id:
            raise LookupError(f"workflow_attachment root {root_id!r} not on message {expected_message_id!r}")
        if root_row["parent_attachment_id"] is not None:
            raise ValueError(f"workflow_attachment {root_id!r} is not a root")
        if sibling_id is not None:
            sib_rows = list(
                await db.execute_fetchall(
                    "SELECT id, parent_attachment_id, message_id FROM workflow_attachments WHERE id = ?", (sibling_id,)
                )
            )
            if not sib_rows:
                raise LookupError(f"workflow_attachment sibling {sibling_id!r} does not exist")
            sib_row = sib_rows[0]
            if sib_row["message_id"] != root_row["message_id"]:
                raise LookupError(f"sibling {sibling_id!r} not on the same message as root {root_id!r}")
            if sib_row["id"] != root_id and sib_row["parent_attachment_id"] != root_id:
                raise ValueError(f"sibling {sibling_id!r} does not belong to root {root_id!r}'s group")
        await _set_active_sibling_on(db, root_id, sibling_id)
        await db.commit()


async def _active_sibling_on(db: aiosqlite.Connection, root_id: int) -> int | None:
    """Read a group root's ``active_sibling_id``; None when the row is gone."""
    rows = list(await db.execute_fetchall("SELECT active_sibling_id FROM workflow_attachments WHERE id = ?", (root_id,)))
    return rows[0]["active_sibling_id"] if rows else None


def _delete_result(deleted_ids: list[int], *, group_empty: bool, root_id: int, active_sibling_id: int | None) -> dict:
    """The one return shape of :func:`delete_workflow_attachments` (see its docstring)."""
    return {"deleted_ids": deleted_ids, "group_empty": group_empty, "root_id": root_id, "active_sibling_id": active_sibling_id}


async def delete_workflow_attachments(
    target_id: int, *, scope: str, expected_message_id: int | None = None, seen: Collection[int] | None = None
) -> dict:
    """Delete an attachment variant, its group, or every variant but this one.

    With *seen*, ``group`` and ``others`` delete only those ids: a variant that landed after the user confirmed survives, and
    becomes the root when the old root is deleted.
    """
    if scope not in ("variant", "group", "others"):
        raise ValueError(f"scope must be 'variant', 'group' or 'others'; got {scope!r}")
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        rows = list(
            await db.execute_fetchall(
                "SELECT id, parent_attachment_id, message_id, active_sibling_id, annotation "
                "FROM workflow_attachments WHERE id = ?",
                (target_id,),
            )
        )
        if not rows:
            raise LookupError(f"workflow_attachment {target_id!r} does not exist")
        target = rows[0]
        if expected_message_id is not None and target["message_id"] != expected_message_id:
            raise LookupError(f"workflow_attachment {target_id!r} not on message {expected_message_id!r}")
        root_id = target["parent_attachment_id"] or target_id
        root_rows = list(
            await db.execute_fetchall("SELECT active_sibling_id, annotation FROM workflow_attachments WHERE id = ?", (root_id,))
        )
        root_active = root_rows[0]["active_sibling_id"] if root_rows else None
        root_annotation = root_rows[0]["annotation"] if root_rows else None
        group_ids = [
            x["id"]
            for x in await db.execute_fetchall(
                "SELECT id FROM workflow_attachments WHERE id = ? OR parent_attachment_id = ? ORDER BY id", (root_id, root_id)
            )
        ]
        if scope == "variant":
            doomed = {target_id}
        else:
            doomed = set(group_ids) - ({target_id} if scope == "others" else set())
            if seen is not None:
                doomed &= set(seen)
        deleted_ids = [i for i in group_ids if i in doomed]
        survivors = [i for i in group_ids if i not in doomed]
        marks = ",".join("?" * len(deleted_ids))

        if not survivors:
            await db.execute("DELETE FROM workflow_attachments WHERE id = ? OR parent_attachment_id = ?", (root_id, root_id))
            await db.commit()
            return _delete_result(deleted_ids, group_empty=True, root_id=root_id, active_sibling_id=None)

        new_root = target_id if scope == "others" else (root_id if root_id in survivors else survivors[0])
        if new_root != root_id:
            new_active = None
            if scope != "others" and root_active is not None and root_active != root_id and root_active in survivors:
                new_active = root_active
            # The old root joins too when it survives: `others` from a view that predates it keeps it as a variant.
            await db.execute(
                "UPDATE workflow_attachments SET parent_attachment_id = ?, active_sibling_id = NULL "
                "WHERE (parent_attachment_id = ? OR id = ?) AND id != ?",
                (new_root, root_id, root_id, new_root),
            )
            # Only a root row's annotation reaches the LLM prefix (prompting.base), so the promoted root inherits the deleted
            # root's annotation; otherwise deleting the root variant would silently change the message's model-visible text.
            await db.execute(
                "UPDATE workflow_attachments SET parent_attachment_id = NULL, annotation = ? WHERE id = ?",
                (root_annotation, new_root),
            )
            await _set_active_sibling_on(db, new_root, new_active)
        elif scope == "others":
            await _set_active_sibling_on(db, new_root, None)
        if deleted_ids:
            await db.execute(f"DELETE FROM workflow_attachments WHERE id IN ({marks})", deleted_ids)  # nosec B608
        after = await _active_sibling_on(db, new_root)
        await db.commit()
        return _delete_result(deleted_ids, group_empty=False, root_id=new_root, active_sibling_id=after)


# Wire this module's batch persister into the database layer's add_message seam (dependency inversion -- the DB layer must not
# import up into backend.workflows). Registered at import; backend.workflows is always imported before any workflow attachment
# reaches add_message.
register_workflow_attachment_persister(insert_workflow_attachments)
