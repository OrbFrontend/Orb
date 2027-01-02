from __future__ import annotations

import json
import logging
import sqlite3
from collections.abc import Callable, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, Literal, Protocol, cast

import aiosqlite

from ...core.domain_types import MessageRole
from ..connection import check_expected, get_db, get_workflow_slot, immediate_tx, read_db, select_rows, set_workflow_slot
from ..models import (
    ImageAttachmentRef,
    MessageListing,
    MessageRow,
    MessageWithAttachments,
    UserAttachmentRow,
    WorkflowAttachmentRowBase,
)
from .agentic import copy_agentic_runs
from .director_state import update_director_state
from .fragment_state import insert_state_events
from .reply_prompts import drop_reply_prompt_outdated_by
from .stats import add_generated_chars
from .workflow_attachments import EVICTED_SQL, RECENT_ACCESSES
from .worlds import mark_changesets_stale_on

logger = logging.getLogger(__name__)


class _WorkflowAttachmentPersister(Protocol):
    """Persists workflow attachments inside ``add_message``'s transaction.

    Implemented by ``backend.workflows.attachment_cache.insert_workflow_attachments``
    and registered at import time -- see the dependency-inversion note below.
    """

    async def __call__(self, message_id: int, attachments: list[dict], *, db: Any = None) -> tuple[list[int], list[dict]]: ...


# Workflow persistence callback avoids importing workflows into database. Insert attachments in the message transaction, sharing
# its write lock. Unset is valid for DB-only use; receiving attachments then is a wiring error.
_workflow_attachment_persister: _WorkflowAttachmentPersister | None = None


def register_workflow_attachment_persister(fn: _WorkflowAttachmentPersister) -> None:
    """Wire the workflow-attachment persister into ``add_message``.

    Called once, at import of ``backend.workflows.attachment_cache``.
    """
    global _workflow_attachment_persister
    _workflow_attachment_persister = fn


# Use SQLite unary + to keep the recursive conversation guard unindexed. This forces parent_id seeks rather than
# full-conversation scans at every subtree step; the conversation check still runs as a filter.
_SAME_CONVERSATION = "+m.conversation_id = ?"

#: SQLite's default ``SQLITE_MAX_VARIABLE_NUMBER`` is 999 on older builds.
_SQL_PARAM_CHUNK = 900


def _chunked(items: list[int], size: int) -> list[list[int]]:
    return [items[i : i + size] for i in range(0, len(items), size)]


def _levels_deepest_first(pairs: Sequence[tuple[int, int]]) -> list[list[int]]:
    """Group ``(depth, id)`` pairs into id lists, deepest depth first."""
    by_depth: dict[int, list[int]] = {}
    for depth, message_id in pairs:
        by_depth.setdefault(depth, []).append(message_id)
    return [by_depth[d] for d in sorted(by_depth, reverse=True)]


async def get_path_to_leaf(cid: str, leaf_id: int) -> list[MessageWithAttachments]:
    """Walk parent_id chain from leaf to root, return ordered root->leaf."""
    async with read_db() as db:
        return await _path_to_leaf(db, cid, leaf_id)


async def _path_to_leaf(db: aiosqlite.Connection, cid: str, leaf_id: int, limit: int = -1) -> list[MessageWithAttachments]:
    # One recursive walk rather than one round trip per message: a long chat's active path is thousands of rows deep and
    # every read of it paid for that chain. The recursive step stops on a parent that is missing or in another conversation,
    # which is where the old loop broke. Sort the fetched row references by depth in Python. An ORDER BY on m.* can
    # otherwise spill the entire chat, including drafts and decision records, to SQLite's temporary files.
    rows = await db.execute_fetchall(
        f"""
                WITH RECURSIVE ancestors(depth, id, parent_id) AS (
                    SELECT 0, id, parent_id FROM messages WHERE id = ? AND conversation_id = ?
                    UNION ALL
                    SELECT a.depth + 1, m.id, m.parent_id FROM messages m
                    JOIN ancestors a ON m.id = a.parent_id
                    WHERE {_SAME_CONVERSATION}
                    LIMIT ?
                )
                SELECT m.*, a.depth FROM ancestors a
                JOIN messages m ON m.id = a.id
                """,
        (leaf_id, cid, cid, limit),
    )
    path: list[MessageWithAttachments] = []
    for row in sorted(rows, key=lambda r: r["depth"], reverse=True):
        # Decode message snapshots before labeling the dict a MessageWithAttachments, whose fields are typed as dicts.
        msg = dict(row)
        del msg["depth"]
        raw_fc = msg.get("fragment_cooldowns")
        msg["fragment_cooldowns"] = json.loads(raw_fc) if raw_fc else {}
        msg["decision_cooldowns"] = _decoded_json_object(msg.get("decision_cooldowns"))
        msg["decision_evaluations"] = _decoded_json_object(msg.get("decision_evaluations"))
        path.append(cast(MessageWithAttachments, msg))
    return path


