"""What the runs of agentic fragments found, and the changes they proposed. A run is a chat's and belongs to the message it was
about, and so do its proposals."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Collection, Mapping, Sequence
from datetime import UTC, datetime
from typing import Any, cast

import aiosqlite

from ...core import AGENTIC_FINISHED, answer_text, text_hash
from ..connection import get_db, select_rows
from ..models import AgenticProposalRow, AgenticRunRow
from .kept_branches import get_kept_message_ids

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
_PROPOSAL_COLUMNS = (
    "id",
    "conversation_id",
    "message_id",
    "run_id",
    "fragment_label",
    "kind",
    "action",
    "target",
    "label",
    "field",
    "before",
    "after",
    "options",
    "status",
    "created_at",
    "decided_at",
)
_PROPOSAL_JSON = ("target", "before", "after", "options")


def _decoded_run(row: sqlite3.Row) -> AgenticRunRow:
    return cast(
        AgenticRunRow, {**{key: row[key] for key in _RUN_COLUMNS}, **{k: json.loads(row[k]) for k in ("sources", "trace")}}
    )


async def _insert_run(db: aiosqlite.Connection, run: AgenticRunRow) -> None:
    values = [json.dumps(run[key], ensure_ascii=False) if key in ("sources", "trace") else run[key] for key in _RUN_COLUMNS]
    await db.execute(
        f"INSERT INTO agentic_runs ({', '.join(_RUN_COLUMNS)}) "  # nosec B608 -- module literal
        f"VALUES ({', '.join('?' * len(_RUN_COLUMNS))})",
        values,
    )


async def save_agentic_run(
    run: AgenticRunRow, proposals: Sequence[AgenticProposalRow] = (), superseded: Collection[str] = ()
) -> None:
    """Save *run* with the *proposals* it made, which take the place of the pending ones in *superseded*."""
    async with get_db() as db:
        await _insert_run(db, run)
        await db.executemany(
            f"INSERT INTO agentic_proposals ({', '.join(_PROPOSAL_COLUMNS)}) "  # nosec B608 -- module literal
            f"VALUES ({', '.join('?' * len(_PROPOSAL_COLUMNS))})",
            [
                [json.dumps(row[key], ensure_ascii=False) if key in _PROPOSAL_JSON else row[key] for key in _PROPOSAL_COLUMNS]
                for row in proposals
            ],
        )
        await db.execute(
            "UPDATE agentic_proposals SET status = 'superseded', decided_at = ? "
            "WHERE status = 'pending' AND id IN (SELECT value FROM json_each(?))",
            (run["finished_at"], json.dumps(sorted(superseded))),
        )
        await db.commit()


async def _proposals(where: str, *values: object) -> list[AgenticProposalRow]:
    rows = await select_rows(
        f"SELECT * FROM agentic_proposals WHERE {where} ORDER BY rowid",  # nosec B608 -- callers pass literals
        values,
    )
    return [
        cast(
            AgenticProposalRow,
            {**{key: row[key] for key in _PROPOSAL_COLUMNS}, **{k: json.loads(row[k]) for k in _PROPOSAL_JSON}},
        )
        for row in rows
    ]


async def get_agentic_proposal(proposal_id: str) -> AgenticProposalRow | None:
    return next(iter(await _proposals("id = ?", proposal_id)), None)


async def get_agentic_proposals(message_ids: Collection[int], statuses: Collection[str]) -> list[AgenticProposalRow]:
    """The proposals about the replies *message_ids* that stand at one of *statuses*, oldest first."""
    if not message_ids:
        return []
    return await _proposals(
        "message_id IN (SELECT value FROM json_each(?)) AND status IN (SELECT value FROM json_each(?))",
        json.dumps(sorted(message_ids)),
        json.dumps(sorted(statuses)),
    )


async def get_run_proposals(cid: str, run_ids: Collection[str]) -> dict[str, list[AgenticProposalRow]]:
    """Everything the chat's runs *run_ids* proposed, by run id."""
    found: dict[str, list[AgenticProposalRow]] = {}
    if run_ids:
        wanted = "conversation_id = ? AND run_id IN (SELECT value FROM json_each(?))"
        for row in await _proposals(wanted, cid, json.dumps(sorted(run_ids))):
            found.setdefault(row["run_id"], []).append(row)
    return found


async def decide_agentic_proposal(proposal_id: str, status: str) -> None:
    """Record what the user decided; back at ``pending``, an applied change was undone."""
    decided = None if status == "pending" else datetime.now(UTC).isoformat()
    async with get_db() as db:
        await db.execute("UPDATE agentic_proposals SET status = ?, decided_at = ? WHERE id = ?", (status, decided, proposal_id))
        await db.commit()


