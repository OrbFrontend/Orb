from __future__ import annotations

import json
import sqlite3
from collections.abc import Sequence
from datetime import UTC, datetime
from typing import cast

import aiosqlite

from ...core import fill_answers, marked_answers
from ..connection import get_db, select_rows
from ..models import ConversationLogRow, GenerationTimingRow
from .agentic import get_answer_texts


async def add_conversation_log(
    cid: str,
    turn_index: int,
    tool_calls: list,
    styles_after: list,
    injection: str,
    latency_ms: int,
    message_id: int | None = None,
    reasoning_director: str = "",
    reasoning_writer: str = "",
    reasoning_editor: str = "",
    feedback: dict | None = None,
    state_report: dict | None = None,
    injection_without_moods: str | None = None,
    latency_breakdown: list[GenerationTimingRow] | None = None,
    models: dict[str, str] | None = None,
    agentic_report: dict | None = None,
):
    async with get_db() as db:
        now = datetime.now(UTC).isoformat()
        await db.execute(
            "INSERT INTO conversation_logs (conversation_id, turn_index, tool_calls, active_moods_after, injection_block, injection_block_without_moods, agent_latency_ms, created_at, message_id, reasoning_director, reasoning_writer, reasoning_editor, feedback, state_report, latency_breakdown, models, agentic_report) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)",
            (
                cid,
                turn_index,
                json.dumps(tool_calls),
                json.dumps(styles_after),
                injection,
                injection_without_moods,
                latency_ms,
                now,
                message_id,
                reasoning_director,
                reasoning_writer,
                reasoning_editor,
                json.dumps(feedback or {}),
                json.dumps(state_report or {}, ensure_ascii=False),
                json.dumps(latency_breakdown or [], ensure_ascii=False),
                json.dumps(models or {}, ensure_ascii=False),
                json.dumps(agentic_report or {}, ensure_ascii=False),
            ),
        )
        await db.commit()


async def get_moods_before_turn(cid: str, turn_index: int) -> list[str]:
    """Return active_moods_after from the most recent log entry before turn_index."""
    rows = await select_rows(
        "SELECT active_moods_after FROM conversation_logs WHERE conversation_id = ? AND turn_index < ? ORDER BY turn_index DESC LIMIT 1",
        (cid, turn_index),
    )
    if rows and rows[0]["active_moods_after"]:
        return json.loads(rows[0]["active_moods_after"])
    return []


def _decoded_log(row: sqlite3.Row) -> dict:
    """Decode log JSON columns and attach the reply's decision records if present."""
    d = dict(row)
    d["tool_calls"] = json.loads(d["tool_calls"]) if d["tool_calls"] else []
    d["active_moods_after"] = json.loads(d["active_moods_after"]) if d["active_moods_after"] else []
    d["feedback"] = json.loads(d["feedback"]) if d.get("feedback") else {}
    try:
        report = json.loads(d["state_report"]) if d.get("state_report") else {}
    except ValueError:
        report = {}
    d["state_report"] = report if isinstance(report, dict) else {}
    try:
        agentic = json.loads(d["agentic_report"]) if d.get("agentic_report") else {}
    except ValueError:
        agentic = {}
    d["agentic_report"] = agentic if isinstance(agentic, dict) else {}
    try:
        timings = json.loads(d["latency_breakdown"]) if d.get("latency_breakdown") else []
    except ValueError:
        timings = []
    d["latency_breakdown"] = timings if isinstance(timings, list) else []
    try:
        models = json.loads(d["models"]) if d.get("models") else {}
    except ValueError:
        models = {}
    d["models"] = models if isinstance(models, dict) else {}
    raw_decisions = d.pop("message_decision_evaluations", None)
    try:
        decoded = json.loads(raw_decisions) if raw_decisions else {}
    except ValueError:
        decoded = {}
    d["decision_evaluations"] = decoded if isinstance(decoded, dict) else {}
    return d


_INJECTIONS = ("injection_block", "injection_block_without_moods")


async def _logs(rows: Sequence[sqlite3.Row]) -> list[ConversationLogRow]:
    """*rows* decoded, with the Answers their injection blocks leave out put back from this machine's agentic runs."""
    logs = [_decoded_log(row) for row in rows]
    marked = {(log["conversation_id"], run_id) for log in logs for key in _INJECTIONS for run_id in marked_answers(log[key])}
    if marked:
        texts = await get_answer_texts(marked)
        for log in logs:
            answers = {run_id: text for (cid, run_id), text in texts.items() if cid == log["conversation_id"]}
            log.update({key: fill_answers(log[key], answers) for key in _INJECTIONS if log[key]})
    return [cast(ConversationLogRow, log) for log in logs]


#: The log projection plus the reply's decision records. Spelled once so both
#: readers below attach them identically.
_LOG_SELECT = (
    "SELECT l.*, m.decision_evaluations AS message_decision_evaluations "
    "FROM conversation_logs l LEFT JOIN messages m ON m.id = l.message_id"
)


