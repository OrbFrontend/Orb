"""Sequence the Director, Writer, Editor, post-pipeline, and after-reply stages."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from ..core import (
    CardScripts,
    CastMember,
    ChatMessage,
    GroupContextMode,
    Macros,
    StateFragment,
    StateView,
    carry_events,
    fragment_stage,
    is_agentic_row,
)
from ..core.prompt_layout import LayoutBlock
from ..core.settings import Settings
from ..database.models import PhraseGroup
from ..inference import KVCacheTracker, LLMClient
from ..prompting import prefix_cache_shape
from ..prompting.layout import SectionInputs
from ..workflows.prose_rewriter_host import PRE_REWRITE_WORKFLOWS
from .config import resolve_pipeline_config, split_interactive_fragments
from .events import CoreTurnEvent, PipelineEvent, PublicTurnEvent, ResultEvent
from .failures import (
    STAGE_AFTER_REPLY,
    STAGE_DIRECTOR,
    STAGE_EDITOR,
    STAGE_WORKFLOWS,
    STAGE_WRITER,
    mark_stage,
    staged,
    step_failure_warning,
)
from .lookups import TurnLookups
from .passes.director import DirectorJudge, apply_state_step_result, cooldown, director_stage, state_event_payload
from .passes.editor import editor_stage, feedback_stage, turn_conditions
from .passes.judge import JudgeConfig, JudgeResult
from .passes.state import StateContract, StateStepResult, offered_state_ids, state_step
from .passes.writer import strip_speaker_label, writer_stage
from .predicates import post_writer_enabled
from .sheet_update import sheet_update_stage
from .state import BranchBaseline, LorebookTurn, PipelineConfig, SheetUpdateTurn, TurnState, WorldProposalTurn
from .timing import latency_event
from .workflow_bridge import PostPipelineResult, run_post_pipeline
from .world_proposal import world_proposal_stage

logger = logging.getLogger(__name__)


def _make_result(state: TurnState) -> ResultEvent:
    """Build the ``_result`` event, which hands the finished reply in *state* to persistence."""
    return {"event": "_result", "data": state}


def _starting_state(director: BranchBaseline) -> tuple[StateView, list[dict], list[dict]]:
    """The branch's fold with the carried corrections applied, and those corrections split into applied and dropped."""
    base = director.get("fragment_state")
    view = base.copy() if isinstance(base, StateView) else StateView()
    applied, dropped = carry_events(director.get("state_carried") or (), view)
    return view, applied, dropped


def starting_state_view(director: BranchBaseline) -> StateView:
    """The state a turn opens with: what the Judge reads before the Director, and the Writer sees unless the turn changes it."""
    return _starting_state(director)[0]


def open_turn_state(director: BranchBaseline, user_message: str) -> TurnState:
    """Start a turn's working state from the branch baseline in *director*.

    *user_message* is already macro-resolved. ``macro_choices`` is copied so mutations stay turn-local until persistence commits
    them (regenerates then re-read the committed map, like moods).

    The state fragments start from ``director["fragment_state"]``, the parent path's fold. A regeneration also brings the
    user-made changes anchored on the reply it replaces (``director["state_carried"]``): they apply first, so the new reply is
    written with the correction, and they commit ahead of the turn's own changes so row order matches apply order. One whose
    entry the discarded reply added has nothing to apply to and is reported as dropped.
    """
    view, applied, dropped = _starting_state(director)
    return TurnState(
        user_message=user_message,
        active_moods=director["active_moods"],
        macro_choices=dict(director.get("macro_choices") or {}),
        fragment_cooldowns=dict(director.get("fragment_cooldowns") or {}),
        state_view=view,
        state_prior=view.copy(),
        state_events=applied,
        state_report={"rejected": [], "dropped": dropped},
    )