async def revise_agentic_proposal(proposal_id: str, after: str | list[str]) -> None:
    async with get_db() as db:
        await db.execute(
            "UPDATE agentic_proposals SET after = ? WHERE id = ?", (json.dumps(after, ensure_ascii=False), proposal_id)
        )
        await db.commit()


async def _still_true(runs: Sequence[AgenticRunRow]) -> list[AgenticRunRow]:
    """Those of *runs* whose every source message still has the text they were drawn from and, in another chat, is still on the
    branch that chat keeps. What is true of this chat's own sources follows from the messages a run is asked about."""
    named = [(run, source) for run in runs for source in run["sources"] if source["kind"] == "message"]
    if not named:
        return list(runs)
    rows = await select_rows(
        "SELECT id, content FROM messages WHERE id IN (SELECT value FROM json_each(?))",
        (json.dumps(list({source["message_id"] for _, source in named})),),
    )
    texts = {row["id"]: text_hash(row["content"]) for row in rows}
    others = {source["message_id"] for run, source in named if source["conversation_id"] != run["conversation_id"]}
    dropped = others - await get_kept_message_ids(list(others)) if others else set()

    def stands(source: Mapping[str, Any]) -> bool:
        mid = source.get("message_id")
        return source["kind"] != "message" or (mid not in dropped and texts.get(mid) == source["text_hash"])

    return [run for run in runs if all(map(stands, run["sources"]))]


async def find_agentic_run(cid: str, fragment_key: str, anchor_message_id: int, input_digest: str) -> AgenticRunRow | None:
    """The newest run about that message that was asked the same and searched to its end, unless what it found was edited,
    deleted or left behind by a branch switch since."""
    rows = await select_rows(
        "SELECT * FROM agentic_runs WHERE conversation_id = ? AND fragment_key = ? AND anchor_message_id = ? AND input_digest = ? "
        "AND status IN (SELECT value FROM json_each(?)) ORDER BY created_at DESC, rowid DESC LIMIT 1",
        (cid, fragment_key, anchor_message_id, input_digest, json.dumps(AGENTIC_FINISHED)),
    )
    return next(iter(await _still_true([_decoded_run(row) for row in rows])), None)


async def get_agentic_answers(cid: str, fragment_key: str, message_ids: Sequence[int], *, limit: int) -> list[AgenticRunRow]:
    """What the fragment last handed over about *message_ids*, latest message first: each message's newest finished run, where that
    one found something and its sources still stand."""
    rows = await select_rows(
        """SELECT * FROM (
               SELECT *, ROW_NUMBER() OVER (PARTITION BY anchor_message_id ORDER BY created_at DESC, rowid DESC) AS nth
               FROM agentic_runs WHERE conversation_id = ?1 AND fragment_key = ?2
               AND anchor_message_id IN (SELECT value FROM json_each(?3)) AND status IN (SELECT value FROM json_each(?4))
           ) WHERE nth = 1 AND status = 'found' ORDER BY anchor_message_id DESC LIMIT ?5""",
        (cid, fragment_key, json.dumps(list(message_ids)), json.dumps(AGENTIC_FINISHED), limit),
    )
    return await _still_true([_decoded_run(row) for row in rows])


async def get_agentic_runs(cid: str, run_ids: Collection[str]) -> dict[str, AgenticRunRow]:
    """The chat's runs among *run_ids*, by id."""
    if not run_ids:
        return {}
    rows = await select_rows(
        "SELECT * FROM agentic_runs WHERE conversation_id = ? AND id IN (SELECT value FROM json_each(?))",
        (cid, json.dumps(sorted(run_ids))),
    )
    return {row["id"]: _decoded_run(row) for row in rows}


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
    """Copy the runs about the copied messages, inside the caller's transaction. They keep their ids, which the copied logs name,
    and what they found in this chat is named by its copy."""

    def copied(source: Mapping[str, Any]) -> dict[str, Any]:
        if source.get("conversation_id") != source_cid or source["message_id"] not in id_map:
            return dict(source)
        return {**source, "conversation_id": target_cid, "message_id": id_map[source["message_id"]]}

    rows = await db.execute_fetchall(
        "SELECT * FROM agentic_runs WHERE conversation_id = ? AND anchor_message_id IN (SELECT value FROM json_each(?)) "
        "ORDER BY rowid",
        (source_cid, json.dumps(list(id_map))),
    )
    for run in map(_decoded_run, rows):
        sources = [copied(source) for source in run["sources"]]
        await _insert_run(
            db,
            {**run, "conversation_id": target_cid, "anchor_message_id": id_map[run["anchor_message_id"]], "sources": sources},
        )
