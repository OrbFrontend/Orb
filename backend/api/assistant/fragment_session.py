"""The user's own agentic fragment, opened in the panel on the chat in view."""

from __future__ import annotations

from collections.abc import Sequence

from fastapi import HTTPException

from ...core import is_agentic_row, parse_agentic_fragment
from ...core.settings import Settings
from ...database import get_conversation, get_interactive_fragment, resolve_cast
from ...features.assistant import ChatScope, FragmentSession, ViewContext, chat_scope, fragment_session
from ...features.assistant.tools import Proposal
from ...pipeline import agentic_problems
from ...pipeline.context import resolve_card_and_persona
from .host import HOST


async def open_fragment_session(
    fragment_id: str, settings: Settings, view: ViewContext, *, request: str, held: Sequence[Proposal]
) -> FragmentSession:
    """Fragment *fragment_id* as the user works with it: its instructions and tools on the chat in view, read to its end."""
    row = await get_interactive_fragment(fragment_id)
    if row is None:
        raise HTTPException(status_code=404, detail="That fragment no longer exists")
    if not is_agentic_row(row):
        raise HTTPException(status_code=422, detail="Only an agentic fragment can be worked with")
    problems, fragment = agentic_problems(row), parse_agentic_fragment(row)
    if problems or fragment is None:
        raise HTTPException(status_code=422, detail=f"“{row['label']}” has to be fixed first: {'; '.join(problems)}")
    scope: ChatScope | None = None
    conv = await get_conversation(view.conversation_id) if view.conversation_id else None
    if conv and conv["active_leaf_id"]:
        cards = [member.card_id for member in (await resolve_cast(conv)).members if member.card_id]
        _, persona = await resolve_card_and_persona(conv, settings)
        scope = await chat_scope(fragment, conv["id"], conv["active_leaf_id"], cards, persona, asked=False)
    return await fragment_session(row, fragment, settings, view, HOST, scope=scope, request=request, held=held)