def _decoded_json_object(raw: object) -> dict:
    """A JSON object column as a dict; ``{}`` for empty, missing, or malformed.

    Malformed decodes to empty rather than raising: these columns are snapshots and diagnostics, and one unreadable row must not
    make a whole conversation unopenable.
    """
    if isinstance(raw, Mapping):
        return dict(raw)
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        decoded = json.loads(raw)
    except ValueError:
        return {}
    return decoded if isinstance(decoded, dict) else {}


def decision_evaluations_of(message: Mapping[str, Any] | None) -> dict:
    """Return decoded decision evaluations for either raw or decoded message rows."""
    return _decoded_json_object((message or {}).get("decision_evaluations"))


_USER_ATTACHMENT_COLUMNS = "id, message_id, mime_type, data_b64, filename, size, created_at"
_WORKFLOW_ATTACHMENT_META = (
    "id, message_id, mime_type, filename, created_at, "
    "workflow_id, parent_attachment_id, annotation, seed, generation_metadata, "
    f"consumption_metadata, active_sibling_id, {RECENT_ACCESSES}"
)

# The listing's projections: every column but the bytes. A chat's attachments are megabytes of base64 -- a 289-message chat with
# spoken replies carried 24 MB of it -- and serialising that into the one response that opens the chat was most of the time the
# open took. Whether a workflow row is evicted is the only fact about its bytes the client needs up front; the comparison runs
# inside SQLite, so the bytes never become Python strings.
_USER_ATTACHMENT_SUMMARY_COLUMNS = "id, message_id, mime_type, filename, size, created_at"
# generation_metadata (a TTS clip's voice conditioning runs to kilobytes of speaker tokens) and recent_accesses are read only
# by the server, so the listing leaves them out too: they were ~85% of a spoken chat's listing.
_WORKFLOW_ATTACHMENT_SUMMARY_COLUMNS = (
    "id, message_id, mime_type, filename, created_at, "
    "workflow_id, parent_attachment_id, annotation, seed, "
    f"consumption_metadata, active_sibling_id, {EVICTED_SQL} AS evicted"
)


async def _child_rows_by_message(
    messages: Sequence[MessageRow], *, table: str, columns: str, db: aiosqlite.Connection
) -> dict[int, list]:
    """Fetch per-message child rows from *table* in message index order.

    Every message id gets an entry (empty list when it has no children), so callers can assign unconditionally.
    """
    by_msg: dict[int, list] = {m["id"]: [] for m in messages}
    for ids in _chunked(list(by_msg), _SQL_PARAM_CHUNK):
        placeholders = ",".join("?" * len(ids))
        sql = f"SELECT {columns} FROM {table} WHERE message_id IN ({placeholders}) ORDER BY message_id, id"  # nosec B608 -- module literals, ids parameterised
        for row in await db.execute_fetchall(sql, ids):
            by_msg[row["message_id"]].append(dict(row))
    return by_msg


async def _attach_attachments(
    db: aiosqlite.Connection, messages: list[MessageWithAttachments], *, workflow_bytes: bool
) -> None:
    if not messages:
        return
    user_by_msg = await _child_rows_by_message(messages, table="user_attachments", columns=_USER_ATTACHMENT_COLUMNS, db=db)
    columns = _WORKFLOW_ATTACHMENT_META + (", data_b64" if workflow_bytes else "")
    wf_by_msg = await _child_rows_by_message(messages, table="workflow_attachments", columns=columns, db=db)
    for m in messages:
        m["user_attachments"] = user_by_msg[m["id"]]
        m["workflow_attachments"] = wf_by_msg[m["id"]]


async def get_active_path(cid: str) -> list[MessageWithAttachments]:
    """Get active path messages (root->leaf) without their attachments.

    For readers that only need the messages themselves -- counting, scanning
    content, mapping ids -- and would otherwise load every attachment's bytes.
    """
    async with read_db() as db:
        return await _active_path(db, cid)


async def _active_path(db: aiosqlite.Connection, cid: str, limit: int = -1) -> list[MessageWithAttachments]:
    rows = list(await db.execute_fetchall("SELECT active_leaf_id FROM conversations WHERE id = ?", (cid,)))
    return await _path_to_leaf(db, cid, rows[0][0], limit) if rows and rows[0][0] else []


async def get_recent_messages(cid: str, limit: int) -> list[MessageWithAttachments]:
    """Walk only the requested suffix of the active branch, including the leaf."""
    if limit <= 0:
        return []
    async with read_db() as db:
        return await _active_path(db, cid, limit)