async def run_director_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    director: BranchBaseline,
    mood_fragments: Sequence[Mapping[str, Any]],
    interactive_fragments: Sequence[Mapping[str, Any]],
    state_contract: StateContract,
    attachments: Sequence[Mapping[str, Any]],
    kv_tracker: KVCacheTracker,
    lorebook: LorebookTurn,
    macros: Macros,
    speaker_keys: str = "",
    director_judge: DirectorJudge | None = None,
    lookups: TurnLookups | None = None,
) -> AsyncIterator[CoreTurnEvent]:
    """Announce the state changes *state* was seeded with, then direct the turn.

    The one Director entry for a solo turn and for a group exchange's shared Director, so both label a failure as the Director's
    and read the Judge's guidance from *state*. *director_judge* holds the Judge points that run inside the stage.
    """
    try:
        if state.state_events or state.state_report["dropped"]:
            yield {"event": "state", "data": state_event_payload(state)}
        async for ev in director_stage(
            cfg,
            state,
            settings=settings,
            director=director,
            mood_fragments=mood_fragments,
            guidance_fragments=[
                # An agentic fragment that runs after the reply belongs here too: its last Answer is for this one.
                row
                for row in interactive_fragments
                if fragment_stage(row) == "director" or is_agentic_row(row)
            ],
            direct_scene_fragments=state_contract.direct_scene_rows(interactive_fragments),
            state_contract=state_contract,
            attachments=attachments,
            kv_tracker=kv_tracker,
            lorebook=lorebook,
            macros=macros,
            speaker_keys=speaker_keys,
            judge=director_judge,
            lookups=lookups,
        ):
            yield ev
    except Exception as exc:
        mark_stage(exc, STAGE_DIRECTOR)
        raise


