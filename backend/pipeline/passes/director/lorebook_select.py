"""Select effective lorebook entries for the current scene."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ....core import extract_hyperparams
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....core.settings import Settings
from ....inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting.lorebook import director_pick_diagnostics
from ....prompting.tool_schemas import SELECT_LOREBOOK_CHOICE
from .prompts import build_lorebook_select_prompt

logger = logging.getLogger(__name__)


def _log_director_pick_diagnostics(entries: Sequence[Mapping[str, object]], picks: Sequence[str]) -> None:
    recovered, unmatched = director_pick_diagnostics(entries, picks)
    if recovered:
        logger.warning(
            "Lorebook: %d director pick(s) matched only after stripping catalog delimiters: %s",
            len(recovered),
            ", ".join(repr(pick) for pick in recovered),
        )
    if unmatched:
        logger.info(
            "Lorebook: %d director pick(s) named no entry: %s", len(unmatched), ", ".join(repr(pick) for pick in unmatched)
        )


@dataclass(slots=True)
class LorebookSelectResult:
    """Typed result of the lorebook-select step, yielded as the ``done`` payload.

    ``selected`` is the list of chosen entry names (fed into the writer's lorebook block); ``calls`` is the parsed
    ``select_lorebook`` call, appended to the turn's tool calls so the picks stay visible in the conversation log / inspector.
    """

    selected: list[str] = field(default_factory=list)
    calls: list[ParsedToolCall] = field(default_factory=list)


async def lorebook_select_step(
    client: LLMClient,
    base: CachedBase,
    *,
    settings: Settings,
    catalog: str,
    user_message: str,
    entries: Sequence[Mapping[str, object]] | None = None,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
) -> AsyncIterator[Mapping[str, Any]]:
    """Yield reasoning chunks during the call, then a single done dict.

    One forced ``select_lorebook`` call; the catalog rides the OOC trailing.

    Yields:
        ``{"type": "reasoning", "delta": str}``
        ``{"type": "failure", "error": Exception}`` when the call fails
        ``{"type": "done", "result": LorebookSelectResult}``
    """
    if not catalog:
        yield {"type": "done", "result": LorebookSelectResult()}
        return

    request = build_lorebook_select_prompt(catalog, user_message)
    trailing = [{"role": "user", "content": request}]
    hyperparams = extract_hyperparams(settings, lane="agent")

    resp: CompletionMessage = {}
    try:
        async for event in base.complete_into(
            client,
            resp,
            label="select_lorebook",
            metrics_role="director",
            trailing=trailing,
            tool_choice=SELECT_LOREBOOK_CHOICE,
            kv_tracker=kv_tracker,
            **hyperparams,
            **reasoning_cfg(reasoning_on, reasoning_prefill),
        ):
            yield event
    except Exception as exc:
        # A failed call selects nothing but must not propagate: the writer still runs
        # with constant lore, without falling back to keyword activation.
        logger.exception("Lorebook-select call failed; selecting nothing")
        yield {"type": "failure", "error": exc}
        yield {"type": "done", "result": LorebookSelectResult()}
        return
    # A call Stop or Skip cut short selects nothing.
    if client.is_cut:
        yield {"type": "done", "result": LorebookSelectResult()}
        return

    logger.info("Lorebook-select step output:\n%s", json.dumps(resp, default=str))
    calls = parse_tool_calls(resp)
    selected: list[str] = []
    for tc in calls:
        if tc.get("name") == "select_lorebook":
            picks = tc.get("arguments", {}).get("selected_lorebook_entries")
            if isinstance(picks, list):
                selected = [str(x) for x in picks]

    if entries is not None:
        _log_director_pick_diagnostics(entries, selected)

    yield {"type": "done", "result": LorebookSelectResult(selected=selected, calls=calls)}
