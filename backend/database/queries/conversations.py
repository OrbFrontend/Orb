from __future__ import annotations

import json
import uuid
from datetime import UTC, datetime
from typing import cast

from ..connection import build_set_clause, get_db, get_workflow_slot, immediate_tx, select_rows, set_workflow_slot
from ..models import ConversationListRow, ConversationRow
from .group_members import create_group_conversation, get_group_members

_GROUP_ONLY_LIST_FIELDS = ("character_scenario", "post_history_instructions")


async def list_conversations() -> list[ConversationListRow]:
    rows = await select_rows(
        """
            WITH RECURSIVE active_path(conv_id, id, parent_id) AS (
                SELECT c.id, m.id, m.parent_id
                FROM conversations c
                JOIN messages m INDEXED BY idx_messages_lineage ON m.id = c.active_leaf_id
                UNION ALL
                SELECT ap.conv_id, m.id, m.parent_id
                FROM active_path ap
                JOIN messages m INDEXED BY idx_messages_lineage ON m.id = ap.parent_id
            ),
            active_counts(conv_id, cnt) AS (
                SELECT conv_id, COUNT(*) FROM active_path GROUP BY conv_id
            )
            SELECT c.*,
                   -- A preview, not the message: the history list shows its
                   -- first 80 characters, and whole replies were most of this
                   -- response's bytes. max(id) resolves from the conversation
                   -- index alone, where ORDER BY id LIMIT 1 sorted every
                   -- message in the chat.
                   (SELECT substr(m.content, 1, 80) FROM messages m
                    WHERE m.id = (SELECT max(id) FROM messages
                                  WHERE conversation_id = c.id)) AS last_message_preview,
                   COALESCE((SELECT json_group_array(gm.character_card_id)
                             FROM group_members gm
                             WHERE gm.conversation_id = c.id AND gm.active = 1
                               AND gm.character_card_id IS NOT NULL), '[]') AS group_card_ids,
                   COALESCE((SELECT json_group_array(display_name)
                             FROM (
                                 SELECT gm.display_name
                                 FROM group_members gm
                                 WHERE gm.conversation_id = c.id AND gm.active = 1
                                 ORDER BY gm.sort_order, gm.id
                             )), '[]') AS group_member_names,
                   COALESCE(ac.cnt, 0) AS message_count
            FROM conversations c
            LEFT JOIN active_counts ac ON ac.conv_id = c.id
            ORDER BY max(COALESCE(c.last_accessed_at, ''), COALESCE(c.updated_at, ''), c.created_at) DESC
        """
    )
    out: list[ConversationListRow] = []
    for row in rows:
        item = dict(row)
        if item.get("kind") != "group":
            # Only the group settings dialog reads these from the list; a solo chat's copy is card text nothing here shows.
            for key in _GROUP_ONLY_LIST_FIELDS:
                item.pop(key, None)
        item["group_card_ids"] = json.loads(item.get("group_card_ids") or "[]")
        item["group_member_names"] = json.loads(item.get("group_member_names") or "[]")
        out.append(cast(ConversationListRow, item))
    return out


def group_root_of(conv: ConversationRow) -> str:
    """The id of the group family *conv* belongs to.

    A root stores NULL and is its own family key, so every read of the column goes through here rather than repeating the
    fallback. Meaningless for solo conversations, which have no family; callers gate on ``kind`` first.
    """
    return str(conv.get("group_root_id") or conv["id"])


async def get_conversation(cid: str) -> ConversationRow | None:
    rows = await select_rows("SELECT * FROM conversations WHERE id = ?", (cid,))
    return cast(ConversationRow, dict(rows[0])) if rows else None


async def card_chat_titles(card_id: str) -> list[str]:
    """The titles of every solo chat started from the card *card_id*."""
    rows = await select_rows("SELECT title FROM conversations WHERE character_card_id = ? AND kind = 'solo'", (card_id,))
    return [str(row["title"]) for row in rows]


