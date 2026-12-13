"""Copies of a conversation: the member map a copied group needs, and a checkpoint of the active path.

Shared by the conversation routes and the assistant's ``checkpoint_chat``, so both copy exactly the same things.
"""

from __future__ import annotations

import re

from ..database import (
    copy_message_path,
    copy_rolling_compressions,
    copy_state_events,
    fork_conversation,
    get_active_path,
    get_conversation,
    get_director_state,
    get_group_members,
    update_director_state,
)
from ..database.models import ConversationRow
from ..pipeline import remap_decision_anchors


async def copy_member_map(conv: ConversationRow, source_cid: str, new_cid: str) -> dict[str, str]:
    """Old member id -> new member id, for a copy of a group's messages.

    ``fork_conversation`` recreates the roster with fresh member ids, so every copied assistant row has to be re-pointed or the
    copy loses its speakers. ``speaker_key`` is the join: it is immutable and the fork carries it over, which ``id`` and
    ``display_name`` do not. Empty for a solo conversation.
    """
    if conv.get("kind", "solo") != "group":
        return {}
    old_members = await get_group_members(source_cid, include_inactive=True)
    new_by_key = {m["speaker_key"]: m["id"] for m in await get_group_members(new_cid, include_inactive=True)}
    return {m["id"]: new_by_key[m["speaker_key"]] for m in old_members if m["speaker_key"] in new_by_key}


def checkpoint_title(conv: ConversationRow, title: str | None) -> str:
    """The title a checkpoint of *conv* gets: *title* when one is given, else the chat's own with ``(checkpoint)``."""
    if title and title.strip():
        return title.strip()
    base = conv.get("title") or conv.get("character_name") or "Conversation"
    return f"{base} (checkpoint)"


# "Story · Part 3", or the "Story (continued) (continued)" an older build stacked up, which reads as part 3 as well.
_PART_SUFFIX = re.compile(r"^(?P<base>.*?)(?: · Part (?P<part>\d+)|(?P<legacy>(?: \(continued\))+))$")


def continuation_title(conv: ConversationRow) -> str:
    """The title a compressed continuation of *conv* gets: its own with the next part number.

    The source keeps its title; an unnumbered chat is part 1 by implication, so renaming it would only touch a chat the user
    did not ask to change.
    """
    title = (conv.get("title") or conv.get("character_name") or "Conversation").strip()
    match = _PART_SUFFIX.match(title)
    part = 1
    if match and match["base"].strip():
        title = match["base"].strip()
        part = int(match["part"]) if match["part"] else 1 + match["legacy"].count("(continued)")
    return f"{title} · Part {part + 1}"


async def checkpoint_conversation(source_cid: str, new_title: str) -> ConversationRow | None:
    """Copy a conversation's active path into a new conversation."""
    conv = await get_conversation(source_cid)
    if not conv:
        return None

    messages = await get_active_path(source_cid)

    new_cid = await fork_conversation(conv, new_title)
    member_map = await copy_member_map(conv, source_cid, new_cid)

    id_map = await copy_message_path(source_cid, new_cid, messages, member_map, remap_decision_anchors)

    # The path's state history, re-anchored through the same id map as the
    # decision anchors, so the copy keeps each value's history and source.
    await copy_state_events(source_cid, new_cid, id_map)
    # The copy keeps the original's recaps, hand corrections included, instead of re-reading its whole history.
    await copy_rolling_compressions(source_cid, new_cid, id_map)

    # Carry the director state verbatim so the first turn on the checkpoint starts from the same moods as the original.
    director = await get_director_state(source_cid)
    await update_director_state(
        new_cid,
        director.get("active_moods", []),
        keywords=director.get("keywords", []),
        macro_choices=director.get("macro_choices", {}),
    )

    return await get_conversation(new_cid)
