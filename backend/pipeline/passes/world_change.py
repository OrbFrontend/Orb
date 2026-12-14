"""Propose Dynamic Worlds changes after the final draft is ready."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ...core import ChatMessage, extract_hyperparams
from ...core.llm_types import CompletionMessage, ParsedToolCall
from ...core.settings import Settings
from ...features.lorebook import build_world_change_catalog, parse_proposal_call, validate_proposal
from ...inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ...prompting.layout import replay_reply
from ...prompting.tool_schemas import PROPOSE_WORLD_CHANGES_CHOICE, PROPOSE_WORLD_CHANGES_TOOL
from .world_change_prompt import build_world_change_prompt

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class WorldChangeResult:
    """Typed result of the proposal step, yielded as the ``done`` payload.

    ``operations`` are validated and ready to stage, each stamped with the World it belongs to when the step was given more than
    one; an empty list is the normal "nothing durable happened" outcome and stages nothing. ``calls`` is the parsed tool call,
    appended to the turn's tool calls so the proposal stays visible in the inspector audit -- while the durable changeset lives
    in its own table, independent of reclaimable conversation logs.
    """

    summary: str = ""
    operations: list[dict] = field(default_factory=list)
    calls: list[ParsedToolCall] = field(default_factory=list)
    failed: bool = False

    @property
    def is_empty(self) -> bool:
        return not self.operations


async def world_change_step(
    client: LLMClient,
    base: CachedBase,
    *,
    settings: Settings,
    entries: Sequence[Mapping[str, Any]],
    worlds: Sequence[Mapping[str, Any]] = (),
    reply_text: str,
    writer_request: Sequence[ChatMessage] = (),
    original_user_message: str = "",
    exchange_text: str = "",
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
) -> AsyncIterator[Mapping[str, Any]]:
    """Make one forced proposal call over all opted-in Worlds.

    Yield reasoning, a ``failure`` if the call fails, then done with WorldChangeResult. Operations are stamped with their World for split_by_world.
    """
    catalog = build_world_change_catalog(entries, worlds=worlds, exchange_text=exchange_text)
    request = build_world_change_prompt(
        catalog, original_user_message=original_user_message, tool_schema=PROPOSE_WORLD_CHANGES_TOOL
    )
    trailing: list[ChatMessage] = [
        *replay_reply(writer_request, reply_text),
        {"role": "user", "content": request},
    ]
    hyperparams = extract_hyperparams(settings, lane="agent")

    resp: CompletionMessage = {}
    try:
        async for event in base.complete_into(
            client,
            resp,
            label="propose_world_changes",
            trailing=trailing,
            cache_replay_len=len(trailing) - 1,
            tool_choice=PROPOSE_WORLD_CHANGES_CHOICE,
            kv_tracker=kv_tracker,
            **hyperparams,
            **reasoning_cfg(reasoning_on, reasoning_prefill),
        ):
            yield event
    except Exception as exc:
        if client.is_cut:
            yield {"type": "done", "result": WorldChangeResult()}
            return
        logger.exception("World-change proposal call failed; proposing nothing")
        yield {"type": "failure", "error": exc}
        yield {"type": "done", "result": WorldChangeResult(failed=True)}
        return
    # A stop or skip cut the call short: a half-streamed proposal proposes nothing.
    if client.is_cut:
        yield {"type": "done", "result": WorldChangeResult()}
        return

    logger.info("World-change step output:\n%s", json.dumps(resp, default=str))
    calls = parse_tool_calls(resp)
    proposal_call = parse_proposal_call(calls)
    checked = validate_proposal(proposal_call, entries, worlds=worlds)
    if checked.rejected:
        logger.info("World-change proposal dropped %d operation(s): %s", len(checked.rejected), checked.rejected)

    yield {
        "type": "done",
        "result": WorldChangeResult(
            summary=checked.summary,
            operations=checked.operations,
            calls=calls,
            failed=proposal_call is None or (bool(checked.rejected) and checked.is_empty),
        ),
    }