async def get_conversation_logs(cid: str) -> list[ConversationLogRow]:
    rows = await select_rows(
        f"{_LOG_SELECT} WHERE l.conversation_id = ? ORDER BY l.turn_index ASC",  # nosec B608 -- module literal
        (cid,),
    )
    return await _logs(rows)


async def get_director_log_for_message(message_id: int) -> ConversationLogRow | None:
    rows = await select_rows(
        f"{_LOG_SELECT} WHERE l.message_id = ? ORDER BY l.id DESC LIMIT 1",  # nosec B608 -- module literal
        (message_id,),
    )
    if not rows:
        return None
    [log] = await _logs(rows)
    return log


async def get_director_logs_for_messages(message_ids: Sequence[int]) -> dict[int, ConversationLogRow]:
    """The newest log of each message, keyed by message id; messages without one are absent."""
    marks = ",".join("?" * len(message_ids))
    rows = await select_rows(
        f"{_LOG_SELECT} WHERE l.id IN (SELECT MAX(id) FROM conversation_logs "  # nosec B608 -- module literal, placeholders only
        f"WHERE message_id IN ({marks}) GROUP BY message_id)",
        list(message_ids),
    )
    return {row["message_id"]: log for row, log in zip(rows, await _logs(rows), strict=True)}


# Blank diagnostic payloads without deleting log rows: active_moods_after is needed for mood continuity and branch restoration.
# UTC ISO-8601 cutoff strings sort chronologically; None disables the age limit.

# A whitelist, deliberately: every column *not* named here is wiped, so a column added to the table later is reclaimed by
# default instead of quietly growing forever. Adding one here is the explicit act, not leaving one out.
LOG_KEEP_COLUMNS = frozenset(
    {
        "id",
        "conversation_id",
        "turn_index",
        "created_at",
        "message_id",
        "active_moods_after",  # mood continuity -- the reason the row survives at all
        "agent_latency_ms",  # /api/stats averages it, and an int has nothing to reclaim
        "models",  # two short names, shown by the reply's info popover
    }
)


async def _wipeable(db: aiosqlite.Connection) -> list[tuple[str, str, int]]:
    """``(column, blank_sql, blank_len)`` for every non-whitelisted column.

    NOT NULL columns reset to their schema default rather than NULL; readers already treat both as "nothing here"
    (``json.loads(x) if x else {}``). ``blank_len`` is what survives the wipe, so the size estimate counts only what is actually
    reclaimable and a second run correctly finds nothing.
    """
    rows = list(await db.execute_fetchall("PRAGMA table_info(conversation_logs)"))
    out = []
    for r in rows:
        if r["name"] in LOG_KEEP_COLUMNS:
            continue
        blank = (r["dflt_value"] or "''") if r["notnull"] else "NULL"
        out.append((r["name"], blank, 0 if blank == "NULL" else len(blank.strip("'"))))
    return out


def _reclaimable(cols: list[tuple[str, str, int]]) -> str:
    return " + ".join(f"MAX(COALESCE(length({c}), 0) - {keep}, 0)" for c, _, keep in cols)


# An agentic run's trace is a log as well. Its Answer and digest stay: later turns go on from them.
_OLD_TRACES = "trace != '{}' AND (? IS NULL OR created_at < ?)"


async def logs_size_before(cutoff: str | None) -> tuple[int, int]:
    """``(rows, approx_bytes)`` that :func:`wipe_logs_older_than` would reclaim."""
    async with get_db() as db:
        total = _reclaimable(await _wipeable(db))
        sql = f"SELECT COUNT(*) AS n, COALESCE(SUM({total}), 0) AS b FROM conversation_logs WHERE ({total}) > 0"
        params: tuple[str, ...] = ()
        if cutoff is not None:
            sql += " AND created_at < ?"
            params = (cutoff,)
        logs = list(await db.execute_fetchall(sql, params))
        runs = list(
            await db.execute_fetchall(
                f"SELECT COUNT(*) AS n, COALESCE(SUM(length(trace) - 2), 0) AS b FROM agentic_runs WHERE {_OLD_TRACES}",  # nosec B608 -- module literal
                (cutoff, cutoff),
            )
        )
    return int(logs[0]["n"]) + int(runs[0]["n"]), int(logs[0]["b"]) + int(runs[0]["b"])


async def wipe_logs_older_than(cutoff: str | None) -> int:
    """Blank the payload of Agent logs older than ``cutoff`` (None = all).

    Returns rows touched. Already-blank rows are excluded so the count matches
    what the preview promised and a repeat run is a no-op.
    """
    async with get_db() as db:
        cols = await _wipeable(db)
        sets = ", ".join(f"{c} = {blank}" for c, blank, _ in cols)
        sql = f"UPDATE conversation_logs SET {sets} WHERE ({_reclaimable(cols)}) > 0"
        params: tuple[str, ...] = ()
        if cutoff is not None:
            sql += " AND created_at < ?"
            params = (cutoff,)
        cur = await db.execute(sql, params)
        runs = await db.execute(f"UPDATE agentic_runs SET trace = '{{}}' WHERE {_OLD_TRACES}", (cutoff, cutoff))  # nosec B608 -- module literal
        await db.commit()
        return max(cur.rowcount, 0) + max(runs.rowcount, 0)