async def run_pipeline(
    client: LLMClient,
    settings: Settings,
    director: BranchBaseline,
    mood_fragments: Sequence[Mapping[str, Any]],
    interactive_fragments: Sequence[Mapping[str, Any]],
    user_message: str,
    attachments: Sequence[Mapping[str, Any]] | None = None,
    phrase_bank: list[PhraseGroup] | None = None,
    editor_audit_history: Sequence[Mapping[str, Any]] | None = None,
    agent_client: LLMClient | None = None,
    macros: Macros | None = None,
    conversation_id: str | None = None,
    character_id: str | None = None,
    card: Mapping[str, Any] | None = None,
    *,
    prefix: list[ChatMessage],
    enabled_tools: Mapping[str, bool],
    turn_scratch: dict,
    kv_tracker: KVCacheTracker,
    schema_overrides: Mapping[str, dict],
    history: Sequence[Mapping[str, Any]] | None = None,
    lorebook: LorebookTurn | None = None,
    world_proposal: WorldProposalTurn | None = None,
    sheet_update: SheetUpdateTurn | None = None,
    speaker: CastMember | None = None,
    speaker_cue: str = "",
    context_mode: GroupContextMode = "private",
    run_director: bool = True,
    director_seed: TurnState | None = None,
    judge: JudgeResult | None = None,
    director_judge: DirectorJudge | None = None,
    lookups: TurnLookups | None = None,
    run_exchange_final: bool = True,
    state_contract: StateContract | None = None,
    judge_config: JudgeConfig | None = None,
    layout: Sequence[LayoutBlock] | None = None,
    sections: SectionInputs | None = None,
) -> AsyncIterator[PipelineEvent]:
    """Run the director -> writer -> editor passes for one turn.

    Streams SSE events as each pass runs, retains the post-Editor draft, then runs post-pipeline hooks (Format Consistency,
    Prose Rewriter, and artifact workflows) and emits one ``_result`` event: the reply is final, so persistence saves it there.
    The steps that only read the reply run after that, while the user already reads it. What they change on the same state is
    committed once this generator ends.

    A stop during the director pass exits cleanly with no output. A stop during the writer pass still emits ``_result`` with the
    partial draft so persistence can save it. A Skip is not a stop: the step it cut keeps what finished and the turn goes on, so
    every gate here reads ``is_aborted`` (Stop only), never ``is_cut``.
    """
    if macros is None:
        macros = Macros("User", "")
    if attachments is None:
        attachments = []
    if lorebook is None:
        lorebook = LorebookTurn(entries=(), agentic=False)

    # Fragment conditions read this turn's message as the chat holds it, before macros are filled for the model.
    turn_message = user_message
    user_message = _resolve_user_message(user_message, macros, card=card, speaker=speaker)

    # Resolved once; cfg.enabled_tools is the offered blob map, cfg.active_tools the toggles.
    cfg = resolve_pipeline_config(
        settings,
        enabled_tools,
        macros=macros,
        client=client,
        agent_client=agent_client,
        prefix=prefix,
        phrase_bank=phrase_bank,
        schema_overrides=schema_overrides,
        cache_shape=prefix_cache_shape(context_mode, speaker),
    )

    # Feedback and reply-edit fragments are handled after the Writer, and
    # state fragments by their own routing; scene fragments shape the Writer prompt.
    _, feedback_fragments, state_fragments, reply_edit_fragments = split_interactive_fragments(interactive_fragments)
    # A resting Editor fragment does not run. The resting set is the exchange's baseline, as for the Director and after-reply
    # state, so every speaker of a group exchange reads the same one (a fragment may fire once per speaker).
    resting = cooldown.blocked(director.get("fragment_cooldowns") or {})
    feedback_fragments = [fragment for fragment in feedback_fragments if fragment["id"] not in resting]
    reply_edit_fragments = [fragment for fragment in reply_edit_fragments if fragment["id"] not in resting]
    # Captured once for the turn: tool construction, routing, validation and
    # commit all read this contract, never the live fragment settings.
    contract = state_contract or StateContract.capture(settings, state_fragments)

    # Mutable state threaded through the three passes.
    state = _open_pipeline_state(director, user_message, judge=judge, director_seed=director_seed)
    state.models = {"writer": cfg.writer_lane.base.model}
    if cfg.agent_on:
        state.models["agent"] = cfg.agent_lane.base.model

    if run_director:
        async for ev in run_director_stage(
            cfg,
            state,
            settings=settings,
            director=director,
            mood_fragments=mood_fragments,
            interactive_fragments=interactive_fragments,
            state_contract=contract,
            attachments=attachments,
            kv_tracker=kv_tracker,
            lorebook=lorebook,
            macros=macros,
            director_judge=director_judge,
            lookups=lookups,
        ):
            yield ev

    # Both clients share one abort token, so checking either is equivalent.
    if client.is_aborted:
        return

    # The live working state, for the fallback save: a turn that fails or is cancelled before ``_result`` still commits what its
    # billed calls produced -- the Director record, decisions, cooldowns, the before-Writer state changes, and the latest
    # authoritative draft. Internal, like ``_result``: consumed by persistence and never sent to the browser.
    yield {"event": "_turn_state", "data": state}
    if not run_director:
        # A group speaker starts from the shared Director, not the previous speaker's completed timings.
        yield latency_event(state)

    async for ev in staged(
        STAGE_WRITER,
        writer_stage(
            cfg,
            state,
            settings=settings,
            attachments=attachments,
            kv_tracker=kv_tracker,
            depth_block=lorebook.depth_block,
            speaker=speaker,
            speaker_cue=speaker_cue,
            macros=macros,
            context_mode=context_mode,
            layout=layout,
            sections=sections,
        ),
    ):
        yield ev

    # Aborted mid-writer: persist partial output and skip remaining passes.
    if client.is_aborted:
        yield _make_result(state)
        kv_tracker.log_summary()
        return

    async for ev in staged(
        STAGE_EDITOR,
        editor_stage(
            cfg,
            state,
            settings=settings,
            turn_message=turn_message,
            phrase_bank=phrase_bank,
            reply_edit_fragments=reply_edit_fragments,
            editor_audit_history=editor_audit_history,
            kv_tracker=kv_tracker,
            judge_config=judge_config,
            macros=macros,
            history=history,
            speaker_member_id=speaker.member_id if speaker is not None else None,
        ),
    ):
        yield ev

    if (relabeled := _restrip_speaker_label(state, speaker)) is not None:
        yield relabeled

    # The on-demand prose rewrite's source: the Editor's result here, advanced past the pre-rewrite workflows in _workflow_stage
    # so the button replays the in-turn rewriter's input without paying for those workflows again. The database write still
    # happens atomically with the final assistant message.
    state.writer_draft = state.resp_text

    # A stop during an Editor sub-step keeps the latest authoritative draft but must not start any secondary workflow or
    # after-reply step. This is the post-Writer counterpart to the abort boundary above.
    if client.is_aborted:
        yield _make_result(state)
        kv_tracker.log_summary()
        return

    async for ev in _workflow_stage(
        cfg,
        state,
        client=client,
        settings=settings,
        prefix=prefix,
        turn_scratch=turn_scratch,
        kv_tracker=kv_tracker,
        schema_overrides=schema_overrides,
        conversation_id=conversation_id,
        character_id=character_id,
        card=card,
        history=history,
    ):
        yield ev

    # Nothing below changes the reply, so it is saved now: the reader does not wait for the steps that only read it.
    yield _make_result(state)

    if feedback_fragments and post_writer_enabled(settings) and _reply_stands(state, client):
        # The branch the Editor read: a steered regeneration's conditions see the original messages.
        branch = editor_audit_history if editor_audit_history is not None else history
        async for ev in staged(
            STAGE_AFTER_REPLY,
            feedback_stage(
                cfg,
                state,
                settings=settings,
                fragments=feedback_fragments,
                conditions=turn_conditions(branch, turn_message, state.resp_text),
                macros=macros,
                kv_tracker=kv_tracker,
            ),
        ):
            yield ev

    # `run_exchange_final` is what makes these steps once-per-exchange rather than once-per-speaker; the driver only builds a
    # sheet turn for the final speaker, and the gate here is what keeps that true if another caller forgets.
    if run_exchange_final:
        async for ev in _reply_stages(
            cfg,
            state,
            client=client,
            settings=settings,
            contract=contract,
            director=director,
            kv_tracker=kv_tracker,
            world_proposal=world_proposal,
            sheet_update=sheet_update,
            lookups=lookups,
        ):
            yield ev

    # A group speaker's Editor and feedback fires go back into the shared Director result, so every later speaker's message
    # carries them and the next exchange's baseline (its last reply) keeps them. The speaker started from that result, and only
    # its own fragments have changed its cooldowns since.
    if director_seed is not None:
        director_seed.fragment_cooldowns = dict(state.fragment_cooldowns)
    kv_tracker.log_summary()


