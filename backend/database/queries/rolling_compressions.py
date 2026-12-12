"""Branch-local recaps. An anchor alone cannot detect edits to an earlier row."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any

from ..connection import immediate_tx, select_rows
from ..models import RollingCompression

History = Sequence[Mapping[str, Any]]


def _source(row: Mapping[str, Any]) -> bytes:
    # The anchor FK identifies the branch. Surrogate message and member ids change on backup import.
    return json.dumps([row["role"], row.get("content")], ensure_ascii=False).encode()


async def get_rolling_compression(cid: str, history: History) -> RollingCompression | None:
    """Find the deepest matching checkpoint on this exact path, including when regenerating an older turn."""
    rows = await select_rows(
        "SELECT message_id, covered, source_hash, summary FROM rolling_compressions WHERE conversation_id = ? AND covered <= ?",
        # Rewinding to the anchor should still leave the newest exchange in the prompt.
        (cid, len(history) - 2),
    )
    candidates = {r["message_id"]: r for r in rows if history[r["covered"] - 1].get("id") == r["message_id"]}
    if not candidates:
        return None
    digest = hashlib.sha256()
    latest = None
    for row in history:
        digest.update(_source(row))
        candidate = candidates.pop(row["id"], None)
        if candidate and candidate["source_hash"] == digest.hexdigest():
            latest = RollingCompression(**candidate)
        if not candidates:
            break
    return latest


async def save_rolling_compression(cid: str, history: History, summary: str) -> RollingCompression:
    # Hashing the concatenation equals the running digest get_rolling_compression() compares against.
    source_hash = hashlib.sha256(b"".join(map(_source, history))).hexdigest()
    result = RollingCompression(message_id=history[-1]["id"], covered=len(history), source_hash=source_hash, summary=summary)
    async with immediate_tx() as db:
        await db.execute(
            "INSERT INTO rolling_compressions (conversation_id, message_id, covered, source_hash, summary) "
            "VALUES (:cid, :message_id, :covered, :source_hash, :summary) "
            "ON CONFLICT(conversation_id, message_id) DO UPDATE SET covered=excluded.covered, source_hash=excluded.source_hash, summary=excluded.summary",
            {"cid": cid, **result},
        )
    return result


async def copy_rolling_compressions(source_cid: str, new_cid: str, id_map: Mapping[int, int]) -> None:
    """Carry checkpoints anchored on copied rows. A linear copy from the root keeps each anchor's depth and digest."""
    async with immediate_tx() as db:
        rows = await db.execute_fetchall(
            "SELECT message_id, covered, source_hash, summary FROM rolling_compressions WHERE conversation_id = ?",
            (source_cid,),
        )
        await db.executemany(
            "INSERT INTO rolling_compressions (conversation_id, message_id, covered, source_hash, summary) VALUES (?, ?, ?, ?, ?)",
            [
                (new_cid, id_map[r["message_id"]], r["covered"], r["source_hash"], r["summary"])
                for r in rows
                if r["message_id"] in id_map
            ],
        )


async def configure_rolling_compression(
    cid: str, threshold: int | None, current: RollingCompression | None, text: str | None
) -> None:
    async with immediate_tx() as db:
        if current and text != current["summary"]:
            # Recaps further along this branch may have incorporated the old wording.
            await db.execute(
                """WITH RECURSIVE later(id) AS (
                     SELECT id FROM messages WHERE parent_id = ?
                     UNION ALL SELECT m.id FROM messages m JOIN later ON m.parent_id = later.id
                   ) DELETE FROM rolling_compressions WHERE conversation_id = ? AND message_id IN later""",
                (current["message_id"], cid),
            )
            await db.execute(
                "UPDATE rolling_compressions SET summary = ? WHERE conversation_id = ? AND message_id = ?",
                (text, cid, current["message_id"]),
            )
        await db.execute("UPDATE conversations SET compression_threshold = ? WHERE id = ?", (threshold, cid))
        await db.execute("DELETE FROM reply_prompts WHERE conversation_id = ?", (cid,))