async def get_active_path_turns(cid: str) -> dict[int, int]:
    """The active path's message ids, root to leaf, each mapped to its turn_index.

    For readers that key on the branch alone: the full rows would carry every message's content and decode its snapshots.
    """
    rows = await select_rows(
        f"""
                WITH RECURSIVE ancestors(depth, id, parent_id, turn_index) AS (
                    SELECT 0, m.id, m.parent_id, m.turn_index FROM conversations c
                    JOIN messages m ON m.id = c.active_leaf_id AND m.conversation_id = c.id
                    WHERE c.id = ?
                    UNION ALL
                    SELECT a.depth + 1, m.id, m.parent_id, m.turn_index FROM messages m
                    JOIN ancestors a ON m.id = a.parent_id
                    WHERE {_SAME_CONVERSATION}
                )
                SELECT id, turn_index FROM ancestors ORDER BY depth DESC
                """,
        (cid, cid),
    )
    return {int(r["id"]): r["turn_index"] for r in rows}


async def get_messages(cid: str, *, workflow_bytes: bool = True) -> list[MessageWithAttachments]:
    """Load history with user uploads. Prompt-only readers can omit workflow payloads while retaining annotations."""
    async with read_db() as db:
        messages = await _active_path(db, cid)
        await _attach_attachments(db, messages, workflow_bytes=workflow_bytes)
        return messages


async def get_messages_before(cid: str, message_id: int, *, workflow_bytes: bool = True) -> list[MessageWithAttachments]:
    """Return root-to-leaf messages before message_id, with both attachment kinds loaded.

    Missing, foreign-conversation and root anchors return [].
    """
    async with read_db() as db:
        rows = list(
            await db.execute_fetchall("SELECT parent_id FROM messages WHERE id = ? AND conversation_id = ?", (message_id, cid))
        )
        if not rows or rows[0]["parent_id"] is None:
            return []
        messages = await _path_to_leaf(db, cid, rows[0]["parent_id"])
        await _attach_attachments(db, messages, workflow_bytes=workflow_bytes)
        return messages


async def get_messages_with_branch_info(cid: str) -> list[MessageListing]:
    """Get active path messages with branch navigation metadata for the frontend.

    Attachments come as byte-free summaries (see the projections above); the
    client fetches each attachment's bytes from its content route.
    """
    # Every read shares one connection: this listing opens a chat, and each separate connection cost ~1 ms of setup.
    async with read_db() as db:
        path = await _active_path(db, cid)
        if not path:
            return []
        user_by_msg = await _child_rows_by_message(
            path, table="user_attachments", columns=_USER_ATTACHMENT_SUMMARY_COLUMNS, db=db
        )
        wf_by_msg = await _child_rows_by_message(
            path, table="workflow_attachments", columns=_WORKFLOW_ATTACHMENT_SUMMARY_COLUMNS, db=db
        )
        messages = [cast(MessageListing, m) for m in path]
        for m in messages:
            m["user_attachments"] = user_by_msg[m["id"]]
            m["workflow_attachments"] = wf_by_msg[m["id"]]
        # One query for every sibling set on the path, not one per message: the parents are exactly the path's own ids shifted
        # by one, so a single ``parent_id IN (...)`` covers them all and the grouping happens here.
        parent_ids = sorted({int(p) for m in messages if (p := m.get("parent_id")) is not None})
        siblings_by_parent: dict[int | None, list[int]] = {}
        # Root messages are their own sibling set, and no ``IN`` list can hold NULL, so they need the one extra query.
        if any(m.get("parent_id") is None for m in messages):
            siblings_by_parent[None] = [
                r["id"]
                for r in await db.execute_fetchall(
                    "SELECT id FROM messages WHERE conversation_id = ? AND parent_id IS NULL ORDER BY id ASC", (cid,)
                )
            ]
        for chunk in _chunked(parent_ids, _SQL_PARAM_CHUNK):
            placeholders = ",".join("?" * len(chunk))
            rows = await db.execute_fetchall(
                # ORDER BY parent_id, id keeps each group contiguous and each group's ids ascending, which is the order the
                # branch pager numbers swipes in.
                f"SELECT id, parent_id FROM messages WHERE conversation_id = ? AND parent_id IN ({placeholders}) "  # nosec B608 -- placeholders is only '?' chars, ids are parameterised
                "ORDER BY parent_id ASC, id ASC",
                (cid, *chunk),
            )
            for r in rows:
                siblings_by_parent.setdefault(r["parent_id"], []).append(r["id"])

    for msg in messages:
        sibling_ids = siblings_by_parent.get(msg.get("parent_id"), [])
        idx = sibling_ids.index(msg["id"]) if msg["id"] in sibling_ids else 0
        msg["branch_count"] = len(sibling_ids)
        msg["branch_index"] = idx
        msg["prev_branch_id"] = sibling_ids[idx - 1] if idx > 0 else None
        msg["next_branch_id"] = sibling_ids[idx + 1] if idx < len(sibling_ids) - 1 else None
    return messages