def _resolve_user_message(
    user_message: str, macros: Macros, *, card: Mapping[str, Any] | None, speaker: CastMember | None
) -> str:
    """Resolve *user_message*'s macros, then run the card's prompt scripts over it unless a group *speaker* is replying."""
    # The message's own inline macros froze when it was saved; what a script writes into it rolls at the message's place.
    message_macros = macros.at("user_message")
    resolved = message_macros.resolve_message(user_message)
    if not card or speaker is not None:
        return resolved
    return CardScripts.from_extensions(card.get("extensions")).apply(resolved, "prompt", "user", message_macros.resolve_message)


def _open_pipeline_state(
    director: BranchBaseline, user_message: str, *, judge: JudgeResult | None, director_seed: TurnState | None
) -> TurnState:
    """Open the turn's working state, with the Judge's records and a shared Director result already folded in."""
    state = open_turn_state(director, user_message)
    # Resolved before this call, by the stage that owns the frozen snapshot. The records ride the TurnState so persistence
    # commits them in the same INSERT as the reply they produced; a group exchange's shared result reaches later speakers
    # through ``director_seed`` instead, and is not re-resolved.
    if judge is not None:
        judge.apply_to(state)
    # A group exchange runs one Director for every speaker, so speakers 2..n start from its result instead of re-deriving it.
    # Which fields that covers is ``TurnState``'s to say (``_DIRECTOR_SEED_FIELDS``), not this module's -- including the
    # before-Writer state changes, which the driver clears from the seed once the exchange's first reply has anchored them.
    if director_seed is not None:
        state.seed_from(director_seed)
    return state


def _restrip_speaker_label(state: TurnState, speaker: CastMember | None) -> CoreTurnEvent | None:
    """Strip a self-label from *speaker*'s Editor draft; the corrected draft's announcement, or None when nothing changed.

    A full editor rewrite can reintroduce the model's self-label after the writer's streaming gate removed it. Apply the same
    pure transform and announce the corrected authoritative draft before workflows consume it.
    """
    if speaker is None:
        return None
    stripped_draft = strip_speaker_label(state.resp_text, speaker.name)
    if stripped_draft == state.resp_text:
        return None
    state.resp_text = stripped_draft
    return {"event": "writer_rewrite", "data": {"refined_text": stripped_draft}}


async def _workflow_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    client: LLMClient,
    settings: Settings,
    prefix: list[ChatMessage],
    turn_scratch: dict,
    kv_tracker: KVCacheTracker,
    schema_overrides: Mapping[str, dict],
    conversation_id: str | None,
    character_id: str | None,
    card: Mapping[str, Any] | None,
    history: Sequence[Mapping[str, Any]] | None,
) -> AsyncIterator[PublicTurnEvent]:
    """Run the post-pipeline workflow hooks over the Editor's draft and fold what they hand back into *state*."""

    def fold_post(result: PostPipelineResult) -> None:
        # Fold the hooks' output into state as each piece is handed over, so a stop or failure mid-hook still saves the
        # rewritten draft and the attachments a hook already paid to render.
        state.resp_text = result.draft
        state.staged_attachments = result.staged_attachments
        state.staged_message_state = result.staged_message_state

    def hook_done(workflow_id: str, draft: str) -> None:
        if workflow_id in PRE_REWRITE_WORKFLOWS:
            state.writer_draft = draft

    async for ev in staged(
        STAGE_WORKFLOWS,
        run_post_pipeline(
            draft=state.resp_text,
            conversation_id=conversation_id,
            character_id=character_id,
            card=card,
            history=history,
            effective_msg=state.user_message,
            # A plain dict (PostCtx expects a read-only mapping).
            director_output=state.as_director_output(),
            settings=settings,
            prefix=prefix,
            enabled_tools=cfg.enabled_tools,
            turn_scratch=turn_scratch,
            client=client,
            kv_tracker=kv_tracker,
            schema_overrides=schema_overrides,
            # One source for both modes: cfg.agent_lane IS the writer lane when a single model serves both, so a hook's forced
            # Agent call lands on the configured execution target.
            agent_client=cfg.agent_lane.client,
            agent_model_name=cfg.agent_lane.base.model,
            on_accepted=fold_post,
            on_hook_done=hook_done,
        ),
    ):
        # The closing result repeats what ``fold_post`` already took in, one accepted piece at a time.
        if not isinstance(ev, PostPipelineResult):
            yield ev


