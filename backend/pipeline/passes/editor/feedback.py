"""Generate optional user-facing feedback on the finished reply."""

from __future__ import annotations

import json
import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

from ....analysis import ConditionInputs
from ....core import ChatMessage, Macros, extract_hyperparams
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....core.settings import Settings
from ....inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting.layout import replay_reply
from ....prompting.tool_schemas import GIVE_FEEDBACK_CHOICE, build_feedback_tool
from ...events import CoreTurnEvent
from ...failures import STAGE_AFTER_REPLY, step_failure_warning
from ...timing import latency_event, timed_events
from ..director import cooldown
from .gate import condition_gate
from .prompts import build_feedback_prompt, with_condition

if TYPE_CHECKING:
    from ...state import PipelineConfig, TurnState

logger = logging.getLogger(__name__)


@dataclass(slots=True)
class FeedbackResult:
    """Typed result of the feedback step, yielded as the ``done`` event payload.

    ``values`` holds the ``give_feedback`` arguments keyed by fragment id; empty or None entries are dropped (mirroring the
    director's ``extra_fields``). ``agent_raw`` is the raw model response, kept for logging.
    """

    values: dict = field(default_factory=dict)
    agent_raw: str = ""


def extract_feedback_values(tool_calls: Sequence[Mapping[str, Any]]) -> dict:
    """Pull the ``give_feedback`` arguments from parsed tool calls.

    Empty or None entries are dropped. A later call wins on key collisions, matching ``apply_tool_calls`` semantics. Each value
    is normally a string; the empty ``[]`` guard is defensive against a model that returns a list, matching the frontend's array
    handling in ``message_inspector.buildFeedbackHtml``.
    """
    values: dict = {}
    for tc in tool_calls:
        if tc.get("name") == "give_feedback":
            args = tc.get("arguments", {})
            values.update({k: v for k, v in args.items() if v not in (None, "", [])})
    return values


async def feedback_step(
    client: LLMClient,
    base: CachedBase,
    reply_text: str,
    settings: Settings,
    feedback_fragments: Sequence[Mapping[str, Any]],
    *,
    writer_request: Sequence[ChatMessage],
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
) -> AsyncIterator[Mapping[str, Any]]:
    """Yield call reasoning followed by one result event."""
    if not feedback_fragments:
        yield {"type": "done", "result": FeedbackResult()}
        return

    # The live view of the shared ``give_feedback``: the blob offers every defined feedback fragment with nothing required, so
    # an enable toggle never rewrites it. This one lists the enabled fragments for the prompt and narrows the call
    # (``json_schema``) where the transport can; the wire tools blob is the unchanged base.
    tool_schema = build_feedback_tool(feedback_fragments)

    request = build_feedback_prompt(feedback_fragments, tool_schema=tool_schema)
    # Replay writer_request + reply (as the editor does) so the feedback call continues the warm writer stack, and the
    # after-reply state call continues this one; only `request` is new bytes.
    trailing: list[ChatMessage] = [
        *replay_reply(writer_request, reply_text),
        {"role": "user", "content": request},
    ]

    hyperparams = extract_hyperparams(settings, lane="agent")

    resp: CompletionMessage = {}
    # Errors propagate; feedback_stage reports them as a non-terminal warning.
    async for event in base.complete_into(
        client,
        resp,
        label="feedback",
        trailing=trailing,
        cache_replay_len=len(trailing) - 1,
        tool_choice=GIVE_FEEDBACK_CHOICE,
        kv_tracker=kv_tracker,
        json_schema=tool_schema["function"]["parameters"],
        **hyperparams,
        **reasoning_cfg(reasoning_on, reasoning_prefill),
    ):
        yield event

    # A stop or skip cuts the call short; its arguments are not a finished judgement.
    if client.is_cut:
        yield {"type": "done", "result": FeedbackResult()}
        return

    agent_raw = json.dumps(resp, default=str)
    logger.info("Feedback step output:\n%s", agent_raw)

    live = {fragment["id"] for fragment in feedback_fragments}
    values = {key: value for key, value in extract_feedback_values(parse_tool_calls(resp)).items() if key in live}

    yield {"type": "done", "result": FeedbackResult(values=values, agent_raw=agent_raw)}


def _live_fragments(
    fragments: Sequence[Mapping[str, Any]], inputs: ConditionInputs, *, macros: Macros | None
) -> tuple[list[Mapping[str, Any]], list[ParsedToolCall]]:
    """The feedback fragments whose conditions hold on the reply, each with ``{{condition}}`` filled, and the conditions'
    Inspector records."""
    live: list[Mapping[str, Any]] = []
    records: list[ParsedToolCall] = []
    for fragment in fragments:
        condition = ""
        # The feedback prompt speaks of the reply that was just written, not a draft.
        if checked := condition_gate(fragment, inputs, macros=macros, subject="reply"):
            result, record, condition = checked
            records.append(record)
            if not result.passed:
                logger.info("Feedback fragment %r skipped by its condition", fragment.get("id", ""))
                continue
        live.append(with_condition(fragment, condition))
    return live, records


async def feedback_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    fragments: Sequence[Mapping[str, Any]],
    conditions: ConditionInputs,
    macros: Macros | None,
    kv_tracker: KVCacheTracker,
) -> AsyncIterator[CoreTurnEvent]:
    """Write the user's notes on the reply *state* now holds, and start the cooldowns of the fragments that returned one.

    It reads the finished text, so it runs after every step that can change it. It uses the Editor's reasoning toggle, channel
    and timing group. A failed call is a ``warning``: the reply keeps no feedback.
    """
    # Conditions narrow the live view only; the tools blob offers every defined feedback fragment, so it stays cached.
    live, records = _live_fragments(fragments, conditions, macros=macros)
    if records:
        state.calls = [*state.calls, *records]
        yield {"event": "editor_done", "data": {"tool_calls": records}}
    if not live:
        return

    client = cfg.agent_lane.client
    # A skipped feedback call leaves the reply without feedback, like a failed one.
    with client.abort_token.skippable("feedback") as scope:
        yield {"event": "step_start", "data": {"step": "feedback"}}
        try:
            async for event in timed_events(
                feedback_step(
                    client,
                    cfg.agent_lane.base,
                    state.resp_text,
                    settings,
                    live,
                    writer_request=state.writer_request or [{"role": "user", "content": state.user_message}],
                    kv_tracker=kv_tracker,
                    reasoning_on=cfg.editor_reasoning_on,
                    reasoning_prefill=cfg.editor_reasoning_prefill,
                ),
                state.latency_breakdown,
                "editor",
                "Feedback fragments (combined)",
                interrupted=scope.interruption,
            ):
                if event["type"] == "reasoning":
                    yield {"event": "reasoning", "data": {"pass": "editor", "delta": state.add_reasoning("editor", event)}}
                elif event["type"] == "done":
                    result: FeedbackResult = event["result"]
                    state.feedback_values = result.values
                    # A feedback fragment fires when it returned a value, as a Director field does.
                    cooldowns = {str(fragment["id"]): int(fragment.get("cooldown_turns") or 0) for fragment in live}
                    state.fragment_cooldowns = cooldown.fire(state.fragment_cooldowns, list(result.values), cooldowns)
        except Exception as exc:
            if not scope.cut:
                logger.exception("Feedback step failed; the reply keeps no feedback")
                yield step_failure_warning(exc, "feedback", stage=STAGE_AFTER_REPLY)
    if state.feedback_values:
        yield {"event": "feedback", "data": {"values": state.feedback_values}}
    yield latency_event(state)