_INSERT_MESSAGE = """
    INSERT INTO messages (conversation_id, role, content, writer_draft, turn_index, parent_id,
                          fragment_cooldowns, created_at, speaker_member_id, exchange_id, persona_id,
                          persona_name, decision_evaluations, decision_cooldowns)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
"""


async def copy_message_path(
    source_cid: str,
    target_cid: str,
    messages: Sequence[MessageRow],
    member_map: Mapping[str, str],
    remap_decisions: Callable[[Mapping[str, Any], Mapping[int, int]], dict],
    *,
    summary_id: int | None = None,
) -> dict[int, int]:
    """Copy a checkpoint or a compressed tail in one transaction, advancing the leaf only once.

    Insert in path order so earlier anchors are already mapped when the caller remaps a decision.
    A summary starts a new story with no valid anchors, cooldown history or inspector logs.
    """
    if not messages:
        return {}
    id_map: dict[int, int] = {}
    parent_id = summary_id
    async with immediate_tx() as db:
        now = datetime.now(UTC).isoformat()
        for index, msg in enumerate(messages, 1):
            speaker = msg.get("speaker_member_id")
            decisions = remap_decisions(decision_evaluations_of(msg), id_map if summary_id is None else {})
            cur = await db.execute(
                _INSERT_MESSAGE,
                (
                    target_cid,
                    msg["role"],
                    msg["content"],
                    msg.get("writer_draft"),
                    msg["turn_index"] if summary_id is None else index,
                    parent_id,
                    json.dumps(msg.get("fragment_cooldowns") or {}) if summary_id is None else "{}",
                    now,
                    member_map.get(speaker) if speaker else None,
                    msg.get("exchange_id"),
                    msg.get("persona_id"),
                    msg.get("persona_name"),
                    json.dumps(decisions, ensure_ascii=False),
                    json.dumps(msg.get("decision_cooldowns") or {}),
                ),
            )
            parent_id = cur.lastrowid
            assert parent_id is not None
            id_map[msg["id"]] = parent_id

        # Copy only the uploads and logs belonging to these messages. Neither
        # the original workflow media nor the upload bytes pass through Python.
        await db.executemany(
            """INSERT INTO user_attachments (message_id, mime_type, data_b64, filename, size, created_at)
               SELECT ?, mime_type, data_b64, filename, size, ? FROM user_attachments WHERE message_id = ? ORDER BY id""",
            [(new, now, old) for old, new in id_map.items()],
        )
        if summary_id is None:
            await db.executemany(
                """INSERT INTO conversation_logs (
                       conversation_id, turn_index, tool_calls, active_moods_after, injection_block,
                       injection_block_without_moods, agent_latency_ms, created_at, message_id,
                       reasoning_director, reasoning_writer, reasoning_editor, feedback, latency_breakdown, models,
                       agentic_report)
                   SELECT ?, turn_index, tool_calls, active_moods_after, injection_block,
                          injection_block_without_moods, agent_latency_ms, ?, ?,
                          reasoning_director, reasoning_writer, reasoning_editor, feedback, latency_breakdown, models,
                          agentic_report
                   FROM conversation_logs WHERE message_id = ? AND conversation_id = ? ORDER BY id""",
                [(target_cid, now, new, old, source_cid) for old, new in id_map.items()],
            )
            await copy_agentic_runs(db, source_cid, target_cid, id_map)
        await db.execute(
            "UPDATE conversations SET updated_at = ?, active_leaf_id = ? WHERE id = ?", (now, parent_id, target_cid)
        )
    return id_map


