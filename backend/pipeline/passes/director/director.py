"""Run Director scene-direction and mood steps."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Collection, Mapping, Sequence
from dataclasses import dataclass, field
from functools import partial
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Literal

from ....core import (
    STATE_FIELD_TYPE,
    ChatMessage,
    StateOp,
    StateRejection,
    build_multimodal_content,
    extract_hyperparams,
    fill_answers,
    is_director_fragment,
    plan_state_ops,
    resolve_inline,
    value_text,
)
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....core.settings import Settings
from ....database.models import GenerationTimingRow
from ....inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting import (
    compute_style_injection_block,
    headed_scene_guidance,
    render_state_body,
    resolve_mood_fragment_randoms,
    scene_field_text,
)
from ....prompting.lorebook import headed_lorebook
from ....prompting.tool_catalog import require_tool
from ....prompting.tool_schemas import build_direct_scene_tool
from ...events import CoreTurnEvent, StateData, step_data
from ...failures import STAGE_DIRECTOR, step_failure_warning
from ...timing import latency_event, timed_events
from ...tools import DIRECTOR_LOOP_TOOL_NAMES
from ..judge import CLOSING, OPENING, PlacedQuestion, decision_lines, recorded_point, stored_evaluations
from ..state import StateContract, StateStepResult, offered_state_ids, state_step
from . import cooldown
from .lorebook_select import LorebookSelectResult, lorebook_select_step
from .prompts import build_director_scene_step_prompt, build_director_tool_prompt, question_block, ruling_entry

if TYPE_CHECKING:
    from ....core import Macros
    from ...lookups import TurnLookups
    from ...state import BranchBaseline, LorebookTurn, PipelineConfig, TurnState

logger = logging.getLogger(__name__)

# A stage that runs once the Director has planned, before the Writer's blocks are assembled from *state*; it reads the
# finished plan, the Scene Guidance body as the Director's side sees it.
AfterDirector = Callable[["TurnState", str], AsyncIterator[CoreTurnEvent]]


@dataclass(frozen=True, slots=True)
class DirectorJudge:
    """Middle callbacks run after their anchor, including skips. Only places in *splits* need separate Director calls."""

    between: frozenset[str] = frozenset()
    splits: frozenset[str] = frozenset()
    questions: tuple[PlacedQuestion, ...] = ()
    middle: Callable[[TurnState, str, str, bool], AsyncIterator[Any]] | None = None
    closing: AfterDirector | None = None

    def visible_questions(self, passed: Collection[str] = (), *, finished: bool = False) -> list[PlacedQuestion]:
        """The Questions a Director request sees: those still below it, and every Writer-only one, whose answer never
        reaches the Director, so the Question is all it has to plan around."""
        return [
            *(q for q in self.questions if q.point == OPENING and q.inject == "writer"),
            *(
                q
                for q in self.questions
                if q.point.kind == "middle" and (q.inject == "writer" or (not finished and q.point.after not in passed))
            ),
            *(q for q in self.questions if q.point == CLOSING),
        ]


# The speaking plan is a director output like any interactive fragment, but it is owned by the group driver rather than by a
# user-authored fragment row. This is the synthetic stage the per-fragment loop runs it as: same shape the loop reads off a real
# fragment (``field_type`` included, or the step-prompt builder has no type hint to render), so neither the loop nor the prompt
# builder needs to know the plan is special.
_SPEAKING_PLAN_FIELD = "speaking_plan"
SPEAKING_PLAN_STAGE: dict[str, Any] = {
    "id": _SPEAKING_PLAN_FIELD,
    "field_type": "array",
    "injection_label": "Speaking plan",
    "description": "Choose the ordered speakers and their one-line cues.",
}

# The schema half of the speaking plan: static, because it rides the shared tools blob and therefore the cached prefix
# (kv-cache.md, Invariant 3). It deliberately names no member -- muting one is otherwise prefix-neutral (a muted member still
# renders in the cast section, in every context mode), so letting the roster reach this string made a mute toggle re-prefill
# every lane on the backends that render tool declarations ahead of the conversation.
_SPEAKING_PLAN_SCHEMA_DESCRIPTION = (
    "Ordered speakers and cues, formatted `<speaker_key> — <one-line cue>`. "
    "Use only the unmuted speaker keys named in the request. Return [] when nobody should answer."
)


def speaking_plan_instruction(speaker_keys: str) -> str:
    """The live half: which keys are castable *this* exchange, for the trailing message.

    The mirror of the editor's numbered issues -- the volatile list is stated in prose on the per-call tail and validated
    server-side (``cast.parse_speaking_plan``), never expressed as a schema override. It also reaches strictly more of the
    pipeline there: text mode never renders tool schemas at all, and the per-fragment step prompt only echoes a field's *stage*
    description, so the roster used to be invisible on both paths.
    """
    return (
        f"Cast the exchange with `{_SPEAKING_PLAN_FIELD}`: ordered lines `<speaker_key> — <one-line cue>`. "
        f"Valid unmuted speaker keys: {speaker_keys}. Return [] when nobody should answer."
    )


def keeps_director_value(field: str, value: Any) -> bool:
    """Whether to record a direct_scene value.

    Empty values normally mean declined. A speaking plan of [] means nobody
    answers; only None falls back to the configured strategy.
    """
    if field == _SPEAKING_PLAN_FIELD:
        return value is not None
    return value not in (None, "", [])


def build_direct_scene_override(writer_fragments: Sequence[Mapping[str, Any]], grouped: bool = False) -> dict:
    """Build the direct_scene schema from writer fragments.

    Grouped adds a speaking-plan field without embedding roster data in the
    cached blob; the trailing instruction supplies the live roster.
    """
    schema = build_direct_scene_tool(writer_fragments)
    if grouped:
        schema["function"]["parameters"]["properties"][_SPEAKING_PLAN_FIELD] = {
            "type": "array",
            "items": {"type": "string"},
            "description": _SPEAKING_PLAN_SCHEMA_DESCRIPTION,
        }
    return schema


def _with_description(key: str, prop: dict, descriptions: Mapping[str, str]) -> dict:
    """*prop* with its fragment's description restored, if *key* is a live fragment.

    The blob carries fragment properties as names only. ``moods`` and the speaking plan are reserved ids, so they never appear
    in *descriptions* and keep the blob's own text.
    """
    return {**prop, "description": descriptions[key]} if key in descriptions else prop


def _live_direct_scene_schema(tool_schema: dict, fragments: Sequence[Mapping[str, Any]], *, fills_moods: bool = True) -> dict:
    """The blob's ``direct_scene`` narrowed to the fields *fragments* make live.

    The shared blob offers every defined fragment by name only, with nothing required, so an enable toggle never rewrites the
    cached prefix and a disabled fragment's text never reaches the lane. This view keeps the live fragments, then ``moods``
    and the speaking plan when it *fills_moods* (the last request), in blob order, and restores the live
    fragments' descriptions and requiredness. It shapes the request's parameter list and is the per-call ``json_schema``,
    which narrows text-mode grammars and structured-output endpoints (the chat transport drops it).
    """
    descriptions = {fragment["id"]: fragment["description"] for fragment in fragments}
    required = {fragment["id"] for fragment in fragments if fragment.get("required")}
    params = tool_schema["function"]["parameters"]
    properties = {
        key: _with_description(key, value, descriptions)
        for key, value in params.get("properties", {}).items()
        if key in descriptions or (fills_moods and key in ("moods", _SPEAKING_PLAN_FIELD))
    }
    return {
        **tool_schema,
        "function": {
            **tool_schema["function"],
            "parameters": {**params, "properties": properties, "required": [key for key in properties if key in required]},
        },
    }


def _step_schema(
    tool_schema: dict, keep: Collection[str], fragments: Sequence[Mapping[str, Any]] = (), required: Collection[str] = ()
) -> dict | None:
    """The ``direct_scene`` parameters narrowed to *keep*, for one per-fragment step call.

    Passed as the per-call ``json_schema`` decoding constraint so the model physically cannot fill any field but the step's
    targets -- text mode applies it to the grammar (prompt bytes and KV cache untouched); the chat transport drops it and
    relies on the post-parse filter in the loop below. *fragments* are the step's fragment rows, whose descriptions the
    names-only blob does not carry; the speaking plan's synthetic stage keeps the blob's own text. A target is required when
    the blob requires it or it is named in *required*.
    """
    params = tool_schema["function"]["parameters"]
    descriptions = {fragment["id"]: fragment["description"] for fragment in fragments if fragment is not SPEAKING_PLAN_STAGE}
    properties = {
        key: _with_description(key, prop, descriptions) for key, prop in params.get("properties", {}).items() if key in keep
    }
    if not properties:
        return None
    needed = {*(params.get("required") or []), *required}
    return {"type": "object", "properties": properties, "required": [key for key in properties if key in needed]}


# A :attr:`DirectorJudge.middle` bound to the turn's state.
MiddleRun = Callable[[str, str, bool], AsyncIterator[Any]]


@dataclass(slots=True)
class _PlanSoFar:
    """What the Director has decided this turn, in run order: as its later steps read it, and as a Judge point does."""

    decided: list[tuple[str, Any]] = field(default_factory=list)
    parts: list[str] = field(default_factory=list)

    def add_field(self, fragment: Mapping[str, Any], value: Any) -> None:
        self.decided.append((fragment["injection_label"], value))
        if value and fragment is not SPEAKING_PLAN_STAGE:
            self.parts.append(scene_field_text(fragment, value))

    def add_rulings(self, rulings: Sequence[tuple[str, str]]) -> None:
        for label, guidance in rulings:
            self.decided.append(ruling_entry(label, guidance, overrides=bool(self.decided)))
            self.parts.append(f"{label}: {guidance}")


async def _ask_judge(
    run: MiddleRun, after: str, plan: _PlanSoFar, *, filled: bool = True, resume: bool = True
) -> AsyncIterator[Mapping[str, Any]]:
    """Run the Judge point after *after*, relaying its events and adding its rulings to *plan*; *filled* says whether
    *after* gave a value this turn. *resume* hands the status back to the Director afterwards; a caller whose next call
    announces itself turns it off."""
    asked = False
    async for item in run(after, "\n\n".join(plan.parts), filled):
        if isinstance(item, tuple):
            plan.add_rulings(item)
        else:
            asked = True
            yield {"type": "event", "event": item}
    if asked and resume:
        # The Judge's step took over the status; the Director's steps resume.
        yield _step_event()


def _fragment_label(row: Mapping[str, Any]) -> str:
    return row.get("label") or row.get("injection_label") or row["id"]


def _step_event(labels: Sequence[str] = (), *, index: int = 0, total: int = 0) -> Mapping[str, Any]:
    """A Director call's ``step_start``, naming the fragments it carries."""
    return {"type": "event", "event": {"event": "step_start", "data": step_data("director", labels, index=index, total=total)}}


