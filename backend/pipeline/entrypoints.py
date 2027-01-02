"""Public turn handlers and the shared generation driver."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from contextlib import nullcontext
from dataclasses import dataclass, replace
from typing import Any

from .. import database as db
from ..core import Macros, card_description, card_personality, resolve_inline
from ..inference import AbortToken, CachedBase, DecisionCancelled, KVCacheTracker, SkipTarget, TextCallRecord
from ..inference.gpu_swap import turn_hold
from ..prompting import continue_context_mode, prefix_cache_shape, prefix_is_speaker_scoped
from ..workflows.enablement import pipeline_needs_history_bytes
from .cast import choose_speakers
from .config import resolve_pipeline_config
from .context import PipelineContext, TurnSetup, build_turn_prefix, enabled_moods, load_pipeline_context, prepare_turn
from .events import CoreTurnEvent, HookEvent, PublicTurnEvent, SpeakerPlanItem
from .failures import STAGE_JUDGE, STAGE_SAVE, STAGE_WRITER, describe_failure, mark_stage, reported_once, stage_of, staged
from .orchestrator import open_turn_state, run_director_stage, run_pipeline, starting_state_view
from .passes.director import DirectorJudge, cooldown
from .passes.judge import (
    CLOSING,
    JudgePlan,
    JudgePoint,
    JudgeResult,
    JudgeTurn,
    build_snapshot,
    card_snapshots,
    decision_cooldown_baseline,
    judge_pass,
    state_text,
    stored_evaluations,
)
from .passes.writer import continue_pass, raw_continue_pass
from .persistence import consume_pipeline, conversation_log_writer
from .predicates import agent_enabled
from .state import TurnState, empty_state_report
from .tools import DIRECTOR_LOOP_TOOL_NAMES
from .turn_plan import (
    ExchangeCursor,
    advance_exchange,
    continued_history,
    exchange_decision_input,
    exchange_frame,
    exchange_history,
    latest_user_id,
    lookup_input,
    new_exchange_id,
    next_turn_index,
    place_turn,
    plan_speaker,
    regen_history_parent_id,
    sibling_exchange_ids,
    steered_history,
)

logger = logging.getLogger(__name__)


def _sent_as(ctx: PipelineContext) -> tuple[int | None, str | None]:
    persona = ctx.active_persona
    return (persona["id"], persona["name"]) if persona else (None, None)


def _group_pin_error(ctx: PipelineContext, pinned_speaker_id: str | None) -> str | None:
    """Return an error when a group pin names no member."""
    if not ctx.cast.grouped:
        return None
    eligible = [member for member in ctx.group_members if not member.get("muted")]
    if pinned_speaker_id and not any(member["id"] == pinned_speaker_id for member in eligible):
        return "Pinned speaker is not active and unmuted"
    return None


# ===============================================================================
# Shared turn driver + regenerate helpers
# ===============================================================================


async def _run_turn_handler(
    conversation_id: str,
    abort_token: AbortToken | None,
    body: Callable[[PipelineContext], AsyncIterator[PublicTurnEvent]],
    *,
    log_label: str,
) -> AsyncIterator[PublicTurnEvent]:
    """Shared wrapper for the public turn handlers.

    Loads the pipeline context, guards the missing-conversation case, and converts any pipeline exception into the terminal SSE
    error event -- one place defines the error wire contract for every handler. The payload is ``describe_failure``'s dict, so
    the provider's own sentence survives to the browser instead of being replaced by a constant (see failures.py). Failures a
    step survived arrive as ``warning`` events, thinned by ``reported_once``.

    After each event it announces, with ``skippable``, whenever the steps a Skip may target changed.
    """
    try:
        ctx = await load_pipeline_context(conversation_id, abort_token=abort_token)
        if ctx is None:
            yield {"event": "error", "data": "Conversation not found"}
            return
        token = ctx.client.abort_token
        announced: list[SkipTarget] = []
        # Held for the whole turn, so a ComfyUI render never slips into the gap between two passes.
        async with turn_hold():
            try:
                async for event in reported_once(body(ctx), token):
                    yield event
                    # The pipeline is suspended at this event, so the open scopes are exactly those around it.
                    if event.get("event") not in ("done", "error") and (targets := token.skip_targets()) != announced:
                        announced = targets
                        yield {"event": "skippable", "data": {"scopes": targets}}
            finally:
                # Here, in the generator the stream itself closes: one closed deeper down settles only after the chat is released.
                await ctx.lookups.close()
    except Exception as e:
        # A call the stop cut short can fail on the way out; the stop is its own
        # explanation. A reply that could not be saved still is not.
        if abort_token is not None and abort_token.is_aborted and stage_of(e) != STAGE_SAVE:
            logger.info("%s ended by stop: %s", log_label, e, exc_info=True)
            yield {"event": "done"}
            return
        logger.exception("%s error", log_label)
        yield {"event": "error", "data": describe_failure(e)}


def _judge_turn(
    ctx: PipelineContext,
    *,
    history: Sequence[Mapping[str, Any]],
    current_request: str,
    macros: Macros,
    anchor_message_id: int | None,
    pre_writer_on: bool,
) -> JudgeTurn:
    """The turn's decisions over one frozen snapshot, before it is split into its Judge points.

    Decisions are Pre-Writer fragments: with that switch off the turn asks none, so it has none to place either.
    """
    snapshot = build_snapshot(
        history=history,
        current_request=current_request,
        macros=macros,
        scope="group" if ctx.cast.grouped else "solo",
        speaker_names=ctx.speaker_names,
        scripts=ctx.card_scripts,
        speaker_scripts=ctx.speaker_scripts,
        description=None if ctx.cast.grouped else card_description(ctx.card),
        personality=None if ctx.cast.grouped else card_personality(ctx.card),
        anchor_message_id=anchor_message_id,
        state=state_text(ctx.state_contract.fragments, macros, starting_state_view(ctx.director)),
    )
    return JudgeTurn(
        snapshot=snapshot,
        card_snapshots=card_snapshots(snapshot, ctx.cast.members) if ctx.cast.grouped else {},
        candidates=ctx.decision_candidates if pre_writer_on else (),
        config=ctx.judge_config,
        prior_cooldowns=ctx.director.get("decision_cooldowns") or {},
        replay_records=tuple(ctx.director.get("decision_replay") or ()),
        invalid=ctx.invalid_decisions if pre_writer_on else (),
        plan=ctx.judge_plan if pre_writer_on else JudgePlan(),
    )


async def _run_judge(
    ctx: PipelineContext, turn: JudgeTurn, *, before: JudgeResult | None = None
) -> AsyncIterator[CoreTurnEvent | JudgeResult]:
    """Run one Judge pass and end on its result; *before* is the turn's earlier pass, which the result and its event include.

    A stop, or a Skip of this Judge point, ends on *before*, or on the unchanged cooldowns when there is no earlier pass; after
    a Skip the turn goes on.
    """
    has_work = bool(turn.candidates or turn.invalid)
    with ctx.client.abort_token.skippable("judge") if has_work else nullcontext():
        if has_work:
            yield {"event": "step_start", "data": {"step": "judge"}}
        try:
            result = await judge_pass(turn, abort=ctx.client.abort_token)
        except DecisionCancelled:
            logger.info("Judge pass cancelled by stop or skip")
            yield before if before is not None else JudgeResult(cooldowns=dict(turn.prior_cooldowns))
            return
    if before is not None:
        result = before.followed_by(result)
    if has_work:
        yield {"event": "decisions", "data": result.as_event_data()}
    yield result


async def _first_judge_pass(
    ctx: PipelineContext, freeze: Callable[[], JudgeTurn], committed: JudgeResult | None
) -> AsyncIterator[CoreTurnEvent | JudgeTurn | JudgeResult]:
    """Freeze the turn's decisions, yield them for the later Judge points, then run the opening one.

    Freezing runs inside the Judge's stage, so a failure building the snapshot is labelled the Judge's.
    """
    turn = freeze()
    yield turn
    if committed is not None:
        result = committed.restricted_to(turn.plan.by_decision.keys())
        if result.evaluations or result.skipped:
            yield {"event": "decisions", "data": result.as_event_data()}
        yield result
        return
    async for ev in _run_judge(ctx, turn.opening()):
        yield ev


def _director_judge(ctx: PipelineContext, opened: _OpenedTurn) -> DirectorJudge | None:
    """The Judge points after the opening one for *opened*, each folding into the state later steps read; None when there
    are none to run.

    A committed exchange result already holds every point's outcomes, which earlier speakers wrote from, so it is never
    judged again: a Director run over it gets its middle rulings at their places instead.
    """
    turn, opening, macros = opened.judge_turn, opened.judge, ctx.macros
    order = list(turn.plan.by_decision)
    previews = opening.questions(turn)
    if not opening.inherited:
        resting = cooldown.blocked(ctx.director.get("fragment_cooldowns") or {})
        updates = (*ctx.state_contract.director_values(), *ctx.state_contract.before_writer_tool())
        previews.update(turn.waiting_questions(resting, state_may_change=any(field.id not in resting for field in updates)))
    questions = tuple(previews[fid] for fid in order if fid in previews)
    splits = frozenset(q.point.after for q in questions if q.splits)
    if opening.inherited:
        settled = opening.rulings_after(order)

        async def replay(state: TurnState, after: str, plan_so_far: str, filled: bool) -> AsyncIterator[Any]:
            yield tuple(settled.get(after, ()))

        return DirectorJudge(between=splits, splits=splits, questions=questions, middle=replay)
    turn = replace(turn, previewed_questions=previews)
    between = turn.plan.waits_after | splits
    closes = CLOSING in turn.plan.asked.values()
    if not between and not closes and not questions:
        return None
    result = opening

    async def ask(
        state: TurnState, point: JudgePoint, scene_guidance: str, judged_state: str | None, *, plan_missing: bool = False
    ) -> AsyncIterator[CoreTurnEvent]:
        nonlocal result
        later = turn.at(point, scene_guidance, judged_state, plan_missing=plan_missing)
        if later is None:
            return
        async for ev in staged(STAGE_JUDGE, _run_judge(ctx, later, before=result)):
            if isinstance(ev, JudgeResult):
                result = ev
                ev.apply_to(state)
            else:
                yield ev

    async def middle(state: TurnState, after: str, plan_so_far: str, filled: bool) -> AsyncIterator[Any]:
        async for ev in ask(
            state, JudgePoint("middle", after), macros.resolve_prompt(plan_so_far), None, plan_missing=not filled
        ):
            yield ev
        # Every ruling at this place, whether the Judge was asked here or with the opening point.
        yield tuple(result.rulings_after(order).get(after, ()))

    async def closing(state: TurnState, plan: str) -> AsyncIterator[CoreTurnEvent]:
        judged_state = state_text(ctx.state_contract.fragments, macros, state.state_view, state.state_prior)
        async for ev in ask(state, CLOSING, plan, judged_state):
            yield ev

    return DirectorJudge(
        between=between,
        splits=splits,
        questions=questions,
        middle=middle,
        closing=closing if closes else None,
    )


def _committed_exchange_decisions(
    history: Sequence[Mapping[str, Any]], parent_message_id: int | None, exchange_id: str | None
) -> JudgeResult | None:
    """Return the committed result when the parent belongs to this exchange."""
    if exchange_id is None or parent_message_id is None:
        return None
    parent = next((row for row in reversed(history) if row.get("id") == parent_message_id), None)
    if parent is None or parent.get("role") != "assistant" or str(parent.get("exchange_id") or "") != exchange_id:
        return None
    return JudgeResult.committed(db.decision_evaluations_of(parent), parent.get("decision_cooldowns") or {})


async def _load_fragment_state(
    ctx: PipelineContext, conversation_id: str, path: Sequence[Mapping[str, Any]], *, replacing: Mapping[str, Any] | None = None
) -> None:
    """Seed ``ctx.director`` with the branch's state-fragment state.

    ``fragment_state`` folds every event anchored on *path*, so the state is branch-correct. When the turn regenerates
    *replacing*, the user-made changes anchored on that reply ride along as ``state_carried``: the new reply is written with the
    correction, while the discarded reply's model-made changes are regenerated rather than copied.
    """
    ctx.director["fragment_state"] = await db.fold_path_state(conversation_id, [m["id"] for m in path])
    carried = await db.get_state_events_for_message(replacing["id"], sources={"user"}) if replacing else []
    ctx.director["state_carried"] = [dict(event) for event in carried]


async def _resolve_target(conversation_id: str, assistant_msg_id: int) -> Mapping[str, Any] | str:
    """Return the assistant target or a specific error for missing, foreign or non-assistant targets."""
    target = await db.get_message_by_id(assistant_msg_id)
    if not target or target["conversation_id"] != conversation_id:
        return "That message is no longer in this conversation — reload it"
    if target["role"] != "assistant":
        return "Only an assistant reply can be regenerated"
    return target


async def _resolve_target_and_parent(
    conversation_id: str, assistant_msg_id: int
) -> tuple[Mapping[str, Any], Mapping[str, Any]] | str:
    """Return (assistant target, parent) or the error from :func:`_resolve_target`, or a missing parent."""
    target = await _resolve_target(conversation_id, assistant_msg_id)
    if isinstance(target, str):
        return target
    parent_id = target["parent_id"]
    parent = await db.get_message_by_id(parent_id) if parent_id else None
    if not parent:
        return "Parent message not found"
    return target, parent


async def _prepare_regen_context(
    ctx: PipelineContext, conversation_id: str, target: Mapping[str, Any], parent_msg: Mapping[str, Any] | None
) -> tuple[Sequence[Mapping[str, Any]], Sequence[Mapping[str, Any]]]:
    """Load history and attachments for a regeneration, and reset the director.

    Resets the director's active moods and state fragments to the pre-turn baseline so the regenerated reply starts from the
    same state as the original, plus the user's corrections anchored on it. Returns ``(history, attachments)``; a root greeting
    (*parent_msg* None) has neither.
    """
    from_user = parent_msg is not None and parent_msg.get("role") == "user"
    history_parent_id = regen_history_parent_id(parent_msg)
    history = await db.get_path_to_leaf(conversation_id, history_parent_id) if history_parent_id is not None else []
    moods_before = await db.get_moods_before_turn(conversation_id, target["turn_index"] - 1)
    ctx.director["active_moods"] = enabled_moods(moods_before, ctx.mood_fragments)
    ctx.director["fragment_cooldowns"] = cooldown.branch_baseline(history)
    ctx.director["decision_cooldowns"] = decision_cooldown_baseline(
        history, before_exchange_id=str(target.get("exchange_id") or "") or None
    )
    ctx.director["decision_replay"] = stored_evaluations(db.decision_evaluations_of(target))
    # State folds through the parent even when *history* stops short of it: a correction the user anchored on the parent user
    # message (the leaf before this reply existed) is on this reply's path, exactly as on the first turn.
    state_path = [*history, parent_msg] if parent_msg is not None and from_user else history
    await _load_fragment_state(ctx, conversation_id, state_path, replacing=target)
    attachments = await db.get_user_attachments_for_message(parent_msg["id"]) if parent_msg is not None and from_user else []
    return history, attachments


@dataclass(frozen=True, slots=True)
class _OpenedTurn:
    """What :func:`_open_turn` settled: the frozen per-turn context and the decisions."""

    setup: TurnSetup
    judge: JudgeResult
    judge_turn: JudgeTurn


async def _open_turn(
    ctx: PipelineContext,
    conversation_id: str,
    *,
    history: Sequence[Mapping[str, Any]],
    last_user_message: str,
    lorebook_messages: Sequence[Mapping[str, Any]],
    decision_history: Sequence[Mapping[str, Any]],
    decision_request: str,
    decision_anchor: int | None,
    lookup: tuple[Sequence[Mapping[str, Any]], str, int | None],
    committed: JudgeResult | None = None,
) -> AsyncIterator[PublicTurnEvent | _OpenedTurn]:
    """Freeze the turn's context, then settle its decisions, for either driver.

    *lookup* is what the agentic fragments look things up for (see ``lookup_input``); they start here and run beside what follows.
    *committed* is a result an earlier reply of the same exchange already persisted; it is re-announced rather than re-judged.
    Ends without an ``_OpenedTurn`` when stop was pressed by then: cancellation is not a provider failure, and the Director pass
    would refuse to call anyway, so the caller closes the request instead of announcing a directing phase it will not run.
    """
    setup: TurnSetup | None = None
    async for ev in prepare_turn(
        ctx,
        conversation_id,
        history=history,
        last_user_message=last_user_message,
        lorebook_messages=lorebook_messages,
    ):
        if isinstance(ev, TurnSetup):
            setup = ev
        else:
            yield ev
    assert setup is not None

    # The Pre-Writer Fragments switch: the same test the Director stage makes before it runs.
    pre_writer_on = agent_enabled(ctx.settings) and any(
        setup.merged_enabled_tools.get(name, False) for name in DIRECTOR_LOOP_TOOL_NAMES
    )
    if pre_writer_on:
        await ctx.lookups.start(ctx, *lookup)
        async for ev in ctx.lookups.before_judge(ctx.client.abort_token):
            yield ev
        if ctx.client.is_aborted:
            return
    judge: JudgeResult | None = None
    judge_turn: JudgeTurn | None = None
    async for ev in staged(
        STAGE_JUDGE,
        _first_judge_pass(
            ctx,
            lambda: _judge_turn(
                ctx,
                history=decision_history,
                current_request=decision_request,
                macros=ctx.macros,
                anchor_message_id=decision_anchor,
                pre_writer_on=pre_writer_on,
            ),
            committed if pre_writer_on else None,
        ),
    ):
        if isinstance(ev, JudgeTurn):
            judge_turn = ev
        elif isinstance(ev, JudgeResult):
            judge = ev
        else:
            yield ev
    if ctx.client.is_aborted:
        return
    assert judge is not None and judge_turn is not None
    yield _OpenedTurn(setup, judge, judge_turn)


async def _generate_reply(
    ctx: PipelineContext,
    conversation_id: str,
    *,
    history: Sequence[Mapping[str, Any]],
    last_user_message: str,
    lorebook_messages: Sequence[Mapping[str, Any]],
    user_message: str,
    attachments: Sequence[Mapping[str, Any]],
    user_msg_id: int | None,
    asst_turn_index: int,
    log_turn_index: int,
    editor_audit_history: Sequence[Mapping[str, Any]] | None = None,
    decision_input: tuple[Sequence[Mapping[str, Any]], str] | None = None,
) -> AsyncIterator[PublicTurnEvent]:
    """Run setup, pipeline and persistence, yielding SSE events.

    The user row must already be saved. user_message may be steered while last_user_message retains the original. decision_input
    overrides the Judge's (history, request); None uses the Writer input.
    """
    decision_history, decision_request = decision_input or (history, user_message)
    opened: _OpenedTurn | None = None
    async for ev in _open_turn(
        ctx,
        conversation_id,
        history=history,
        last_user_message=last_user_message,
        lorebook_messages=lorebook_messages,
        decision_history=decision_history,
        decision_request=decision_request,
        decision_anchor=(
            user_msg_id if user_msg_id is not None else (decision_history[-1]["id"] if decision_history else None)
        ),
        lookup=lookup_input(decision_history, last_user_message, user_msg_id),
    ):
        if isinstance(ev, _OpenedTurn):
            opened = ev
        else:
            yield ev
    if opened is None:
        yield {"event": "done"}
        return
    setup = opened.setup

    pipeline = run_pipeline(
        ctx.client,
        ctx.settings,
        ctx.director,
        ctx.mood_fragments,
        ctx.interactive_fragments,
        user_message,
        attachments=attachments,
        phrase_bank=ctx.phrase_bank,
        lorebook=setup.lorebook,
        editor_audit_history=editor_audit_history,
        agent_client=ctx.agent_client,
        macros=ctx.macros,
        conversation_id=conversation_id,
        character_id=ctx.conv.get("character_card_id"),
        card=ctx.card,
        prefix=setup.prefix,
        enabled_tools=setup.merged_enabled_tools,
        turn_scratch=setup.turn_scratch,
        kv_tracker=setup.kv_tracker,
        schema_overrides=setup.schema_overrides,
        history=history,
        world_proposal=setup.world_proposal,
        judge=opened.judge,
        director_judge=_director_judge(ctx, opened),
        lookups=ctx.lookups,
        state_contract=ctx.state_contract,
        judge_config=ctx.judge_config,
        layout=ctx.layout,
        sections=ctx.sections,
    )
    async for event in consume_pipeline(
        pipeline,
        conversation_id,
        ctx.settings,
        user_msg_id,
        asst_turn_index,
        extra_on_result=conversation_log_writer(conversation_id, log_turn_index),
        world_source_user_msg_id=user_msg_id,
    ):
        yield event


async def _generate_group_exchange(
    ctx: PipelineContext,
    conversation_id: str,
    *,
    history: Sequence[Mapping[str, Any]],
    user_message: str,
    attachments: Sequence[Mapping[str, Any]],
    parent_message_id: int | None,
    first_turn_index: int,
    exchange_id: str,
    pinned_speaker_id: str | None,
    append_user_to_history: bool = True,
    source_user_message_id: int | None = None,
    editor_audit_history: Sequence[Mapping[str, Any]] | None = None,
    decision_exchange_id: str | None = None,
    decision_steering: str = "",
) -> AsyncIterator[PublicTurnEvent]:
    """Run one shared Director setup followed by zero or more speaker pipelines."""
    settings = ctx.settings
    rows = list(ctx.group_members)
    eligible = [m for m in rows if not m.get("muted")]
    if error := _group_pin_error(ctx, pinned_speaker_id):
        yield {"event": "error", "data": error}
        return

    # `manual` with nobody picked is the scene resting, which is the same empty plan the Director may choose in `director` mode
    # -- the user's message has landed and no one answers it yet. It exits here rather than falling through to plan resolution
    # because a rest that has already been decided must not cost a Director call, and `prepare_turn` would run one.
    if not pinned_speaker_id and ctx.conv.get("group_turn_mode") == "manual":
        yield {"event": "speaking_plan", "data": {"exchange_id": exchange_id, "plan": []}}
        yield {"event": "done"}
        return

    decision_history, decision_request, decision_anchor = exchange_decision_input(
        history, user_message, parent_message_id, exchange_id=decision_exchange_id, steering=decision_steering
    )
    opened: _OpenedTurn | None = None
    async for ev in _open_turn(
        ctx,
        conversation_id,
        history=history,
        last_user_message=user_message,
        lorebook_messages=[*history, *([{"role": "user", "content": user_message}] if user_message else [])],
        decision_history=decision_history,
        decision_request=decision_request,
        decision_anchor=decision_anchor,
        # A steered regenerate is looked up for by the original message, which its audit branch ends with.
        lookup=lookup_input(
            history if editor_audit_history is None else editor_audit_history,
            user_message if editor_audit_history is None else "",
            parent_message_id,
            exchange_id=decision_exchange_id,
        ),
        committed=_committed_exchange_decisions(history, parent_message_id, decision_exchange_id),
    ):
        if isinstance(ev, _OpenedTurn):
            opened = ev
        else:
            yield ev
    if opened is None:
        yield {"event": "done"}
        return
    setup = opened.setup

    cfg = resolve_pipeline_config(
        settings,
        setup.merged_enabled_tools,
        macros=ctx.macros,
        client=ctx.client,
        agent_client=ctx.agent_client,
        prefix=setup.prefix,
        phrase_bank=ctx.phrase_bank,
        schema_overrides=setup.schema_overrides,
    )
    shared = open_turn_state(ctx.director, ctx.macros.at("user_message").resolve_message(user_message))
    opened.judge.apply_to(shared, list(opened.judge_turn.plan.by_decision))

    # One Director stage for the whole exchange, including its before-Writer state changes: they ride the exchange's first
    # reply, the row `consume_pipeline` anchors them to, and every speaker writes with the resulting state.
    async for ev in run_director_stage(
        cfg,
        shared,
        settings=settings,
        director=ctx.director,
        mood_fragments=ctx.mood_fragments,
        interactive_fragments=ctx.interactive_fragments,
        state_contract=ctx.state_contract,
        attachments=attachments,
        kv_tracker=setup.kv_tracker,
        lorebook=setup.lorebook,
        macros=ctx.macros,
        # The castable roster rides the Director's request, not the shared tool blob: mute is otherwise prefix-neutral, and a
        # schema that named the cast turned every mute toggle into a full re-prefill (kv-cache.md, Invariant 3). Same list the
        # plan is validated against below, so the request cannot advertise a key `parse_speaking_plan` would then reject.
        speaker_keys=", ".join(str(member["speaker_key"]) for member in eligible),
        director_judge=_director_judge(ctx, opened),
        lookups=ctx.lookups,
    ):
        yield ev
    if ctx.client.is_aborted:
        yield {"event": "done"}
        return

    plan_rows = choose_speakers(
        shared.extra_fields.get("speaking_plan"),
        rows,
        history,
        mode=ctx.conv.get("group_turn_mode"),
        cap=int(ctx.conv["group_max_speakers"]),
        pinned_id=pinned_speaker_id,
    )

    cast_by_id = {member.member_id: member for member in ctx.cast.members}
    frame = exchange_frame(
        conversation_id=conversation_id,
        exchange_id=exchange_id,
        user_message=user_message,
        attachments=attachments,
        history=history,
        first_turn_index=first_turn_index,
        total=len(plan_rows),
        context_mode=ctx.cast.context_mode,
        sheet_updates=bool(ctx.conv.get("group_sheet_updates")),
        speaker_names=ctx.speaker_names,
    )
    public_plan: list[SpeakerPlanItem] = [
        {"member_id": row["id"], "card_id": row.get("character_card_id"), "name": row["display_name"], "cue": cue}
        for row, cue in plan_rows
    ]
    yield {"event": "speaking_plan", "data": {"exchange_id": exchange_id, "plan": public_plan}}

    grown_history = exchange_history(frame, user_message_id=parent_message_id, append_user=append_user_to_history)
    cursor = ExchangeCursor(parent_id=parent_message_id)
    for index, (row, speaker_cue) in enumerate(plan_rows):
        if ctx.client.is_aborted:
            break
        speaker = cast_by_id.get(str(row["id"]))
        if speaker is None:
            break
        turn = plan_speaker(
            frame, index, grown_history=grown_history, cursor=cursor, member_id=speaker.member_id, name=speaker.name
        )
        yield {
            "event": "speaker_start",
            "data": {
                "exchange_id": exchange_id,
                "member_id": speaker.member_id,
                "card_id": speaker.card_id,
                "name": speaker.name,
                "index": index,
                "total": len(plan_rows),
                "cue": speaker_cue,
            },
        }
        if turn.reuse_setup_prefix:
            prefix = setup.prefix
        else:
            prefix = build_turn_prefix(ctx, turn.history, speaker=speaker, recap=setup.recap)
        card = await db.get_character_card(speaker.card_id) if speaker.card_id else None
        pipeline = run_pipeline(
            ctx.client,
            settings,
            ctx.director,
            ctx.mood_fragments,
            ctx.interactive_fragments,
            turn.message,
            attachments=turn.attachments,
            phrase_bank=ctx.phrase_bank,
            lorebook=setup.lorebook,
            editor_audit_history=editor_audit_history,
            agent_client=ctx.agent_client,
            macros=ctx.macros,
            conversation_id=conversation_id,
            character_id=speaker.card_id,
            card=card,
            prefix=prefix,
            enabled_tools=setup.merged_enabled_tools,
            turn_scratch=setup.turn_scratch,
            kv_tracker=setup.kv_tracker,
            schema_overrides=setup.schema_overrides,
            history=turn.history,
            world_proposal=setup.world_proposal,
            sheet_update=turn.sheet_update,
            speaker=speaker,
            speaker_cue=speaker_cue,
            context_mode=ctx.cast.context_mode,
            run_director=False,
            director_seed=shared,
            run_exchange_final=turn.is_final,
            state_contract=ctx.state_contract,
            judge_config=ctx.judge_config,
            layout=ctx.layout,
            sections=ctx.sections,
        )
        persisted_id: int | None = None
        persisted_content = ""
        async for event in consume_pipeline(
            pipeline,
            conversation_id,
            settings,
            cursor.parent_id,
            turn.turn_index,
            extra_on_result=conversation_log_writer(conversation_id, turn.turn_index),
            speaker_member_id=speaker.member_id,
            exchange_id=exchange_id,
            speaker_name=speaker.name,
            card_id=speaker.card_id,
            emit_done=False,
            world_source_user_msg_id=source_user_message_id,
        ):
            if not isinstance(event, HookEvent) and event["event"] == "speaker_done":
                persisted_id = event["data"].get("message_id")
                persisted_content = event["data"].get("content") or ""
            yield event
        if persisted_id is None:
            break
        cursor, reply_row = advance_exchange(
            frame,
            cursor,
            turn,
            message_id=persisted_id,
            content=persisted_content,
            member_id=speaker.member_id,
            name=speaker.name,
        )
        # The exchange's before-Writer state changes have now landed on its first reply. They are one update, not one per
        # speaker, so the seed stops carrying them before the next speaker copies (and re-persists) the same rows; the resulting
        # state view stays, so every speaker reads it.
        shared.state_events = []
        shared.state_report = empty_state_report()
        grown_history.append(reply_row)
    yield {"event": "done"}


# ===============================================================================
# Public entry points
# ===============================================================================


async def handle_turn(
    conversation_id: str,
    user_message: str,
    skip_user_persist: bool = False,
    attachments: list[dict] | None = None,
    abort_token: AbortToken | None = None,
    speaker_member_id: str | None = None,
) -> AsyncIterator[PublicTurnEvent]:
    """Save the user message, run the pipeline, and stream the reply.

    Entry point for ``POST /send`` and ``POST /continue``. For ``/continue`` (``skip_user_persist=True``) the user row already
    exists; the pipeline runs from there without creating a duplicate.

    Streams: ``user_message_created``, then pipeline events (``director_done``, ``token``, ``editor_done``, etc.), and finally
    ``done``.
    """
    if attachments is None:
        attachments = []

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        if error := _group_pin_error(ctx, speaker_member_id):
            yield {"event": "error", "data": error}
            return
        # Inline macros ({{roll}}/{{random}}) resolve exactly once, before the row is persisted, so history holds the final text
        # and never re-rolls. For /continue the content came from the DB and is already resolved.
        nonlocal user_message
        user_message = resolve_inline(user_message)

        messages = await db.get_messages(conversation_id, workflow_bytes=pipeline_needs_history_bytes(ctx.settings))

        # Branch-aware state, unlike conversation_logs: folded from the active path.
        ctx.director["fragment_cooldowns"] = cooldown.branch_baseline(messages)
        ctx.director["decision_cooldowns"] = decision_cooldown_baseline(messages)
        await _load_fragment_state(ctx, conversation_id, messages)

        placement = place_turn(
            messages,
            active_leaf_id=ctx.conv.get("active_leaf_id"),
            continuing=skip_user_persist,
            grouped=ctx.cast.grouped,
            attachments=attachments,
            fresh_exchange_id=str(uuid.uuid4()),
        )
        history, user_msg_id = placement.history, placement.user_msg_id
        if placement.persist_user:
            persona_id, persona_name = _sent_as(ctx)
            user_msg_id, _ = await db.add_message(
                conversation_id,
                "user",
                user_message,
                placement.user_turn,
                parent_id=placement.user_parent_id,
                attachments=placement.db_attachments,
                exchange_id=placement.exchange_id,
                persona_id=persona_id,
                persona_name=persona_name,
                advance_leaf=True,
            )
            # content carries the macro-resolved text so the frontend can sync
            # the optimistic bubble with what was actually persisted.
            yield {
                "event": "user_message_created",
                "data": {"id": user_msg_id, "content": user_message, "persona_id": persona_id, "persona_name": persona_name},
            }

        if ctx.cast.grouped:
            assert placement.exchange_id is not None
            async for event in _generate_group_exchange(
                ctx,
                conversation_id,
                history=history,
                user_message=user_message,
                attachments=attachments,
                parent_message_id=user_msg_id,
                first_turn_index=placement.asst_turn,
                exchange_id=placement.exchange_id,
                pinned_speaker_id=speaker_member_id,
                source_user_message_id=user_msg_id,
            ):
                yield event
            return

        # Include the current user message in lorebook scan, not just history.
        async for event in _generate_reply(
            ctx,
            conversation_id,
            history=history,
            last_user_message=user_message,
            lorebook_messages=[*history, {"role": "user", "content": user_message}],
            user_message=user_message,
            attachments=attachments,
            user_msg_id=user_msg_id,
            asst_turn_index=placement.asst_turn,
            log_turn_index=placement.user_turn,
        ):
            yield event

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label="Pipeline"):
        yield event


async def handle_speak(
    conversation_id: str, speaker_member_id: str, abort_token: AbortToken | None = None
) -> AsyncIterator[PublicTurnEvent]:
    """Generate a pinned group exchange without inserting a synthetic user row."""

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        if not ctx.cast.grouped:
            yield {"event": "error", "data": "Conversation is not a group"}
            return
        messages = await db.get_messages(conversation_id, workflow_bytes=pipeline_needs_history_bytes(ctx.settings))
        await _load_fragment_state(ctx, conversation_id, messages)
        ctx.director["fragment_cooldowns"] = cooldown.branch_baseline(messages)
        ctx.director["decision_cooldowns"] = decision_cooldown_baseline(messages)
        async for event in _generate_group_exchange(
            ctx,
            conversation_id,
            history=messages,
            user_message="",
            attachments=[],
            parent_message_id=ctx.conv.get("active_leaf_id"),
            first_turn_index=next_turn_index(messages),
            exchange_id=str(uuid.uuid4()),
            pinned_speaker_id=speaker_member_id,
            source_user_message_id=None,
        ):
            yield event

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label="Group speak"):
        yield event


async def handle_fork_edit(
    conversation_id: str,
    user_msg_id: int,
    new_content: str,
    abort_token: AbortToken | None = None,
    speaker_member_id: str | None = None,
) -> AsyncIterator[PublicTurnEvent]:
    """Fork the conversation at a user message: save the edit and generate a fresh reply.

    Entry point for ``POST /messages/{id}/fork-edit``. Saves the edited text as a new sibling of *user_msg_id* (same parent and
    turn index), resets the director to the branch point, then runs the full pipeline. The original message and its subtree are
    left intact; branch navigation shows both.

    Logs at the assistant turn (not the user turn) so this branch's log row is distinct from the original turn's log.
    """

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        if error := _group_pin_error(ctx, speaker_member_id):
            yield {"event": "error", "data": error}
            return
        # Same persist-boundary rule as handle_turn: inline macros in the
        # edited text fire once, before the new sibling row is written.
        nonlocal new_content
        new_content = resolve_inline(new_content)

        original = await db.get_message_by_id(user_msg_id)
        if not original or original["conversation_id"] != conversation_id:
            yield {"event": "error", "data": "That message is no longer in this conversation — reload it"}
            return
        if original["role"] != "user":
            yield {"event": "error", "data": "Only a user message can be edited into a fork"}
            return

        parent_id: int | None = original["parent_id"]
        turn_index = original["turn_index"]
        asst_turn = turn_index + 1
        history = await db.get_path_to_leaf(conversation_id, parent_id) if parent_id is not None else []

        # Reset director to the branch-point baseline (branch-aware state).
        ctx.director["active_moods"] = enabled_moods(
            await db.get_moods_before_turn(conversation_id, turn_index), ctx.mood_fragments
        )
        ctx.director["fragment_cooldowns"] = cooldown.branch_baseline(history)
        ctx.director["decision_cooldowns"] = decision_cooldown_baseline(history)
        await _load_fragment_state(ctx, conversation_id, history)

        # Carry original attachments onto the new sibling.
        carried_atts = await db.get_user_attachments_for_message(user_msg_id)

        exchange_id = new_exchange_id(ctx.cast.grouped, str(uuid.uuid4()))
        persona_id, persona_name = _sent_as(ctx)
        new_user_id, _ = await db.add_message(
            conversation_id,
            "user",
            new_content,
            turn_index,
            parent_id=parent_id,
            attachments=carried_atts,
            exchange_id=exchange_id,
            persona_id=persona_id,
            persona_name=persona_name,
            advance_leaf=True,
        )
        yield {
            "event": "user_message_created",
            "data": {"id": new_user_id, "content": new_content, "persona_id": persona_id, "persona_name": persona_name},
        }

        if ctx.cast.grouped:
            assert exchange_id is not None
            async for event in _generate_group_exchange(
                ctx,
                conversation_id,
                history=history,
                user_message=new_content,
                attachments=carried_atts,
                parent_message_id=new_user_id,
                first_turn_index=asst_turn,
                exchange_id=exchange_id,
                pinned_speaker_id=speaker_member_id,
                source_user_message_id=new_user_id,
            ):
                yield event
            return

        async for event in _generate_reply(
            ctx,
            conversation_id,
            history=history,
            last_user_message=new_content,
            lorebook_messages=history + [{"role": "user", "content": new_content}],
            user_message=new_content,
            attachments=carried_atts,
            user_msg_id=new_user_id,
            asst_turn_index=asst_turn,
            log_turn_index=asst_turn,  # log at assistant turn, unlike handle_turn
        ):
            yield event

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label="Fork edit"):
        yield event


async def handle_regenerate(
    conversation_id: str, assistant_msg_id: int, abort_token: AbortToken | None = None, *, look_up_again: bool = False
) -> AsyncIterator[PublicTurnEvent]:
    """Regenerate an assistant message as a new sibling branch.

    Entry point for ``POST /messages/{id}/regenerate``. Resets the director to the pre-turn baseline and re-runs the pipeline
    from the parent user message, producing a new reply at the same turn index. The original is kept; branch navigation shows
    both. *look_up_again* runs the turn's lookups anew where their earlier Answers would be reused.
    """

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        ctx.lookups.afresh = look_up_again
        result = await _resolve_target_and_parent(conversation_id, assistant_msg_id)
        if isinstance(result, str):
            yield {"event": "error", "data": result}
            return
        target, user_msg = result

        user_msg_id = target["parent_id"]
        history, attachments = await _prepare_regen_context(ctx, conversation_id, target, user_msg)

        if ctx.cast.grouped:
            speaker_id = target.get("speaker_member_id")
            if not speaker_id:
                yield {"event": "error", "data": "Target has no group speaker identity"}
                return
            current_message = user_msg["content"] if user_msg.get("role") == "user" else ""
            source_user_id = user_msg_id if user_msg.get("role") == "user" else latest_user_id(history)
            exchange_id, decision_exchange_id = sibling_exchange_ids(target, str(uuid.uuid4()))
            async for event in _generate_group_exchange(
                ctx,
                conversation_id,
                history=history,
                user_message=current_message,
                attachments=attachments,
                parent_message_id=user_msg_id,
                first_turn_index=target["turn_index"],
                exchange_id=exchange_id,
                pinned_speaker_id=str(speaker_id),
                source_user_message_id=source_user_id,
                decision_exchange_id=decision_exchange_id,
            ):
                yield event
            return

        async for event in _generate_reply(
            ctx,
            conversation_id,
            history=history,
            last_user_message=user_msg["content"],
            lorebook_messages=[*history, {"role": "user", "content": user_msg["content"]}],
            user_message=user_msg["content"],
            attachments=attachments,
            user_msg_id=user_msg_id,
            asst_turn_index=target["turn_index"],
            log_turn_index=target["turn_index"],
        ):
            yield event

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label="Regenerate"):
        yield event


async def handle_continue_reply(
    conversation_id: str, assistant_msg_id: int, abort_token: AbortToken | None = None
) -> AsyncIterator[PublicTurnEvent]:
    """Extend the latest reply in place from where its text stops.

    Entry point for ``POST /messages/{id}/continue``, text mode only. A reply the Writer generated in text mode goes back as the
    raw prompt that produced it, its thought, and its text, byte for byte. Any other reply rides the conversation's own prefix
    as an open assistant turn. The continuation is appended to the saved row; no Judge, Director, Editor or workflow runs.
    """

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        target = await _resolve_target(conversation_id, assistant_msg_id)
        if isinstance(target, str):
            yield {"event": "error", "data": target}
            return
        if ctx.conv.get("active_leaf_id") != target["id"]:
            yield {"event": "error", "data": "Only the latest reply can be continued"}
            return
        if ctx.client.completion_mode != "text":
            yield {"event": "error", "data": "Continue needs a text completion endpoint"}
            return
        original = str(target.get("content") or "")
        # A trailing space would be its own token, one the model rarely writes before a word.
        kept = original.rstrip(" \t")
        if not kept.strip():
            yield {"event": "error", "data": "The reply is empty, so there is nothing to continue"}
            return

        model = ctx.settings["model_name"]
        stored = await db.get_reply_prompt(conversation_id)
        record: TextCallRecord | None = None
        # A prompt another model's template rendered is not this model's to continue.
        if stored is not None and stored["message_id"] == target["id"] and stored["model"] == model:
            stream = raw_continue_pass(ctx.client, ctx.settings, stored["prompt"] + stored["head"] + kept)
        else:
            opened: _OpenReply | None = None
            async for ev in _open_continue(ctx, conversation_id, target, kept):
                if isinstance(ev, tuple):
                    opened = ev
                else:
                    yield ev
            if opened is None:
                return
            base, prefill, kv_tracker = opened
            record = TextCallRecord()
            stream = continue_pass(ctx.client, base, ctx.settings, prefill, kv_tracker=kv_tracker, text_record=record)

        async def _save(parts: Sequence[str]) -> bool:
            continuation = resolve_inline("".join(parts))
            if not continuation:
                return True
            try:
                saved = await db.save_message_edit(target, kept + continuation, expected=original)
                # The rebuilt prompt ends in the reply itself, so what precedes it is this reply's raw prompt from now on.
                if saved and record is not None and record.prompt.endswith(kept):
                    await db.set_reply_prompt(conversation_id, target["id"], model, record.prompt[: -len(kept)], "")
            except Exception as e:
                mark_stage(e, STAGE_SAVE)
                raise
            return saved

        yield {"event": "step_start", "data": {"step": "writer"}}
        parts: list[str] = []
        try:
            async for item in staged(STAGE_WRITER, stream):
                parts.append(item["delta"])
                yield {"event": "token", "data": item["delta"]}
        except Exception:
            # A failed call keeps what it streamed, as a turn's fallback save does.
            await _save(parts)
            raise
        if not await _save(parts):
            yield {"event": "error", "data": "That message is no longer in this conversation — reload it"}
            return
        yield {"event": "done"}

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label="Continue reply"):
        yield event


# The Writer base without the reply, the reply as the model reads it, and the turn's KV tracker.
_OpenReply = tuple[CachedBase, str, KVCacheTracker]


async def _open_continue(
    ctx: PipelineContext, conversation_id: str, target: Mapping[str, Any], kept: str
) -> AsyncIterator[PublicTurnEvent | _OpenReply]:
    """Rebuild the conversation prefix ending in *target* as *kept*, for a reply with no raw prompt of its own.

    Yields hook events, then an ``_OpenReply``, or an ``error`` event in its place. A group speaker's card rides the prefix
    in every mode that shows it, since no Writer request carries Private's.
    """
    history, last_user = continued_history(await db.get_path_to_leaf(conversation_id, target["id"]), kept)

    mode = continue_context_mode(ctx.cast.context_mode)
    speaker = None
    if ctx.cast.grouped and prefix_is_speaker_scoped(mode):
        speaker = next((m for m in ctx.cast.members if m.member_id == target.get("speaker_member_id")), None)
        if speaker is None:
            yield {"event": "error", "data": "This reply's speaker is no longer in the scene"}
            return

    setup: TurnSetup | None = None
    async for ev in prepare_turn(ctx, conversation_id, history=history, last_user_message=last_user, lorebook_messages=history):
        if isinstance(ev, TurnSetup):
            setup = ev
        else:
            yield ev
    assert setup is not None
    prefix = setup.prefix
    if speaker is not None:
        prefix = build_turn_prefix(ctx, history, speaker=speaker, context_mode=mode, recap=setup.recap)
    *base_prefix, open_reply = prefix
    if open_reply["role"] != "assistant" or not isinstance(open_reply["content"], str):
        yield {"event": "error", "data": "This reply cannot be continued as text"}
        return

    cfg = resolve_pipeline_config(
        ctx.settings,
        setup.merged_enabled_tools,
        macros=ctx.macros,
        client=ctx.client,
        agent_client=ctx.agent_client,
        prefix=base_prefix,
        phrase_bank=ctx.phrase_bank,
        schema_overrides=setup.schema_overrides,
        cache_shape=prefix_cache_shape(mode, speaker),
    )
    base = cfg.writer_lane.base
    prefill = base.resolve_trailing([open_reply])[0]["content"] if base.resolve_trailing else open_reply["content"]
    yield base, str(prefill), setup.kv_tracker


_SUPER_REGEN_MSG = "[OOC: Your response was kind of meh, rewrite it in a slightly different but still realistic direction.]"


async def _regenerate_with_steering(
    conversation_id: str,
    assistant_msg_id: int,
    steer_msg: str,
    abort_token: AbortToken | None = None,
    *,
    log_label: str = "Steered regenerate",
) -> AsyncIterator[PublicTurnEvent]:
    """Regenerate an assistant reply as a new sibling, steered by an OOC message.

    Extends history with the original exchange so the model sees what it wrote, then runs the full pipeline with *steer_msg* as
    the current-turn user message: the director reads it when shaping the scene and the writer rewrites against it. The original
    reply is left intact on its own branch.
    """

    async def _body(ctx: PipelineContext) -> AsyncIterator[PublicTurnEvent]:
        target = await _resolve_target(conversation_id, assistant_msg_id)
        if isinstance(target, str):
            yield {"event": "error", "data": target}
            return
        # A root greeting has no parent: its rewrite saves as another root, beside the alternate greetings.
        user_msg_id = target["parent_id"]
        user_msg = await db.get_message_by_id(user_msg_id) if user_msg_id is not None else None
        if user_msg_id is not None and user_msg is None:
            yield {"event": "error", "data": "Parent message not found"}
            return
        user_content = user_msg["content"] if user_msg is not None else ""

        history, attachments = await _prepare_regen_context(ctx, conversation_id, target, user_msg)

        extended_history = steered_history(history, user_msg, target)
        # The original branch without the reply it replaces: the audit skips that reply, and fragment conditions still read
        # the message it answered, before the steering.
        original_branch = extended_history[:-1]

        if ctx.cast.grouped:
            speaker_id = target.get("speaker_member_id")
            if not speaker_id:
                yield {"event": "error", "data": "Target has no group speaker identity"}
                return
            source_user_id = latest_user_id(extended_history)
            # The target's own exchange, as `handle_regenerate` does (see `sibling_exchange_ids`).
            exchange_id, decision_exchange_id = sibling_exchange_ids(target, str(uuid.uuid4()))
            async for event in _generate_group_exchange(
                ctx,
                conversation_id,
                history=extended_history,
                user_message=steer_msg,
                attachments=attachments,
                parent_message_id=user_msg_id,
                first_turn_index=target["turn_index"],
                exchange_id=exchange_id,
                pinned_speaker_id=str(speaker_id),
                append_user_to_history=False,
                source_user_message_id=source_user_id,
                # Audit the original branch, excluding the replaced reply even when its text duplicates an older one.
                editor_audit_history=original_branch,
                # Judge the original exchange input; include steering separately.
                decision_exchange_id=decision_exchange_id,
                decision_steering=steer_msg,
            ):
                yield event
            return

        async for event in _generate_reply(
            ctx,
            conversation_id,
            history=extended_history,
            last_user_message=user_content,
            lorebook_messages=extended_history,
            user_message=steer_msg,
            attachments=attachments,
            user_msg_id=user_msg_id,
            asst_turn_index=target["turn_index"],
            log_turn_index=target["turn_index"],
            editor_audit_history=original_branch,
            # Judge the original request plus steering, before the replaced reply.
            decision_input=(history, "\n\n".join(part for part in (user_content, steer_msg) if part)),
        ):
            yield event

    async for event in _run_turn_handler(conversation_id, abort_token, _body, log_label=log_label):
        yield event


async def handle_super_regenerate(
    conversation_id: str, assistant_msg_id: int, abort_token: AbortToken | None = None
) -> AsyncIterator[PublicTurnEvent]:
    """Regenerate a reply, nudging the model toward a different direction.

    Entry point for ``POST /messages/{id}/super_regenerate``. Sends a canned OOC
    steering message and saves the result as a new sibling branch.
    """
    async for event in _regenerate_with_steering(
        conversation_id, assistant_msg_id, _SUPER_REGEN_MSG, abort_token, log_label="Super-regenerate"
    ):
        yield event


_MAGIC_STEER_PREFIX = "[OOC: Rewrite your previous response above, following this direction: "
_MAGIC_STEER_SUFFIX = ". Keep it consistent with the established scene, characters, and continuity.]"


async def handle_magic_rewrite(
    conversation_id: str, assistant_msg_id: int, direction: str, abort_token: AbortToken | None = None
) -> AsyncIterator[PublicTurnEvent]:
    """Rewrite an assistant reply following a user-supplied direction.

    Entry point for ``POST /messages/{id}/magic_rewrite``. Wraps *direction* in an OOC steering message and regenerates as a new
    sibling branch. The message is assembled by concatenation rather than string formatting so braces in *direction* are inert
    (it is macro-resolved downstream).
    """
    steer = _MAGIC_STEER_PREFIX + direction + _MAGIC_STEER_SUFFIX
    async for event in _regenerate_with_steering(
        conversation_id, assistant_msg_id, steer, abort_token, log_label="Magic rewrite"
    ):
        yield event