def _reply_stands(state: TurnState, client: LLMClient) -> bool:
    """Whether a step judging the finished reply may start: there is a reply to anchor on, and no stop has arrived."""
    return bool(state.resp_text.strip()) and not client.is_aborted


async def _reply_stages(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    client: LLMClient,
    settings: Settings,
    contract: StateContract,
    director: BranchBaseline,
    kv_tracker: KVCacheTracker,
    world_proposal: WorldProposalTurn | None,
    sheet_update: SheetUpdateTurn | None,
    lookups: TurnLookups | None,
) -> AsyncIterator[CoreTurnEvent]:
    """The steps that judge the finished reply: after-reply state, world changes, sheet updates, then agentic fragments.

    Last, deliberately: they judge the prose that was persisted, so they sit after the editor, after any draft-rewriting
    post-pipeline hook, and after the save. Each is skipped on an empty draft (no message to anchor the changes to, nothing to
    derive world state from) and once a stop has arrived, so a stop never starts a fresh call.
    """
    resting = cooldown.blocked(director.get("fragment_cooldowns") or {})
    after_reply = [fragment for fragment in contract.after_reply() if fragment.id not in resting]
    if after_reply and post_writer_enabled(settings) and _reply_stands(state, client):
        async for ev in _after_reply_state_stage(
            cfg, state, settings=settings, fragments=after_reply, contract=contract, kv_tracker=kv_tracker
        ):
            yield ev

    if world_proposal is not None and _reply_stands(state, client):
        async for ev in staged(
            STAGE_AFTER_REPLY, world_proposal_stage(cfg, state, settings=settings, turn=world_proposal, kv_tracker=kv_tracker)
        ):
            yield ev

    if sheet_update is not None and _reply_stands(state, client):
        async for ev in staged(STAGE_AFTER_REPLY, sheet_update_stage(cfg, state, settings=settings, turn=sheet_update)):
            yield ev

    # After the rest: on a single slot their own prompts evict the chat's, which the steps above go on from.
    if lookups is not None and _reply_stands(state, client):
        async for ev in staged(STAGE_AFTER_REPLY, lookups.after_reply(state, client.abort_token)):
            yield ev


async def _after_reply_state_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    fragments: Sequence[StateFragment],
    contract: StateContract,
    kv_tracker: KVCacheTracker,
) -> AsyncIterator[CoreTurnEvent]:
    """Let the after-reply state *fragments* read the finished reply, and apply the changes they make."""
    async for ev in staged(
        STAGE_AFTER_REPLY,
        state_step(
            cfg.agent_lane.client,
            cfg.agent_lane.base,
            settings=settings,
            fragments=fragments,
            view=state.state_view,
            placement="after_reply",
            known_ids=offered_state_ids(cfg.agent_lane.base),
            # No decision guidance: it directs the Writer, rides the replayed
            # Writer message already, and the reply is the only record now.
            reply_text=state.resp_text,
            writer_request=state.writer_request,
            kv_tracker=kv_tracker,
            reasoning_on=cfg.editor_reasoning_on,
            reasoning_prefill=cfg.editor_reasoning_prefill,
            timing_entries=state.latency_breakdown,
        ),
    ):
        if ev["type"] == "step":
            yield {"event": "step_start", "data": ev["data"]}
        elif ev["type"] == "reasoning":
            yield {"event": "reasoning", "data": {"pass": "editor", "delta": state.add_reasoning("editor", ev)}}
        elif ev["type"] == "failure":
            yield step_failure_warning(ev["error"], "state", stage=STAGE_AFTER_REPLY)
        elif ev["type"] == "done":
            step_result: StateStepResult = ev["result"]
            apply_state_step_result(state, step_result, contract)
            if step_result.events or step_result.rejections:
                yield {"event": "state", "data": state_event_payload(state)}
    yield latency_event(state)