@dataclass(slots=True)
class _Call:
    """One forced Director call's tool calls and raw response; both empty when the call failed."""

    parsed: list[ParsedToolCall] = field(default_factory=list)
    raw: str = ""


async def _forced_call(
    call: _Call,
    client: LLMClient,
    base: CachedBase,
    tool_name: str,
    trailing: list[ChatMessage],
    *,
    json_schema: dict | None,
    keep: Collection[str] | None,
    call_params: Mapping[str, Any],
    kv_tracker: KVCacheTracker | None,
    timing_entries: list[GenerationTimingRow] | None,
    timing_label: str,
    log_name: str,
    fragment_id: str = "",
    step: Mapping[str, Any] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Make one forced *tool_name* call, relaying its events, and fill *call*; ``direct_scene`` arguments outside *keep* are
    dropped from the record, as the model often fills fields the byte-stable schema offers but the call does not want.

    The call is one skippable sub-step, announced by *step* when given. A call Stop or Skip cut short leaves *call* empty.
    """
    resp: CompletionMessage = {}
    with client.abort_token.skippable("director", timing_label) as scope:
        if step is not None:
            yield step
        try:
            async for event in timed_events(
                base.complete_into(
                    client,
                    resp,
                    label=f"director:{tool_name}",
                    metrics_role="director",
                    trailing=trailing,
                    tool_choice=require_tool(tool_name)["choice"],
                    kv_tracker=kv_tracker,
                    json_schema=json_schema,
                    **call_params,
                ),
                timing_entries,
                "director",
                timing_label,
                fragment_id=fragment_id,
                interrupted=scope.interruption,
            ):
                yield event
        except Exception as exc:
            if scope.cut:
                logger.info("Agent tool=%s: call cut short: %s", log_name, exc)
                return
            # A failed call skips its fields but must not propagate: the remaining calls and the writer still run, like the
            # lorebook-select and state steps. Aborting the turn here would also skip persisting the finished reply.
            logger.exception("Agent tool=%s: call failed; skipping", log_name)
            yield {"type": "failure", "error": exc}
            return
    if scope.cut:
        logger.info("Agent tool=%s: cut short, discarding its output", log_name)
        return
    call.raw = json.dumps(resp, default=str)
    logger.info("Agent tool=%s output:\n%s", log_name, call.raw)
    call.parsed = parse_tool_calls(resp)
    if not call.parsed:
        logger.info("Agent tool=%s: model skipped", log_name)
    if keep is not None:
        for tc in call.parsed:
            if tc.get("name") == "direct_scene":
                tc["arguments"] = {k: v for k, v in tc.get("arguments", {}).items() if k in keep}


def _segments(scene_rows: Sequence[Mapping[str, Any]], between: Collection[str]) -> list[list[Mapping[str, Any]]]:
    """*scene_rows* split after each fragment a Judge point follows; one segment when there is none."""
    segments: list[list[Mapping[str, Any]]] = [[]]
    for row in scene_rows:
        segments[-1].append(row)
        if row["id"] in between:
            segments.append([])
    return segments


@dataclass(slots=True)
class DirectorResult:
    """Typed result of the director pass, yielded as the ``done`` event payload.

    Field names match ``TurnState`` (e.g. ``agent_raw``, ``extra_fields``) so
    the same name follows each value from the pass through to persistence.

    One-value state values the Director emitted ride ``extra_fields`` too;
    ``director_stage`` turns them into validated state changes.
    """

    active_moods: list[str] = field(default_factory=list)
    agent_raw: str = ""
    calls: list[ParsedToolCall] = field(default_factory=list)
    latency: int = 0
    extra_fields: dict = field(default_factory=dict)


def apply_tool_calls(
    tool_calls: Sequence[Mapping[str, Any]], current_moods: list[str], mood_ids: Collection[str]
) -> tuple[list[str], dict]:
    """Extract values from tool calls.

    Returns ``(moods, extra_fields)``. ``extra_fields`` holds all ``direct_scene`` args except moods. Moods are kept only when
    they name one of *mood_ids*, the fragments offered to the model. (Lorebook selection is handled separately by the
    ``select_lorebook`` step, not this tool.)
    """
    moods = list(current_moods)
    extra_fields: dict = {}

    for tc in tool_calls:
        args = tc.get("arguments", {})
        if tc["name"] == "direct_scene":
            raw_moods = args.get("moods")
            moods = [m for m in raw_moods if isinstance(m, str)] if isinstance(raw_moods, list) else []
            if unknown := [m for m in moods if m not in mood_ids]:
                logger.info("direct_scene: dropped unknown moods %s", unknown)
                moods = [m for m in moods if m in mood_ids]
            extra_fields = {k: v for k, v in args.items() if k != "moods" and keeps_director_value(k, v)}

    return (moods, extra_fields)


async def director_pass(
    client: LLMClient,
    base: CachedBase,
    user_message: str,
    settings: Settings,
    director: BranchBaseline,
    mood_fragments: Sequence[Mapping[str, Any]],
    interactive_fragments: Sequence[Mapping[str, Any]],
    enabled_tools: Mapping[str, bool],
    macros: Macros,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    *,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    lorebook_block: str = "",
    looked_up: str = "",
    progressive_state: dict | None = None,
    state_block: str = "",
    opening_rulings: Sequence[tuple[str, str]] = (),
    speaker_keys: str = "",
    resting: frozenset[str] = frozenset(),
    timing_entries: list[GenerationTimingRow] | None = None,
    judge: DirectorJudge | None = None,
    run_middle: MiddleRun | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Yield reasoning deltas, a ``failure`` per failed call and an ``event`` per Judge point event, then one done event with
    DirectorResult.

    Speaker keys and decision guidance belong only in the trailing request, never cached schema properties. One-value state
    fields among *interactive_fragments* ride the last request, so they are set with the whole scene and every ruling in
    view. *run_middle* runs *judge*'s middle points; their rulings reach every later request's decided list.
    """
    active_moods = director["active_moods"]
    mood_ids = {fragment["id"] for fragment in mood_fragments}
    if attachments is None:
        attachments = []

    extra_fields: dict = {}
    all_calls: list[ParsedToolCall] = []
    last_raw = ""

    tool_names = [n for n, on in enabled_tools.items() if on and n in DIRECTOR_LOOP_TOOL_NAMES]

    if not tool_names:
        yield {"type": "done", "result": DirectorResult(active_moods=active_moods)}
        return

    # The tools blob is resolved once into the shared base; the director reads it
    # rather than rebuilding it, so it cannot drift from the writer/editor blobs.
    tool_schemas = list(base.tools)

    logger.info(
        "Director pass: tools included=%s",
        (json.dumps([s["function"]["name"] for s in tool_schemas]) if tool_schemas else "[]"),
    )

    per_fragment_on = bool(settings.get("director_individual_fragments", 0))

    # Prepended to direct_scene prompts as "___"-fenced sections (like the lorebook), so the director decides the scene with the
    # world facts and the saved state it receives in view.
    lorebook_prefix = ("___\n\n" + headed_lorebook(lorebook_block) + "\n\n") if lorebook_block else ""
    # Agentic Answers are facts to plan with, not rulings to follow, so they stand with the lore rather than in the plan.
    if looked_up:
        lorebook_prefix += "___\n\n" + looked_up + "\n\n"
    notes_prefix = ("___\n\n" + state_block + "\n\n") if state_block else ""

    scene_rows = [fragment for fragment in interactive_fragments if fragment.get("field_type") != STATE_FIELD_TYPE]
    riding_rows = [fragment for fragment in interactive_fragments if fragment.get("field_type") == STATE_FIELD_TYPE]
    riding = [fragment for fragment in riding_rows if fragment["id"] not in resting]
    points = judge or DirectorJudge()
    passed: set[str] = set()
    plan = _PlanSoFar()
    # The opening point's rulings stand ahead of the first Director fragment, so they open the plan every step and Judge
    # point reads, the way a later ruling joins it at its fragment's place.
    plan.add_rulings(opening_rulings)
    call_params = {**extract_hyperparams(settings, lane="agent"), **reasoning_cfg(reasoning_on, reasoning_prefill)}

    def rolled(values: Mapping[str, Any]) -> dict[str, Any]:
        return {fid: _resolve_random_in_value(value, macros, f"director:{fid}") for fid, value in values.items()}

    t0 = time.monotonic()
    for name in tool_names:
        # Stop, or a Skip of the whole Director stage; a skipped call only ends itself.
        if client.is_cut:
            break
        tool_schema = next((s for s in tool_schemas if s["function"]["name"] == name), None)
        # Only the group driver widens direct_scene with a speaking plan, so its
        # presence in the schema is what says "this turn schedules speakers".
        scene_fields = tool_schema["function"]["parameters"]["properties"] if name == "direct_scene" and tool_schema else {}
        plans_speakers = _SPEAKING_PLAN_FIELD in scene_fields
        if name == "direct_scene" and per_fragment_on and (interactive_fragments or plans_speakers):
            # One forced call per fragment, each shown the values already chosen this turn so later fragments build on earlier
            # ones. Moods and the one-value state fields are resolved last, in a call of their own, so they fit the scene
            # already directed (that step is shown the decided fields).
            stages = [*scene_rows, *([SPEAKING_PLAN_STAGE] if plans_speakers else []), None]
            total = sum(1 for stage in stages if stage is None or stage["id"] not in resting)
            made = 0
            for stage in stages:
                if client.is_cut:
                    break
                if stage is None or stage["id"] not in resting:
                    target = stage["id"] if stage else "moods"
                    step_label = _fragment_label(stage) if stage else "Moods"
                    made += 1
                    keep = {stage["id"]} if stage else {"moods", *(fragment["id"] for fragment in riding)}
                    step_tail = build_director_scene_step_prompt(
                        user_message,
                        active_moods,
                        mood_fragments,
                        tool_schema=tool_schema,
                        target_fragment=stage,
                        decided_fields=plan.decided,
                        cast_instruction=(
                            speaking_plan_instruction(speaker_keys)
                            if speaker_keys and stage is not None and stage["id"] == _SPEAKING_PLAN_FIELD
                            else ""
                        ),
                        resting=resting,
                        value_fields=riding if stage is None else (),
                        value_priors=progressive_state,
                        questions=points.visible_questions(passed),
                    )
                    step_tail = lorebook_prefix + notes_prefix + step_tail
                    content = build_multimodal_content(step_tail, attachments)
                    trailing = [{"role": "user", "content": content}]
                    step_schema = (
                        _step_schema(
                            tool_schema,
                            keep,
                            [stage] if stage else riding,
                            required=() if stage else [fragment["id"] for fragment in riding if fragment.get("required")],
                        )
                        if tool_schema
                        else None
                    )
                    call = _Call()
                    async for event in _forced_call(
                        call,
                        client,
                        base,
                        "direct_scene",
                        trailing,
                        json_schema=step_schema,
                        keep=keep,
                        call_params=call_params,
                        kv_tracker=kv_tracker,
                        timing_entries=timing_entries,
                        timing_label=step_label,
                        log_name=f"direct_scene target={target}",
                        fragment_id=target,
                        step=_step_event([step_label], index=made, total=total),
                    ):
                        yield event
                    last_raw = call.raw or last_raw
                    if parsed := call.parsed:
                        all_calls.extend(parsed)
                        if stage is None:
                            # Reuse the shared unpacker so moods behave exactly as in the combined call.
                            active_moods, values = apply_tool_calls(parsed, active_moods, mood_ids)
                            extra_fields.update(rolled(values))
                        else:
                            args = next((tc.get("arguments", {}) for tc in parsed if tc.get("name") == "direct_scene"), {})
                            val = args.get(stage["id"])
                            if keeps_director_value(stage["id"], val):
                                val = _resolve_random_in_value(val, macros, f"director:{stage['id']}")
                                extra_fields[stage["id"]] = val
                            plan.add_field(stage, val)
                if stage is not None:
                    passed.add(stage["id"])
                if run_middle is not None and stage is not None and stage["id"] in points.between and not client.is_cut:
                    # The Moods call always follows, and announces itself.
                    async for event in _ask_judge(
                        run_middle, stage["id"], plan, filled=bool(extra_fields.get(stage["id"])), resume=False
                    ):
                        yield event
            continue
        # An answer for later Director fields requires a boundary. Writer-only waits can read the same
        # snapshot after a combined call, as its values are added to the plan in fragment order.
        segments = _segments(scene_rows, points.splits) if name == "direct_scene" else [[]]
        for index, segment in enumerate(segments):
            if client.is_cut:
                break
            last = index == len(segments) - 1
            live_rows = [*(fragment for fragment in segment if fragment["id"] not in resting), *(riding if last else [])]
            if live_rows or last:
                # The blob offers every defined fragment; the call is shown, narrowed to,
                # and credited with only this segment's enabled ones that are not resting.
                live_schema = (
                    _live_direct_scene_schema(tool_schema, live_rows, fills_moods=last)
                    if name == "direct_scene" and tool_schema
                    else tool_schema
                )
                live_fields = set(live_schema["function"]["parameters"]["properties"]) if live_schema else set()
                elsewhere = [
                    fragment["id"]
                    for fragment in (*scene_rows, *riding)
                    if fragment["id"] not in resting and fragment["id"] not in live_fields
                ]
                tool_tail = build_director_tool_prompt(
                    name,
                    user_message,
                    active_moods,
                    mood_fragments,
                    interactive_fragments=[*segment, *(riding_rows if last else [])],
                    progressive_state=progressive_state,
                    tool_schema=live_schema,
                    cast_instruction=speaking_plan_instruction(speaker_keys) if speaker_keys and last else "",
                    resting=resting,
                    # Moods and the speaking plan wait for the last segment, which the request says on its own.
                    unavailable_fields=[
                        key
                        for key in scene_fields
                        if key not in live_fields
                        and key not in elsewhere
                        and (last or key not in ("moods", _SPEAKING_PLAN_FIELD))
                    ],
                    elsewhere_fields=elsewhere,
                    decided_fields=plan.decided,
                    fills_moods=last,
                    questions=points.visible_questions(passed),
                )
                tail = lorebook_prefix + (notes_prefix if name == "direct_scene" else "") + tool_tail
                content = build_multimodal_content(tail, attachments)
                trailing: list[ChatMessage] = [{"role": "user", "content": content}]
                call = _Call()
                async for event in _forced_call(
                    call,
                    client,
                    base,
                    name,
                    trailing,
                    json_schema=live_schema["function"]["parameters"] if live_schema else None,
                    # A value for a field the call was not offered live (disabled, resting or another segment's) is dropped
                    # from the record as well as from the result.
                    keep=live_fields if live_schema else None,
                    call_params=call_params,
                    kv_tracker=kv_tracker,
                    timing_entries=timing_entries,
                    timing_label=(
                        (
                            "Scene fragments (combined)"
                            if len(segments) == 1
                            else f"Scene fragments ({index + 1}/{len(segments)})"
                        )
                        if name == "direct_scene"
                        else name
                    ),
                    log_name=name,
                    # Announced even with no fragment to name, so the call's own scope is skippable from its start.
                    step=_step_event([_fragment_label(fragment) for fragment in live_rows] if name == "direct_scene" else []),
                ):
                    yield event
                last_raw = call.raw or last_raw
                if parsed := call.parsed:
                    all_calls.extend(parsed)
                    moods, new_extra = apply_tool_calls(parsed, active_moods, mood_ids)
                    if last:
                        active_moods = moods
                    extra_fields.update(rolled(new_extra))
            for fragment in segment:
                fid = fragment["id"]
                passed.add(fid)
                if fid not in resting:
                    plan.add_field(fragment, extra_fields.get(fid))
                if run_middle is not None and fid in points.between and not client.is_cut:
                    async for event in _ask_judge(run_middle, fid, plan, filled=bool(extra_fields.get(fid))):
                        yield event

    yield {
        "type": "done",
        "result": DirectorResult(
            active_moods=active_moods,
            agent_raw=last_raw,
            calls=all_calls,
            latency=int((time.monotonic() - t0) * 1000),
            extra_fields=extra_fields,
        ),
    }


def _resolve_random_in_value(value: Any, macros: Macros, place: str) -> Any:
    """Resolve inline macros in a director-authored field value, fresh rolls.

    The director authored the value this turn, so a {{random}}/{{roll}} it emits re-rolls on every emission -- unlike fragment
    source text, whose picks are pinned in the per-conversation choice map. A {{pick}} stays fixed for the field (*place*).
    String values and all-string lists (array fields) are resolved, each item at its own place; anything else passes through
    untouched.
    """
    if isinstance(value, str):
        return resolve_inline(value, pick_seed=macros.at(place).seed)
    if isinstance(value, list) and all(isinstance(v, str) for v in value):
        return [resolve_inline(v, pick_seed=macros.at(f"{place}:{index}").seed) for index, v in enumerate(value)]
    return value


def state_event_payload(state: TurnState) -> StateData:
    """The ``state`` SSE payload: this turn's changes so far and what was refused."""
    return {
        "changes": [dict(event) for event in state.state_events],
        "rejected": list(state.state_report.get("rejected") or []),
        "dropped": list(state.state_report.get("dropped") or []),
    }


def apply_state_step_result(state: TurnState, result: StateStepResult, contract: StateContract) -> None:
    """Record one state step's validated changes on *state*, and fire their cooldowns."""
    state.state_events.extend(result.events)
    state.state_report.setdefault("rejected", []).extend(rejection.as_dict() for rejection in result.rejections)
    fired = {str(event["fragment_id"]) for event in result.events}
    cooldowns = {fragment.id: fragment.cooldown_turns for fragment in contract.fragments}
    state.fragment_cooldowns = cooldown.fire(state.fragment_cooldowns, fired, cooldowns)


async def director_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    director: BranchBaseline,
    mood_fragments: Sequence[Mapping[str, Any]],
    guidance_fragments: Sequence[Mapping[str, Any]],
    direct_scene_fragments: Sequence[Mapping[str, Any]],
    state_contract: StateContract,
    attachments: Sequence[Mapping[str, Any]],
    kv_tracker: KVCacheTracker,
    lorebook: LorebookTurn,
    macros: Macros,
    speaker_keys: str = "",
    judge: DirectorJudge | None = None,
    lookups: TurnLookups | None = None,
) -> AsyncIterator[CoreTurnEvent]:
    """Prepare and run the Director, apply before-Writer state updates, then build injection and lorebook blocks. Stop skips
    remaining assembly.

    *guidance_fragments* are the Director fields and decisions in list order, the order Scene Guidance shows their values and
    rulings in; direct_scene_fragments also carry one-value state fields. Update state_view in place and route each ruling
    only to its configured passes. *judge*'s middle points run between Director fragments, and its closing point reads the
    finished plan and may add Writer rulings before the Writer's Scene Guidance is assembled from *state*.

    *lookups* are the turn's agentic runs: those the Director reads are awaited before it starts, the rest just before the
    Writer's Scene Guidance, which shows each Answer at its fragment's place. The plan the Judge and the state step read leaves
    Answers out, since a decision's record keeps its Situation and is exported with the chat.
    """
    if lookups is not None:
        async for event in lookups.before_director(state, cfg.agent_lane.client.abort_token):
            yield event
        if cfg.agent_lane.client.is_aborted:
            return
    prior_cooldowns = director.get("fragment_cooldowns") or {}
    resting = cooldown.blocked(prior_cooldowns)
    view = state.state_view

    # The Director updates these one-value fields through direct_scene. As their updater it always sees their current value, in
    # the request's own lines; the injected block carries only what Inject sends it, less those same fields.
    updating = [fragment for fragment in state_contract.director_values() if fragment.id not in resting]
    updating_ids = {fragment.id for fragment in updating}
    prior_values = {
        fragment.id: value_text(view.active(fragment.id))
        for fragment in state_contract.director_values()
        if view.active(fragment.id)
    }
    director_block = render_state_body(
        [fragment for fragment in state_contract.to_director() if fragment.id not in updating_ids], view
    )
    director_block = macros.at("director_state").resolve_message(director_block) if director_block else ""

    run_middle = partial(judge.middle, state) if judge is not None and judge.middle is not None and judge.between else None
    has_director_loop_tools = any(cfg.active_tools.get(n, False) for n in DIRECTOR_LOOP_TOOL_NAMES)
    if cfg.agent_on and has_director_loop_tools:
        # The whole Director stage is one skippable step, and each of its calls a sub-step inside it. A Skip of either keeps
        # the calls that finished and goes on with the assembly below, which the Writer needs whatever the Director decided.
        with cfg.agent_lane.client.abort_token.skippable("director"):
            yield {"event": "director_start"}
            async for event in director_pass(
                cfg.agent_lane.client,
                cfg.agent_lane.base,
                state.user_message,
                settings,
                director,
                mood_fragments,
                direct_scene_fragments,
                cfg.active_tools,
                macros=macros,
                attachments=attachments,
                kv_tracker=kv_tracker,
                reasoning_on=cfg.director_reasoning_on,
                reasoning_prefill=cfg.director_reasoning_prefill,
                lorebook_block=lorebook.block,
                looked_up=lookups.for_director() if lookups is not None else "",
                progressive_state=prior_values,
                state_block=director_block,
                opening_rulings=state.director_opening_rulings,
                speaker_keys=speaker_keys,
                resting=resting,
                timing_entries=state.latency_breakdown,
                judge=judge,
                run_middle=run_middle,
            ):
                if event["type"] == "reasoning":
                    yield {"event": "reasoning", "data": {"pass": "director", "delta": state.add_reasoning("director", event)}}
                elif event["type"] == "failure":
                    yield step_failure_warning(event["error"], "director", stage=STAGE_DIRECTOR)
                elif event["type"] == "event":
                    yield event["event"]
                elif event["type"] == "done":
                    result: DirectorResult = event["result"]
                    state.active_moods = result.active_moods
                    state.agent_raw = result.agent_raw
                    state.calls = result.calls
                    state.latency = result.latency
                    state.extra_fields = result.extra_fields

    # Bail out if stop was clicked during the director pass: skip style injection, director_done, and the writer-lorebook
    # computation, exactly as before. The orchestrator's own post-stage abort check then halts the pipeline before the writer.
    # The writer and agent clients share one abort token, so checking either is equivalent. A Skip is not a stop: the assembly
    # below runs on the calls that finished.
    if cfg.agent_lane.client.is_aborted:
        return

    # Disabled Direction has no turn moods to report or fire cooldowns for.
    direct_scene_enabled = cfg.agent_on and bool(cfg.active_tools.get("direct_scene", False))
    if not direct_scene_enabled:
        state.active_moods = []

    # Cooldowns are a volatile per-turn constraint: the schema remains stable, and anything the model returned for a resting
    # fragment is rejected here. A resting state fragment keeps -- and still injects -- its saved value.
    state.active_moods = [fragment_id for fragment_id in state.active_moods if fragment_id not in resting]
    state.extra_fields = {fragment_id: value for fragment_id, value in state.extra_fields.items() if fragment_id not in resting}
    # A one-value state field fires only when it actually changes, which the
    # state changes below decide; an echoed or rejected value does not.
    riding_ids = {fragment.id for fragment in state_contract.director_values()}
    fired = [*state.active_moods, *(fid for fid in state.extra_fields if fid not in riding_ids)]
    state.fragment_cooldowns = cooldown.advance(prior_cooldowns, fired, [*mood_fragments, *direct_scene_fragments])

    # Its own forced select_lorebook call, independent of direct_scene, so agentic lorebook works whether or not the Director's
    # scene-direction tool is enabled. Runs before director_done so its picks ride state.calls into the inspector/log.
    if lorebook.agentic:
        # A skipped selection selects nothing, like a failed one.
        with cfg.agent_lane.client.abort_token.skippable("lorebook") as lorebook_scope:
            yield {"event": "step_start", "data": {"step": "lorebook"}}
            async for event in timed_events(
                lorebook_select_step(
                    cfg.agent_lane.client,
                    cfg.agent_lane.base,
                    settings=settings,
                    catalog=lorebook.catalog,
                    user_message=state.user_message,
                    entries=lorebook.entries,
                    kv_tracker=kv_tracker,
                    reasoning_on=cfg.director_reasoning_on,
                    reasoning_prefill=cfg.director_reasoning_prefill,
                ),
                state.latency_breakdown if lorebook.catalog else None,
                "lorebook",
                "Selection",
                interrupted=lorebook_scope.interruption,
            ):
                if event["type"] == "reasoning":
                    yield {"event": "reasoning", "data": {"pass": "director", "delta": state.add_reasoning("director", event)}}
                elif event["type"] == "failure":
                    yield step_failure_warning(event["error"], "lorebook", stage=STAGE_DIRECTOR)
                elif event["type"] == "done":
                    sel: LorebookSelectResult = event["result"]
                    state.selected_lorebook_entries = sel.selected
                    # Append to the turn's calls so the picks stay visible in the conversation log / inspector.
                    state.calls = [*state.calls, *sel.calls]

    # Style injection
    # {{random}} in fragment text resolves against the per-conversation choice map (state.macro_choices, persisted with director
    # state): the first turn rolls and records, later turns reuse the stored pick, so a fragment stays fixed for the
    # conversation even though its source row is global.
    inj_mood_fragments: Sequence[Mapping[str, Any]] = mood_fragments
    if direct_scene_enabled:
        renderable = set(state.active_moods) | set(director["active_moods"])
        inj_mood_fragments = resolve_mood_fragment_randoms(mood_fragments, renderable, state.macro_choices)

    # The Director's one-value state fields become validated state changes. An omitted or empty field keeps its value; a value
    # of the wrong shape is rejected and reported rather than coerced.
    state_ops: list[StateOp] = []
    shape_rejections: list[StateRejection] = []
    for fragment in updating:
        value = state.extra_fields.get(fragment.id)
        if value is None:
            continue
        if isinstance(value, str):
            state_ops.append(StateOp("set", fragment.id, text=value))
        else:
            shape_rejections.append(StateRejection(fragment.id, "set", "malformed", f"{fragment.label} takes one text value."))
    if state_ops or shape_rejections:
        events, rejections = plan_state_ops(state_ops, {f.id: f for f in updating}, view, source="agent")
        apply_state_step_result(state, StateStepResult(events, [*shape_rejections, *rejections]), state_contract)
        yield {"event": "state", "data": state_event_payload(state)}

    scene_ids = {
        fragment["id"] for fragment in guidance_fragments if is_director_fragment(str(fragment.get("field_type") or ""))
    }
    scene_extra = {fid: value for fid, value in state.extra_fields.items() if fid in scene_ids}
    # A mood suppressed by its cooldown is resting, not deliberately deactivated. Keep its negative prompt for ordinary Director
    # removals, but do not emit it merely because cooldown enforcement filtered the mood out this turn.
    prior_moods = [fragment_id for fragment_id in director["active_moods"] if fragment_id not in resting]

    def guidance_body(
        target: Literal["director", "writer"], *, moods: bool = True, answers: Mapping[str, str] = MappingProxyType({})
    ) -> str:
        """The Scene Guidance body as *target* reads it: the plan with the rulings routed to it and *answers*, each at its
        place."""
        evaluations = stored_evaluations(state.decision_evaluations)
        phase = {OPENING: -1, CLOSING: 1}
        ranks = {row["fragment_id"]: phase.get(recorded_point(row), 0) for row in evaluations}
        # Stable within each place: opening decisions across all sources, fields and middle decisions, then closing.
        ordered = sorted(guidance_fragments, key=lambda row: ranks.get(row["id"], 0))
        return macros.at("scene_guidance").resolve_message(
            compute_style_injection_block(
                state.active_moods if moods else [],
                prior_moods if moods else [],
                inj_mood_fragments if moods else [],
                ordered,
                direct_scene_enabled,
                scene_extra,
                {**decision_lines(evaluations, target), **answers},
            )
        )

    # The Director's side reads the plan with the rulings it built on: the before-Writer state step and the closing Judge.
    plan = guidance_body("director")

    # Multiple-entry fields updated before the Writer reflect on the scene
    # direction just set, so they need an active scene-direction step.
    before_writer = [fragment for fragment in state_contract.before_writer_tool() if fragment.id not in resting]
    if before_writer and direct_scene_enabled and not cfg.agent_lane.client.is_aborted:
        questions = question_block(judge.visible_questions(finished=True)) if judge else ""
        async for event in state_step(
            cfg.agent_lane.client,
            cfg.agent_lane.base,
            settings=settings,
            fragments=before_writer,
            view=view,
            placement="before_writer",
            known_ids=offered_state_ids(cfg.agent_lane.base),
            scene_direction="\n\n".join(part for part in (headed_scene_guidance(plan), questions) if part),
            user_message=state.user_message,
            kv_tracker=kv_tracker,
            reasoning_on=cfg.director_reasoning_on,
            reasoning_prefill=cfg.director_reasoning_prefill,
            timing_entries=state.latency_breakdown,
        ):
            if event["type"] == "step":
                yield {"event": "step_start", "data": event["data"]}
            elif event["type"] == "reasoning":
                yield {"event": "reasoning", "data": {"pass": "director", "delta": state.add_reasoning("director", event)}}
            elif event["type"] == "failure":
                yield step_failure_warning(event["error"], "state", stage=STAGE_DIRECTOR)
            elif event["type"] == "done":
                step_result: StateStepResult = event["result"]
                apply_state_step_result(state, step_result, state_contract)
                if step_result.events or step_result.rejections:
                    yield {"event": "state", "data": state_event_payload(state)}
        if cfg.agent_lane.client.is_aborted:
            return

    if judge is not None and judge.closing is not None:
        async for event in judge.closing(state, plan):
            yield event
        if cfg.agent_lane.client.is_aborted:
            return
    lines, texts = {}, {}
    if lookups is not None:
        async for event in lookups.before_writer(state, cfg.agent_lane.client.abort_token):
            yield event
        if cfg.agent_lane.client.is_aborted:
            return
        lines, texts = lookups.for_writer()
    guidance = guidance_body("writer", answers=lines)
    # The Answers go in after the macros are resolved, and only where the text is sent or shown.
    state.scene_guidance = fill_answers(guidance, texts)

    # The Writer's state block rides its Scene Direction whenever a fragment injects into the Writer -- independent of
    # direct_scene and of whether updates are on -- and includes this turn's before-Writer changes, a changed one-value field
    # rendering as ``old -> new``.
    writer_block = render_state_body(state_contract.to_writer(), view, prior=state.state_prior)
    state_text = macros.at("state").resolve_message(writer_block) if writer_block else ""
    state.writer_state_block = state_text

    def injection_block(body: str) -> str:
        block = headed_scene_guidance(body)
        if writer_block:
            block = (block + "\n\n" + state_text).strip()
        return block

    state.inj_block = injection_block(guidance)
    # The Inspector can hide the mood prompts, which the user picked and can already read. None when no mood prompt rendered.
    without_moods = injection_block(guidance_body("writer", moods=False, answers=lines))
    state.inj_block_without_moods = without_moods if without_moods != state.inj_block else None

    yield {
        "event": "director_done",
        "data": {
            "active_moods": state.active_moods,
            "injection_block": fill_answers(state.inj_block, texts),
            "injection_block_without_moods": (
                fill_answers(state.inj_block_without_moods, texts) if state.inj_block_without_moods is not None else None
            ),
            "tool_calls": state.calls,
            "agent_latency_ms": state.latency,
            "extra_fields": state.extra_fields,
            "fragment_cooldowns": state.fragment_cooldowns,
        },
    }

    yield latency_event(state)

    # The writer's lorebook block, computed once from the per-turn bundle. In substring mode this reuses the keyword-scanned
    # block already built up front; in agentic mode it contains only the Director's selection. Constants are carried separately
    # by the system prefix or depth block.
    state.writer_lorebook_block = lorebook.writer_block(state.selected_lorebook_entries, macros)