async def add_message(
    cid: str,
    role: MessageRole,
    content: str,
    turn_index: int,
    parent_id: int | None = None,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    fragment_cooldowns: dict[str, int] | None = None,
    speaker_member_id: str | None = None,
    exchange_id: str | None = None,
    persona_id: int | None = None,
    persona_name: str | None = None,
    writer_draft: str | None = None,
    decision_evaluations: Mapping[str, Any] | None = None,
    decision_cooldowns: Mapping[str, int] | None = None,
    state_events: Sequence[Mapping[str, Any]] | None = None,
    advance_leaf: bool = False,
    active_moods: list | None = None,
    macro_choices: dict | None = None,
    count_generated: bool = False,
) -> tuple[int, list[dict]]:
    """Insert a message and return its id and rejected attachments.

    *state_events* are the state-fragment changes the reply produced, in apply order. They are anchored on the new row inside
    the same transaction, so a saved reply and its state cannot diverge. When
    supplied, Director moods and macro choices also commit with the reply.
    """
    # workflow atts are materialized into a fresh list[dict] the cache writer owns and mutates (it tags rejects with a 'reason'
    # and shallow-copies); the read-only user atts stay as the caller's mappings.
    workflow_atts: list[dict] = []
    user_atts: list[Mapping[str, Any]] = []
    for att in attachments or []:
        src = att.get("source")
        if isinstance(src, str) and src.startswith("workflow:"):
            workflow_atts.append(dict(att))
        else:
            user_atts.append(att)

    rejected_workflow_atts: list[dict] = []

    async with get_db() as db:
        # BEGIN IMMEDIATE so the workflow batch's read-then-evict-then-insert sequence executes under the write lock alongside
        # the message INSERT. The cache helper enforces this -- it raises if its conn is not already in a transaction.
        await db.execute("BEGIN IMMEDIATE")
        now = datetime.now(UTC).isoformat()
        try:
            cur = await db.execute(
                _INSERT_MESSAGE,
                (
                    cid,
                    role,
                    content,
                    writer_draft,
                    turn_index,
                    parent_id,
                    json.dumps(fragment_cooldowns or {}),
                    now,
                    speaker_member_id,
                    exchange_id,
                    persona_id,
                    persona_name,
                    json.dumps(dict(decision_evaluations or {}), ensure_ascii=False),
                    json.dumps(dict(decision_cooldowns or {})),
                ),
            )
        except sqlite3.IntegrityError as e:
            raise ValueError(f"Foreign key constraint failed for conversation={cid}, parent={parent_id}: {e}") from e
        message_id = cur.lastrowid
        assert message_id is not None
        for att in user_atts:
            await db.execute(
                "INSERT INTO user_attachments (message_id, mime_type, data_b64, filename, size, created_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (message_id, att["mime_type"], att["data_b64"], att.get("filename"), att.get("size"), now),
            )
        # Persist workflow attachments through the registered persister (see register_workflow_attachment_persister) so the
        # database layer never imports up into backend.workflows.
        if workflow_atts:
            if _workflow_attachment_persister is None:
                raise RuntimeError(
                    "workflow attachments supplied to add_message but no persister is "
                    "registered -- import backend.workflows before producing them"
                )
            _, rejected_workflow_atts = await _workflow_attachment_persister(message_id, workflow_atts, db=db)
        await insert_state_events(db, cid, message_id, state_events or (), now)
        if active_moods is not None:
            await update_director_state(cid, active_moods, macro_choices=macro_choices, db=db)
        if count_generated:
            # Count after the INSERT, in the same transaction, so two first replies
            # cannot both land before the lifetime counter is seeded.
            try:
                await add_generated_chars(len(content), db=db)
            except sqlite3.Error:
                if not db.in_transaction:
                    raise
                logger.exception("Failed to update generated-chars counter")
        if advance_leaf:
            await db.execute("UPDATE conversations SET updated_at = ?, active_leaf_id = ? WHERE id = ?", (now, message_id, cid))
        else:
            await db.execute("UPDATE conversations SET updated_at = ? WHERE id = ?", (now, cid))
        await db.commit()

    return message_id, rejected_workflow_atts


async def add_after_reply_changes(
    cid: str, message_id: int, state_events: Sequence[Mapping[str, Any]], fragment_cooldowns: Mapping[str, int]
) -> None:
    """Commit what the steps after a saved reply changed on it, in one transaction: the state changes they made, in apply
    order, and the cooldown snapshot those changes and the feedback left."""
    async with get_db() as db:
        await db.execute("BEGIN IMMEDIATE")
        await insert_state_events(db, cid, message_id, state_events, datetime.now(UTC).isoformat())
        await db.execute(
            "UPDATE messages SET fragment_cooldowns = ? WHERE id = ?", (json.dumps(dict(fragment_cooldowns)), message_id)
        )
        await db.commit()


async def get_user_attachments_for_message(message_id: int) -> list[UserAttachmentRow]:
    rows = await select_rows(
        "SELECT id, mime_type, data_b64, filename, size, created_at FROM user_attachments WHERE message_id = ? ORDER BY id",
        (message_id,),
    )
    return [cast(UserAttachmentRow, dict(r)) for r in rows]


async def get_user_attachment_by_id(attachment_id: int) -> UserAttachmentRow | None:
    rows = await select_rows(
        f"SELECT {_USER_ATTACHMENT_COLUMNS} FROM user_attachments WHERE id = ?",  # nosec B608 -- module literal
        (attachment_id,),
    )
    return cast(UserAttachmentRow, dict(rows[0])) if rows else None


