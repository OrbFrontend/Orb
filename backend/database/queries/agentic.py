"""What the user allowed agentic fragments to do on this machine, and what their runs found. A grant is a profile's and names one
definition by its digest; a run is a chat's and belongs to the message it was about."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import cast

import aiosqlite

from ...core import AGENTIC_FINISHED, answer_text, definition_digest, parse_agentic_fragment
from ..connection import get_db, immediate_tx, select_rows
from ..models import AgenticRunRow
from .active_profile import get_active_profile_id
from .interactive_fragments import decoded_fragment


async def get_agentic_grants(profile_id: str | None = None) -> dict[str, str]:
    """The digest each of the profile's fragments was allowed to run as, by fragment id."""
    profile_id = profile_id or await get_active_profile_id()
    rows = await select_rows(
        "SELECT fragment_id, definition_digest FROM agentic_grants WHERE owner_kind = 'profile' AND owner_id = ?",
        (profile_id,),
    )
    return {row["fragment_id"]: row["definition_digest"] for row in rows}


async def grant_agentic_fragment(fid: str, digest: str, profile_id: str | None = None) -> bool:
    """Record the user's permission for fragment *fid* to run as the definition they were shown, named by its *digest*.

    ``False``, with nothing recorded, when that is not its definition now. No other write grants: a saved, imported or switched on
    fragment waits for this.
    """
    profile_id = profile_id or await get_active_profile_id()
    async with immediate_tx() as db:
        rows = list(
            await db.execute_fetchall("SELECT * FROM interactive_fragments WHERE profile_id = ? AND id = ?", (profile_id, fid))
        )
        fragment = parse_agentic_fragment(decoded_fragment(rows[0])) if rows else None
        if fragment is None or definition_digest(fragment) != digest:
            return False
        await db.execute(
            "INSERT INTO agentic_grants (owner_kind, owner_id, fragment_id, definition_digest, granted_at) "
            "VALUES ('profile', ?, ?, ?, ?) ON CONFLICT(owner_kind, owner_id, fragment_id) "
            "DO UPDATE SET definition_digest = excluded.definition_digest, granted_at = excluded.granted_at",
            (profile_id, fid, digest, datetime.now(UTC).isoformat()),
        )
        return True


async def drop_agentic_grants(db: aiosqlite.Connection, profile_id: str) -> None:
    """Forget every grant of a profile whose fragments are going, inside the caller's transaction."""
    await db.execute("DELETE FROM agentic_grants WHERE owner_kind = 'profile' AND owner_id = ?", (profile_id,))


_RUN_COLUMNS = (
    "id",
    "conversation_id",
    "fragment_key",
    "anchor_message_id",
    "input_digest",
    "status",
    "answer",
    "sources",
    "trace",
    "created_at",
    "finished_at",
)


def _decoded_run(row: sqlite3.Row) -> AgenticRunRow:
    return cast(
        AgenticRunRow, {**{key: row[key] for key in _RUN_COLUMNS}, **{k: json.loads(row[k]) for k in ("sources", "trace")}}
    )


async def save_agentic_run(run: AgenticRunRow) -> None:
    async with get_db() as db:
        values = [json.dumps(run[key], ensure_ascii=False) if key in ("sources", "trace") else run[key] for key in _RUN_COLUMNS]
        await db.execute(
            f"INSERT INTO agentic_runs ({', '.join(_RUN_COLUMNS)}) "  # nosec B608 -- module literal
            f"VALUES ({', '.join('?' * len(_RUN_COLUMNS))})",
            values,
        )
        await db.commit()


async def find_agentic_run(cid: str, fragment_key: str, anchor_message_id: int, input_digest: str) -> AgenticRunRow | None:
    """The newest run about that message that was asked the same and searched to its end."""
    rows = await select_rows(
        "SELECT * FROM agentic_runs WHERE conversation_id = ? AND fragment_key = ? AND anchor_message_id = ? AND input_digest = ? "
        "AND status IN (SELECT value FROM json_each(?)) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (cid, fragment_key, anchor_message_id, input_digest, json.dumps(AGENTIC_FINISHED)),
    )
    return _decoded_run(rows[0]) if rows else None


async def get_finished_agentic_runs(
    cid: str, fragment_key: str, message_ids: Sequence[int], *, statuses: Collection[str] = AGENTIC_FINISHED, limit: int
) -> list[AgenticRunRow]:
    """The fragment's last finished runs about *message_ids*, latest message first, one a message: its newest, and only if that one
    has one of *statuses*."""
    rows = await select_rows(
        """SELECT * FROM (
               SELECT *, ROW_NUMBER() OVER (PARTITION BY anchor_message_id ORDER BY created_at DESC, rowid DESC) AS nth
               FROM agentic_runs WHERE conversation_id = ?1 AND fragment_key = ?2
               AND anchor_message_id IN (SELECT value FROM json_each(?3)) AND status IN (SELECT value FROM json_each(?4))
           ) WHERE nth = 1 AND status IN (SELECT value FROM json_each(?5)) ORDER BY anchor_message_id DESC LIMIT ?6""",
        (cid, fragment_key, json.dumps(list(message_ids)), json.dumps(AGENTIC_FINISHED), json.dumps(list(statuses)), limit),
    )
    return [_decoded_run(row) for row in rows]


async def get_answer_texts(runs: Collection[tuple[str, str]]) -> dict[tuple[str, str], str]:
    """Each run's Answer as the prompts carried it, by ``(conversation id, run id)``; a run without one has no entry."""
    if not runs:
        return {}
    rows = await select_rows(
        "SELECT conversation_id, id, answer, sources FROM agentic_runs WHERE answer != '' "
        "AND conversation_id IN (SELECT value FROM json_each(?)) AND id IN (SELECT value FROM json_each(?))",
        (json.dumps(sorted({cid for cid, _ in runs})), json.dumps(sorted({run_id for _, run_id in runs}))),
    )
    return {(row["conversation_id"], row["id"]): answer_text(row["answer"], json.loads(row["sources"])) for row in rows}


async def copy_agentic_runs(db: aiosqlite.Connection, source_cid: str, target_cid: str, id_map: Mapping[int, int]) -> None:
    """Copy the runs about the copied messages, inside the caller's transaction. They keep their ids, which the copied logs name."""
    columns = ", ".join(key for key in _RUN_COLUMNS if key not in ("conversation_id", "anchor_message_id"))
    await db.executemany(
        f"INSERT INTO agentic_runs (conversation_id, anchor_message_id, {columns}) "  # nosec B608 -- module literal
        f"SELECT ?, ?, {columns} FROM agentic_runs WHERE conversation_id = ? AND anchor_message_id = ? ORDER BY rowid",
        [(target_cid, new, source_cid, old) for old, new in id_map.items()],
    )
