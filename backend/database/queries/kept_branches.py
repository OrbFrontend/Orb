"""Many chats' kept branches at once, each up to one message, for the readers that search across chats."""

from __future__ import annotations

import json
from collections.abc import Mapping, Sequence

from ..connection import select_rows
from ..models import KeptMessageRow

# The branches as (cid, id, depth), each from the message its chat is read up to (depth 0) back to its first. The chat check is
# kept off the index, as in queries/messages.py, so every step is one seek on the parent.
_BRANCHES = """
    WITH RECURSIVE ends(cid, leaf) AS (SELECT key, value FROM json_each(?)),
    branch(cid, id, parent_id, depth) AS (
        SELECT m.conversation_id, m.id, m.parent_id, 0 FROM ends JOIN messages m ON m.id = ends.leaf
        WHERE +m.conversation_id = ends.cid
        UNION ALL
        SELECT b.cid, m.id, m.parent_id, b.depth + 1 FROM branch b JOIN messages m ON m.id = b.parent_id
        WHERE +m.conversation_id = b.cid
    )
"""


async def get_branch_ends(card_ids: Sequence[str] | None = None) -> dict[str, int]:
    """The last message on each chat's kept branch, by chat; with *card_ids*, only the chats, groups included, where one of
    these characters is or was in the cast. A chat without messages is left out."""
    sql = "SELECT c.id, c.active_leaf_id FROM conversations c WHERE c.active_leaf_id IS NOT NULL"
    if card_ids is None:
        rows = await select_rows(sql)
    else:
        rows = await select_rows(
            f"""{sql} AND (
                c.character_card_id IN (SELECT value FROM json_each(?1))
                OR c.id IN (SELECT g.conversation_id FROM group_members g
                            WHERE g.character_card_id IN (SELECT value FROM json_each(?1)))
            )""",
            (json.dumps(list(card_ids)),),
        )
    return {row["id"]: row["active_leaf_id"] for row in rows}


async def get_kept_message_ids(message_ids: Sequence[int]) -> set[int]:
    """Those of *message_ids* that are on the kept branch of their chat as it is now."""
    wanted = json.dumps(list(message_ids))
    chats = await select_rows(
        "SELECT DISTINCT c.id, c.active_leaf_id FROM messages m JOIN conversations c ON c.id = m.conversation_id "
        "WHERE m.id IN (SELECT value FROM json_each(?)) AND c.active_leaf_id IS NOT NULL",
        (wanted,),
    )
    rows = await select_rows(
        f"{_BRANCHES} SELECT id FROM branch WHERE id IN (SELECT value FROM json_each(?))",  # nosec B608 -- fixed text
        (json.dumps({row["id"]: row["active_leaf_id"] for row in chats}), wanted),
    )
    return {row["id"] for row in rows}


async def get_branch_personas(ends: Mapping[str, int]) -> dict[str, list[tuple[int | None, str]]]:
    """The personas, by id and name, the user wrote as on each of the branches that end at *ends*; a branch that records none
    has no entry."""
    rows = await select_rows(
        f"""{_BRANCHES}
        SELECT DISTINCT b.cid, m.persona_id, m.persona_name FROM branch b JOIN messages m ON m.id = b.id
        WHERE m.role = 'user' AND (m.persona_id IS NOT NULL OR COALESCE(m.persona_name, '') != '')""",  # nosec B608 -- fixed text
        (json.dumps(dict(ends)),),
    )
    found: dict[str, list[tuple[int | None, str]]] = {}
    for row in rows:
        found.setdefault(row["cid"], []).append((row["persona_id"], row["persona_name"] or ""))
    return found


async def get_branch_messages(ends: Mapping[str, int]) -> Sequence[KeptMessageRow]:
    """Every message of the branches that end at *ends*, with its text as it is now, in no order: sorting the texts in SQLite could
    spill them to its temporary files."""
    rows = await select_rows(
        f"""{_BRANCHES}
        SELECT m.id, b.cid AS conversation_id, b.depth, m.role, m.content, m.created_at, m.persona_name, m.speaker_member_id
        FROM branch b JOIN messages m ON m.id = b.id""",  # nosec B608 -- fixed text
        (json.dumps(dict(ends)),),
    )
    # Left as rows, which read by key: a whole library's worth is not worth copying on the event loop.
    return rows  # type: ignore[return-value]
