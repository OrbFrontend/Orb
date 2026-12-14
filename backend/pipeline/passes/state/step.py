"""Run the ``update_state`` model call and turn its result into validated changes."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ....core import (
    ChatMessage,
    StateFragment,
    StateOp,
    StateRejection,
    StateView,
    extract_hyperparams,
    plan_state_ops,
)
from ....core.llm_types import CompletionMessage
from ....core.settings import Settings
from ....database.models import GenerationTimingRow
from ....inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting.layout import replay_reply
from ....prompting.tool_schemas import UPDATE_STATE_CHOICE, build_state_tool
from ...events import step_data
from ...timing import timed_events
from .prompts import AliasedEntry, build_state_request, entry_aliases

logger = logging.getLogger(__name__)

_ALIAS = re.compile(r"^\[?\s*(e\d+)\s*\]?$", re.IGNORECASE)


def _blank(value: Any) -> bool:
    """Whether a tool value represents an omitted field."""
    if value is None:
        return True
    if isinstance(value, str):
        return not value.strip()
    return isinstance(value, list) and all(isinstance(item, str) and not item.strip() for item in value)


def offered_state_ids(base: CachedBase) -> frozenset[str]:
    """Every fragment id the base's shared ``update_state`` schema offers.

    The blob carries every defined state fragment, enabled or not, so a value
    for any of them is one the model was shown rather than an unknown field.
    """
    for schema in base.tools:
        if schema.get("function", {}).get("name") == "update_state":
            return frozenset(schema["function"]["parameters"].get("properties", {})) - {"retire"}
    return frozenset()


@dataclass(slots=True)
class StateStepResult:
    """The ``done`` payload of a state step: applied events and rejected operations."""

    events: list[dict] = field(default_factory=list)
    rejections: list[StateRejection] = field(default_factory=list)


def parse_state_call(
    tool_calls: Sequence[Mapping[str, Any]],
    fragments: Sequence[StateFragment],
    aliases: Sequence[AliasedEntry],
    *,
    known_ids: frozenset[str] = frozenset(),
) -> tuple[list[StateOp], list[StateRejection]]:
    """Map an ``update_state`` call to retirements followed by fragment writes."""
    by_id = {fragment.id: fragment for fragment in fragments}
    by_alias = {alias.alias: alias for alias in aliases}
    retires: list[StateOp] = []
    writes: list[StateOp] = []
    rejections: list[StateRejection] = []
    for call in tool_calls:
        if call.get("name") != "update_state":
            continue
        args = call.get("arguments")
        if not isinstance(args, Mapping):
            rejections.append(StateRejection("", "update", "malformed", "The call's arguments were not an object."))
            continue
        raw_retire = args.get("retire")
        items = [raw_retire] if isinstance(raw_retire, str) else raw_retire
        if isinstance(items, list):
            for item in items:
                if _blank(item):
                    continue
                match = _ALIAS.match(item.strip()) if isinstance(item, str) else None
                alias = by_alias.get(match.group(1).lower()) if match else None
                if alias is None:
                    shown = item if isinstance(item, str) else json.dumps(item)
                    rejections.append(
                        StateRejection("", "retire", "unknown_entry", f"No listed entry {shown!r}.", entry=str(shown))
                    )
                    continue
                retires.append(StateOp("retire", alias.fragment_id, entry_id=alias.entry_id, alias=alias.alias))
        elif raw_retire is not None:
            rejections.append(StateRejection("", "retire", "malformed", "`retire` must be a list of entry ids."))
        for key, value in args.items():
            # Empty values mean keep; models may fill every field in the schema.
            if key == "retire" or _blank(value):
                continue
            fragment = by_id.get(key)
            if fragment is None:
                # The shared schema includes other fragments during split calls.
                if key not in known_ids:
                    rejections.append(StateRejection(key, "update", "unknown_fragment", f"No state field {key!r}."))
                continue
            if fragment.mode == "entries":
                # A lone string is one new entry, as `retire` accepts one alias.
                if isinstance(value, str):
                    value = [value]
                if not isinstance(value, list):
                    rejections.append(StateRejection(key, "add", "malformed", f"{fragment.label} takes a list of new entries."))
                    continue
                for item in value:
                    if isinstance(item, str):
                        writes.append(StateOp("add", key, text=item))
                    else:
                        rejections.append(StateRejection(key, "add", "malformed", "An entry must be text."))
            elif isinstance(value, str):
                writes.append(StateOp("set", key, text=value))
            else:
                rejections.append(StateRejection(key, "set", "malformed", f"{fragment.label} takes one text value."))
    return [*retires, *writes], rejections


async def state_step(
    client: LLMClient,
    base: CachedBase,
    *,
    settings: Settings,
    fragments: Sequence[StateFragment],
    view: StateView,
    placement: str,
    known_ids: frozenset[str] = frozenset(),
    scene_direction: str = "",
    user_message: str = "",
    reply_text: str | None = None,
    writer_request: Sequence[ChatMessage] = (),
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    timing_entries: list[GenerationTimingRow] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Yield a ``step`` naming each call's fragments, reasoning chunks and a ``failure`` per failed call, then the validated
    result of the update call(s)."""
    result = StateStepResult()
    if not fragments:
        yield {"type": "done", "result": result}
        return

    per_fragment_on = bool(settings.get("director_individual_fragments", 0))
    groups = [[fragment] for fragment in fragments] if per_fragment_on else [list(fragments)]
    hyperparams = extract_hyperparams(settings, lane="agent")

    # The step is one skippable stage, and each group's call a sub-step inside it: a skipped call applies nothing and the
    # next group still runs; a skipped stage keeps the groups that finished.
    with client.abort_token.skippable("state"):
        for index, group in enumerate(groups, 1):
            if client.is_cut:
                break
            with client.abort_token.skippable("state", group[0].label if per_fragment_on else "") as scope:
                yield {
                    "type": "step",
                    "data": step_data("state", [fragment.label for fragment in group], index=index, total=len(groups)),
                }
                aliases = entry_aliases(group, view)
                # The group's live view of the shared schema: listed in the request and narrowing the call where the
                # transport can.
                live_schema = build_state_tool(group)
                request = build_state_request(
                    group,
                    view,
                    aliases,
                    placement=placement,
                    tool_schema=live_schema,
                    scene_direction=scene_direction,
                    user_message=user_message,
                )
                if placement == "after_reply":
                    # Replay the Writer exchange so each call extends the warm Writer prefix.
                    trailing: list[ChatMessage] = [
                        *replay_reply(writer_request, reply_text or ""),
                        {"role": "user", "content": request},
                    ]
                else:
                    trailing = [{"role": "user", "content": request}]

                resp: CompletionMessage = {}
                try:
                    async for event in timed_events(
                        base.complete_into(
                            client,
                            resp,
                            label="update_state",
                            trailing=trailing,
                            cache_replay_len=len(trailing) - 1,
                            tool_choice=UPDATE_STATE_CHOICE,
                            kv_tracker=kv_tracker,
                            json_schema=live_schema["function"]["parameters"],
                            **hyperparams,
                            **reasoning_cfg(reasoning_on, reasoning_prefill),
                        ),
                        timing_entries,
                        "editor" if placement == "after_reply" else "director",
                        group[0].label if per_fragment_on else "State updates (combined)",
                        fragment_id=group[0].id if per_fragment_on else "",
                        interrupted=scope.interruption,
                    ):
                        yield event
                except Exception as exc:
                    # Keep the reply saveable if an after-reply update fails; a cut call's failure is its cut.
                    if not scope.cut:
                        logger.exception("State update call failed; keeping this group's state")
                        yield {"type": "failure", "error": exc}
                    continue
                # A cut call's operations may be half-written, so only the groups that finished apply.
                if scope.cut:
                    continue

            raw = json.dumps(resp, default=str)
            logger.info("State step output:\n%s", raw)
            ops, parse_rejections = parse_state_call(parse_tool_calls(resp), group, aliases, known_ids=known_ids)
            events, rejections = plan_state_ops(ops, {fragment.id: fragment for fragment in group}, view, source="agent")
            result.events.extend(events)
            result.rejections.extend([*parse_rejections, *rejections])

    yield {"type": "done", "result": result}