async def sibling_chat_titles(conv: ConversationRow) -> list[str]:
    """The titles of the chats *conv* is one of: its group's family, or the solo chats of its card (none without one)."""
    if conv.get("kind", "solo") == "group":
        root = group_root_of(conv)
        rows = await select_rows("SELECT title FROM conversations WHERE id = ? OR group_root_id = ?", (root, root))
        return [str(row["title"]) for row in rows]
    card_id = conv.get("character_card_id")
    return await card_chat_titles(str(card_id)) if card_id else []


async def create_conversation(
    cid: str,
    title: str,
    char_name: str,
    char_scenario: str,
    post_history_instructions: str = "",
    character_card_id: str | None = None,
    persona_lock_id: int | None = None,
    macro_seed: str = "",
) -> ConversationRow:
    async with get_db() as db:
        now = datetime.now(UTC).isoformat()
        await db.execute(
            """INSERT INTO conversations
               (id, title, character_card_id, character_name, character_scenario,
                post_history_instructions, persona_lock_id, macro_seed, created_at, updated_at)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                cid,
                title,
                character_card_id,
                char_name,
                char_scenario,
                post_history_instructions,
                persona_lock_id,
                macro_seed,
                now,
                now,
            ),
        )
        await db.execute("INSERT INTO director_state (conversation_id, active_moods, keywords) VALUES (?, '[]', '[]')", (cid,))
        await db.commit()
        result = await get_conversation(cid)
        assert result is not None
        return result


async def fork_conversation(source: ConversationRow, new_title: str) -> str:
    """Create a conversation seeded from the source framing."""
    new_cid = str(uuid.uuid4())
    if source.get("kind", "solo") == "group":
        members = await get_group_members(source["id"], include_inactive=True)
        await create_group_conversation(
            new_cid,
            new_title,
            [
                {
                    "speaker_key": m["speaker_key"],
                    "character_card_id": m.get("character_card_id"),
                    "display_name": m["display_name"],
                    "public_profile_override": m.get("public_profile_override"),
                    "card_sheet_override": m.get("card_sheet_override"),
                    "member_kind": m["member_kind"],
                    "muted": bool(m["muted"]),
                    "active": bool(m["active"]),
                }
                for m in members
            ],
            scenario=source.get("character_scenario", "") or "",
            post_history_instructions=source.get("post_history_instructions", "") or "",
            turn_mode=source.get("group_turn_mode", "director"),
            max_speakers=source.get("group_max_speakers", 3),
            context_mode=source.get("group_context_mode", "private"),
            sheet_updates=bool(source.get("group_sheet_updates")),
            persona_lock_id=source.get("persona_lock_id"),
            macro_seed=source.get("macro_seed") or source["id"],
            group_root_id=group_root_of(source),
        )
    else:
        await create_conversation(
            cid=new_cid,
            title=new_title,
            char_name=source.get("character_name", "") or "",
            char_scenario=source.get("character_scenario", "") or "",
            post_history_instructions=source.get("post_history_instructions", "") or "",
            character_card_id=source.get("character_card_id"),
            persona_lock_id=source.get("persona_lock_id"),
            macro_seed=source.get("macro_seed") or source["id"],
        )
    async with get_db() as db:
        await db.execute(
            "INSERT INTO conversation_worlds SELECT ?, world_id, enabled FROM conversation_worlds WHERE conversation_id = ?",
            (new_cid, source["id"]),
        )
        await db.execute(
            "UPDATE conversations SET compression_threshold = ? WHERE id = ?", (source.get("compression_threshold"), new_cid)
        )
        await db.commit()
    return new_cid


async def delete_conversation(cid: str) -> bool:
    """Delete a conversation atomically, promoting the oldest surviving family
    member and repointing forks if the root is removed.
    """
    async with immediate_tx() as db:
        rows = list(await db.execute_fetchall("SELECT id, kind, group_root_id FROM conversations WHERE id = ?", (cid,)))
        if not rows:
            return False
        conv = dict(rows[0])
        # Only a root has children to rehome; a fork's siblings point elsewhere.
        if conv["kind"] == "group" and not conv["group_root_id"]:
            children = list(
                await db.execute_fetchall(
                    "SELECT id FROM conversations WHERE group_root_id = ? ORDER BY created_at, id", (cid,)
                )
            )
            if children:
                heir = children[0]["id"]
                await db.execute("UPDATE conversations SET group_root_id = NULL WHERE id = ?", (heir,))
                await db.execute(
                    "UPDATE conversations SET group_root_id = ? WHERE group_root_id = ? AND id != ?", (heir, cid, heir)
                )
        cur = await db.execute("DELETE FROM conversations WHERE id = ?", (cid,))
        return cur.rowcount > 0


async def group_family_ids(root_cid: str) -> list[str]:
    """Ids :func:`delete_group_family` would delete."""
    rows = await select_rows("SELECT id FROM conversations WHERE id = ? OR group_root_id = ?", (root_cid, root_cid))
    return [str(row[0]) for row in rows]


async def delete_group_family(root_cid: str) -> int:
    """Delete a whole group family -- the root and every fork taken from it.

    What the sidebar's delete button means once one row stands for the whole group. Unlike a character card, a group has no existence apart
    from its conversations, so there is nothing to keep behind after they go.
    """
    async with immediate_tx() as db:
        cur = await db.execute("DELETE FROM conversations WHERE id = ? OR group_root_id = ?", (root_cid, root_cid))
        return cur.rowcount


async def touch_conversation(cid: str) -> bool:
    """Mark a conversation accessed (opened/selected) -- bumps last_accessed_at,
    not updated_at. updated_at means content changed; opening isn't an edit."""
    async with get_db() as db:
        now = datetime.now(UTC).isoformat()
        cur = await db.execute("UPDATE conversations SET last_accessed_at = ? WHERE id = ?", (now, cid))
        await db.commit()
        return cur.rowcount > 0


async def reroll_conversation_macros(cid: str) -> bool:
    """Give *cid* a new macro seed and forget its stored mood picks, so every macro fixed for the conversation rolls again."""
    async with get_db() as db:
        cur = await db.execute("UPDATE conversations SET macro_seed = ? WHERE id = ?", (uuid.uuid4().hex, cid))
        await db.execute("UPDATE director_state SET macro_choices = '{}' WHERE conversation_id = ?", (cid,))
        await db.commit()
        return cur.rowcount > 0


async def update_conversation(cid: str, data: dict) -> ConversationRow | None:
    async with get_db() as db:
        allowed = [
            "title",
            "persona_lock_id",
            "group_turn_mode",
            "group_max_speakers",
            "group_context_mode",
            "group_sheet_updates",
            "character_scenario",
            "post_history_instructions",
        ]
        sets, vals = build_set_clause(allowed, data)
        if sets:
            # updated_at is the conversation's "last activity" date (shown in the history modal). Pinning/changing a persona is
            # metadata, not chat activity, so a persona_lock_id-only update must not bump it.
            if any(k in data for k in allowed if k != "persona_lock_id"):
                sets.append("updated_at = ?")
                vals.append(datetime.now(UTC).isoformat())
            vals.append(cid)
            await db.execute(
                f"UPDATE conversations SET {', '.join(sets)} WHERE id = ?",  # nosec B608 -- cols from a hardcoded allowlist, values parameterised
                vals,
            )
            await db.commit()
        return await get_conversation(cid)


async def get_workflow_state(conv_id: str, workflow_id: str) -> dict | None:
    """Return the workflow's slot, or None if conversation missing or slot empty."""
    return await get_workflow_slot("conversations", "id", conv_id, workflow_id)


async def set_workflow_state(conv_id: str, workflow_id: str, payload: dict | None) -> None:
    """Atomically write one workflow-state slot; None removes it, {} stores it.

    Missing conversations are a no-op. Hold workflow_state_lock(conv_id, workflow_id)
    across any read-modify-write sequence to avoid lost updates.
    """
    await set_workflow_slot("conversations", "id", conv_id, workflow_id, payload)