_IMAGE_REF_SELECT = (
    "SELECT id, message_id, 'workflow' AS source, mime_type, workflow_id, parent_attachment_id, active_sibling_id "
    "FROM workflow_attachments WHERE {where} AND mime_type LIKE 'image/%' "
    "UNION ALL "
    "SELECT id, message_id, 'upload' AS source, mime_type, NULL, NULL, NULL "
    "FROM user_attachments WHERE {where} AND mime_type LIKE 'image/%'"
)


async def image_attachments_for_messages(message_ids: Sequence[int]) -> dict[int, list[ImageAttachmentRef]]:
    """Each message's image attachments from both tables, oldest first, without reading a byte of them."""
    found: dict[int, list[ImageAttachmentRef]] = {}
    for chunk in _chunked(list(dict.fromkeys(message_ids)), _SQL_PARAM_CHUNK // 2):
        where = f"message_id IN ({','.join('?' * len(chunk))})"
        rows = await select_rows(
            _IMAGE_REF_SELECT.format(where=where) + " ORDER BY id",  # nosec B608 -- module literal and '?' placeholders only
            (*chunk, *chunk),
        )
        for row in rows:
            found.setdefault(row["message_id"], []).append(cast(ImageAttachmentRef, dict(row)))
    return found


async def get_image_attachment_ref(source: Literal["workflow", "upload"], attachment_id: int) -> ImageAttachmentRef | None:
    """One attachment row's facts without its bytes; None when it does not exist. Any mime: the caller names a non-image."""
    table = "workflow_attachments" if source == "workflow" else "user_attachments"
    columns = (
        "workflow_id, parent_attachment_id, active_sibling_id"
        if source == "workflow"
        else "NULL AS workflow_id, NULL AS parent_attachment_id, NULL AS active_sibling_id"
    )
    rows = await select_rows(
        f"SELECT id, message_id, ? AS source, mime_type, {columns} FROM {table} WHERE id = ?",  # nosec B608 -- module literals
        (source, attachment_id),
    )
    return cast(ImageAttachmentRef, dict(rows[0])) if rows else None


async def get_workflow_attachments_for_message(message_id: int) -> list[WorkflowAttachmentRowBase]:
    rows = await select_rows(
        "SELECT id, mime_type, data_b64, filename, created_at, "
        "workflow_id, parent_attachment_id, annotation, seed, generation_metadata, "
        f"consumption_metadata, active_sibling_id, {RECENT_ACCESSES} "
        "FROM workflow_attachments WHERE message_id = ? ORDER BY id",
        (message_id,),
    )
    return [cast(WorkflowAttachmentRowBase, dict(r)) for r in rows]


async def update_message_content(msg_id: int, content: str) -> None:
    """Update the content of an existing message."""
    async with get_db() as db:
        await db.execute("UPDATE messages SET content = ? WHERE id = ?", (content, msg_id))
        await drop_reply_prompt_outdated_by(db, msg_id)
        await db.commit()


async def save_message_edit(original: Mapping[str, Any], content: str, *, expected: str | None = None) -> bool:
    """Replace a message's content as a manual edit does, with every invariant of that edit in the same transaction.

    *content* is final: the caller resolves inline macros first, so what it previewed is what is saved. With *expected* the
    stored content must still be that text (``StaleWrite`` otherwise), and ``False`` means the message is no longer in its chat.
    Nothing is written unless all of it is.
    """
    msg_id, assistant = original["id"], original["role"] == "assistant"
    async with get_db() as db:
        if expected is not None:
            owner = {"conversation_id": original["conversation_id"]}
            if not await check_expected(db, "messages", msg_id, {"content": expected}, owner=owner):
                return False
        else:
            await db.execute("BEGIN IMMEDIATE")
        try:
            await db.execute("UPDATE messages SET content = ? WHERE id = ?", (content, msg_id))
            await drop_reply_prompt_outdated_by(db, msg_id)
            # Editing an unfrozen greeting drops its stashed template -- otherwise the next fetch would re-roll from it and
            # clobber the manual edit.
            if assistant and original["parent_id"] is None:
                await db.execute(
                    "UPDATE messages SET workflow_state = json_remove(COALESCE(workflow_state, '{}'), '$.macros') WHERE id = ?",
                    (msg_id,),
                )
            # Same clobber, one surface over: the on-demand prose rewriter prefers the retained pre-rewriter draft over the
            # saved content, so a rewrite after an edit would quietly restore the pre-edit prose.
            if assistant:
                await db.execute("UPDATE messages SET writer_draft = NULL WHERE id = ?", (msg_id,))
            # An unreviewed world-change proposal derived from this exact text loses its evidence and must be re-evaluated.
            await mark_changesets_stale_on(db, [msg_id])
            await db.commit()
        except BaseException:
            await db.execute("ROLLBACK")
            raise
        return True


async def greeting_rerolls(cid: str, msg_id: int) -> bool:
    """Whether *msg_id* is a greeting that still re-rolls its macros on every fetch: see ``reroll_unfrozen_greetings``."""
    rows = await select_rows(
        "SELECT 1 FROM messages WHERE id = ? AND conversation_id = ? AND parent_id IS NULL "
        "  AND json_extract(workflow_state, '$.macros.template') IS NOT NULL "
        "  AND NOT EXISTS (SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'user')",
        (msg_id, cid, cid),
    )
    return bool(rows)


async def clear_writer_draft(msg_id: int) -> None:
    """Clear a retained draft after a manual edit so on-demand rewriting uses
    the edited content instead of restoring the old source.
    """
    async with get_db() as db:
        await db.execute("UPDATE messages SET writer_draft = NULL WHERE id = ?", (msg_id,))
        await db.commit()


async def get_message_by_id(msg_id: int) -> MessageRow | None:
    """Fetch a single message by its primary key.

    NOTE: unlike get_path_to_leaf(), this does not JSON-decode ``fragment_cooldowns``; it stays the raw string at runtime even
    though ``MessageRow`` types it as the decoded dict. See MessageRow's docstring.
    """
    rows = await select_rows("SELECT * FROM messages WHERE id = ?", (msg_id,))
    return cast(MessageRow, dict(rows[0])) if rows else None


async def get_messages_decisions(cid: str, message_ids: Sequence[int]) -> dict[int, dict]:
    """Decoded decision records of the given messages that belong to *cid*, keyed by id."""
    marks = ",".join("?" * len(message_ids))
    rows = await select_rows(
        f"SELECT id, decision_evaluations FROM messages WHERE conversation_id = ? AND id IN ({marks})",  # nosec B608 -- placeholders only
        (cid, *message_ids),
    )
    return {row["id"]: decision_evaluations_of(dict(row)) for row in rows}


async def set_active_leaf(cid: str, leaf_id: int | None):
    """Update the active_leaf_id for a conversation."""
    async with get_db() as db:
        if leaf_id is not None:
            rows = list(
                await db.execute_fetchall("SELECT id FROM messages WHERE id = ? AND conversation_id = ?", (leaf_id, cid))
            )
            if not rows:
                raise ValueError(f"Message {leaf_id} does not exist in conversation {cid}")
        await db.execute("UPDATE conversations SET active_leaf_id = ? WHERE id = ?", (leaf_id, cid))
        await db.commit()


async def get_deepest_descendant(cid: str, message_id: int) -> int:
    """Return the deepest descendant of message_id (most recently added child chain)."""
    async with get_db() as db:
        current_id = message_id
        while True:
            rows = list(
                await db.execute_fetchall(
                    "SELECT id FROM messages WHERE conversation_id = ? AND parent_id = ? ORDER BY id DESC LIMIT 1",
                    (cid, current_id),
                )
            )
            if not rows:
                break
            current_id = rows[0]["id"]
        return current_id


async def switch_to_branch(cid: str, message_id: int) -> bool:
    """Set active leaf to the deepest descendant of message_id. Returns False if not found."""
    msg = await get_message_by_id(message_id)
    if not msg or msg["conversation_id"] != cid:
        return False
    leaf_id = await get_deepest_descendant(cid, message_id)
    await set_active_leaf(cid, leaf_id)
    return True


async def get_workflow_message_state(message_id: int, workflow_id: str) -> dict | None:
    """Return the workflow's slot on this message, or None if message missing or slot empty."""
    return await get_workflow_slot("messages", "id", message_id, workflow_id)


async def set_workflow_message_state(message_id: int, workflow_id: str, payload: dict | None) -> None:
    """Update one workflow attachment state atomically."""
    await set_workflow_slot("messages", "id", message_id, workflow_id, payload)


async def _sibling_subtree_on(db: aiosqlite.Connection, cid: str, parent_id: int | None) -> list[tuple[int, int]]:
    """``(depth, id)`` of every child of *parent_id* (root messages for None) and their descendants."""
    sibling_cond, sibling_params = ("parent_id = ?", (parent_id,)) if parent_id is not None else ("parent_id IS NULL", ())
    rows = await db.execute_fetchall(
        f"""
        WITH RECURSIVE subtree(id, depth) AS (
            SELECT id, 0 FROM messages WHERE conversation_id = ? AND {sibling_cond}
            UNION ALL
            SELECT m.id, s.depth + 1 FROM messages m
            INNER JOIN subtree s ON m.parent_id = s.id
            WHERE {_SAME_CONVERSATION}
        )
        SELECT id, depth FROM subtree
        """,
        (cid, *sibling_params, cid),
    )
    return [(int(r["depth"]), int(r["id"])) for r in rows]


async def delete_message_with_descendants(cid: str, msg_id: int) -> bool:
    """Delete a message, all its siblings, and all their descendants. Updates active_leaf_id if the active branch is affected."""
    async with get_db() as db:
        rows = list(
            await db.execute_fetchall("SELECT parent_id FROM messages WHERE id = ? AND conversation_id = ?", (msg_id, cid))
        )
        if not rows:
            return False
        parent_id = rows[0]["parent_id"]
        subtree = await _sibling_subtree_on(db, cid, parent_id)
        deleted_ids = {mid for _, mid in subtree}

        if not deleted_ids:
            return False

        # If the active leaf is inside the deleted subtree, find a new active leaf
        # Since all siblings are deleted, the new active leaf will be the parent (or NULL for root)
        conv_rows = list(await db.execute_fetchall("SELECT active_leaf_id FROM conversations WHERE id = ?", (cid,)))
        if conv_rows and conv_rows[0]["active_leaf_id"] in deleted_ids:
            new_leaf = parent_id  # parent_id is None for root messages, which is valid

            await db.execute("UPDATE conversations SET active_leaf_id = ? WHERE id = ?", (new_leaf, cid))

        # Delete deepest levels first so parent cascades find no remaining children.
        # Rows at one depth can share a statement; indexed parent lookups avoid scans.
        for level_ids in _levels_deepest_first(subtree):
            for chunk in _chunked(level_ids, _SQL_PARAM_CHUNK):
                placeholders = ",".join("?" * len(chunk))
                await db.execute(
                    f"DELETE FROM messages WHERE id IN ({placeholders})",  # nosec B608 -- placeholders is only '?' chars, ids are parameterised
                    chunk,
                )

        # Restore director_state to match the new active leaf's turn
        conv_after = list(await db.execute_fetchall("SELECT active_leaf_id FROM conversations WHERE id = ?", (cid,)))
        new_leaf_id = conv_after[0]["active_leaf_id"] if conv_after else None
        if new_leaf_id is not None:
            leaf_row = list(await db.execute_fetchall("SELECT turn_index FROM messages WHERE id = ?", (new_leaf_id,)))
            if leaf_row:
                turn_idx = leaf_row[0]["turn_index"]
                log_row = list(
                    await db.execute_fetchall(
                        "SELECT active_moods_after FROM conversation_logs WHERE conversation_id = ? AND turn_index = ? ORDER BY id DESC LIMIT 1",
                        (cid, turn_idx),
                    )
                )
                restored = json.loads(log_row[0]["active_moods_after"]) if log_row and log_row[0]["active_moods_after"] else []
                await db.execute(
                    "UPDATE director_state SET active_moods = ? WHERE conversation_id = ?", (json.dumps(restored), cid)
                )
        else:
            # No messages left; reset styles
            await db.execute("UPDATE director_state SET active_moods = '[]' WHERE conversation_id = ?", (cid,))

        await db.commit()
        return True


async def get_message_delete_preview(cid: str, msg_id: int) -> dict[str, int] | None:
    """Count the sibling subtrees removed by ``delete_message_with_descendants``."""
    async with get_db() as db:
        rows = list(
            await db.execute_fetchall("SELECT parent_id FROM messages WHERE id = ? AND conversation_id = ?", (msg_id, cid))
        )
        if not rows:
            return None
        parent_id = rows[0]["parent_id"]
        if parent_id is None:
            root_clause = "m.parent_id IS NULL"
            params: tuple[Any, ...] = (cid, cid)
        else:
            root_clause = "m.parent_id = ?"
            params = (cid, parent_id, cid)
        counts = list(
            await db.execute_fetchall(
                f"""
                WITH RECURSIVE subtree(id, role) AS (
                    SELECT m.id, m.role FROM messages m
                    WHERE m.conversation_id = ? AND {root_clause}
                    UNION ALL
                    SELECT m.id, m.role FROM messages m
                    JOIN subtree s ON m.parent_id = s.id
                    WHERE {_SAME_CONVERSATION}
                )
                SELECT COUNT(*) AS message_count,
                       SUM(CASE WHEN role = 'assistant' THEN 1 ELSE 0 END) AS assistant_count
                FROM subtree
                """,
                params,
            )
        )
        row = counts[0]
        return {"message_count": int(row["message_count"]), "assistant_count": int(row["assistant_count"] or 0)}


async def get_message_subtree_ids(cid: str, msg_id: int) -> set[int]:
    """The ids :func:`delete_message_with_descendants` would remove."""
    async with get_db() as db:
        rows = list(
            await db.execute_fetchall("SELECT parent_id FROM messages WHERE id = ? AND conversation_id = ?", (msg_id, cid))
        )
        if not rows:
            return set()
        return {mid for _, mid in await _sibling_subtree_on(db, cid, rows[0]["parent_id"])}
