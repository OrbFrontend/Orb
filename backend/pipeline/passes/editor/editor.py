"""Audit and revise Writer output."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple

from ....analysis import AuditReport, ConditionInputs, Target, build_targets, format_numbered_report, format_report, run_audit
from ....analysis.detectors.subject_fixation import HISTORY_WINDOW
from ....core.settings import Settings
from ....database.models import GenerationTimingRow
from ...events import CoreTurnEvent
from ...failures import STAGE_EDITOR, step_failure_warning
from ...predicates import post_writer_enabled
from ...subject_tags import TaggedReply, branch_tags, subjects_enabled
from ...timing import latency_event, timed_events
from ..director import cooldown
from ..judge import JudgeConfig
from .feedback import FeedbackResult, feedback_step
from .reply_edits import ReplyEditResult, reply_edit_step, subject_fixation_step

if TYPE_CHECKING:
    from ....database.models import PhraseGroup
    from ...state import PipelineConfig, TurnState
# Pure filter/patch helpers live in the analysis layer (analysis/patching.py) so non-pipeline consumers (Document mode) can
# share them; re-imported here under their original names so this module's surface is unchanged.
from ....analysis.patching import PatchError, PatchErrorKind, apply_id_patches, filter_audit_report_to_text
from ....core import AssistantToolMessage, ChatMessage, Macros, WireMessage, extract_hyperparams, reasoning_delta_event
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....inference import CachedBase, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg, replay_reasoning
from ....prompting.layout import replay_reply
from ....prompting.tool_catalog import require_tool
from ....prompting.tool_schemas import build_feedback_tool
from .gate import condition_gate
from .prompts import EDITOR_RENUMBER_NOTICE, build_editor_prompt, editor_patches, patch_instructions, with_condition
from .rewrite import rewritten_text

logger = logging.getLogger(__name__)

MAX_EDITOR_ITERATIONS = 3

# How many recent assistant messages the cross-message repetition scanners (phrase + structural) compare the draft against.
AUDIT_BASELINE_WINDOW = 20


def feedback_active(feedback_fragments: Sequence[Mapping[str, Any]], *, agent_on: bool) -> bool:
    """Return True when the shared tools blob offers ``give_feedback``: the Agent on and at least one feedback fragment.

    *agent_on* is passed in (rather than recomputed) so ``agent_enabled`` stays the single source of truth. Whether the step
    runs this turn also takes the Post-Writer Fragments switch, which the blob deliberately ignores so toggling it never
    rewrites the cached tools region.
    """
    return agent_on and bool(feedback_fragments)


def build_feedback_override(feedback_fragments: Sequence[Mapping[str, Any]]) -> dict:
    """Build the ``give_feedback`` tool schema from *feedback_fragments*.

    Thin wrapper over ``build_feedback_tool`` so ``build_writer_tools_blob`` reaches the schema through the editor module rather
    than importing the schema builder directly -- symmetric to ``build_direct_scene_override``.
    """
    return build_feedback_tool(feedback_fragments)


def _build_audit_text(draft: str, previous_assistant_msgs: list[str]) -> str:
    """Concatenate previous assistant messages (oldest->newest) with *draft*
    so repetition detectors can see cross-message patterns."""
    if not previous_assistant_msgs:
        return draft
    context = "\n\n".join(reversed(previous_assistant_msgs))
    return context + "\n\n" + draft


def _baseline_window(base: CachedBase, audit_context_msgs: list[str] | None) -> list[str]:
    """The recent assistant-message window (newest first, up to AUDIT_BASELINE_WINDOW) the repetition scanners compare the draft
    against and reply-edit gates draw their previous replies from.

    Callers may pass an explicit list via *audit_context_msgs* (e.g. super-regenerate, which excludes the message being
    replaced); when None the window is derived from the cached prefix.
    """
    if audit_context_msgs is not None:
        return audit_context_msgs[:AUDIT_BASELINE_WINDOW]
    window: list[str] = []
    for msg in reversed(base.prefix):
        if msg.get("role") == "assistant":
            # Assistant history is always plain text; the multimodal list form only ever rides user messages, so a non-str body
            # has nothing to contribute to the repetition window.
            content = msg.get("content", "")
            if isinstance(content, str):
                window.append(content)
                if len(window) >= AUDIT_BASELINE_WINDOW:
                    break
    return window


async def _run_contextual_audit(
    draft: str,
    phrase_bank: list[PhraseGroup],
    previous_assistant_msgs: list[str],
    audit_toggles: dict | None = None,
    user_message: str = "",
) -> tuple[AuditReport, list[Target]]:
    """Run the audit on *draft* with cross-message context, filtered to the draft.

    ``user_message`` is the user's immediately-preceding message; the anti-echo scanner uses it to flag the draft parroting it
    back as a question.

    Returns ``(report, targets)``. The targets are the ids the model will be given, resolved against *this* draft -- they go
    stale the moment the draft changes, so every re-audit rebuilds them and they travel with the report they were numbered for.
    """
    full_text = _build_audit_text(draft, previous_assistant_msgs)
    # run_audit is CPU-bound; offload it so the single event loop stays free for
    # concurrent requests (e.g. the expression classifier polling during audit).
    raw_report = await asyncio.to_thread(
        run_audit,
        full_text,
        phrase_bank,
        assistant_messages=previous_assistant_msgs,
        structural_text=draft,
        user_message=user_message,
        audit_toggles=audit_toggles,
    )
    filtered = filter_audit_report_to_text(raw_report, draft)
    return filtered, build_targets(filtered, draft)


def _editor_done_event(
    draft: str | None, debug_parts: list[str], t0: float, tool_calls: list[ParsedToolCall] | None = None
) -> dict:
    """Build a done event dict for the editor pass."""
    event: dict[str, Any] = {
        "type": "done",
        "draft": draft,
        "debug": "\n---\n".join(debug_parts),
        "elapsed": int((time.monotonic() - t0) * 1000),
    }
    if tool_calls is not None:
        event["tool_calls"] = tool_calls
    return event


async def editor_pass(
    client: LLMClient,
    base: CachedBase,
    effective_msg: str,
    draft: str,
    settings: Settings,
    phrase_bank: list[PhraseGroup],
    audit_enabled: bool = True,
    *,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    audit_context_msgs: list[str] | None = None,
    writer_request: Sequence[ChatMessage] | None = None,
    feedback_fragments: Sequence[Mapping[str, Any]] | None = None,
    reply_edit_fragments: Sequence[Mapping[str, Any]] | None = None,
    judge_config: JudgeConfig | None = None,
    macros: Macros | None = None,
    subject_history: Sequence[TaggedReply] | None = None,
    timing_entries: list[GenerationTimingRow] | None = None,
    conditions: ConditionInputs,
) -> AsyncIterator[Mapping[str, Any]]:
    """Run the audit/edit loop, the subject fixation edit, recast and rewrite fragments, and feedback.

    The audit loop and subject fixation edit run before the recast and rewrite fragments, or after them when
    ``editor_audit_after_fragments`` is set. Feedback always reads the final draft.

    *subject_history* (newest first) turns the subject fixation edit on; None leaves it off. *conditions* is what fragment
    conditions read besides the draft, which each one takes as it stands at its turn.

    A failing call does not end the pass. Its sub-step reports it as a ``failure`` event and keeps what its finished calls
    produced; the later sub-steps still run on the best draft reached.
    """
    t0 = time.monotonic()
    # Every sub-step replays the Writer's exact messages, so each extends the writer's KV-cached prefix instead of forking
    # off the bare base.prefix. They also share the editor's reasoning toggle: they are sub-steps, not separate passes.
    writer_msg: Sequence[ChatMessage] = (
        writer_request if writer_request is not None else [{"role": "user", "content": effective_msg}]
    )

    done: dict = {"type": "done", "draft": None, "debug": "", "elapsed": 0}
    # A None draft means "unchanged"; an empty string remains a meaningful edit result.
    final_text = draft

    def add_calls(calls: Sequence[Any] | None) -> None:
        if calls:
            done["tool_calls"] = [*(done.get("tool_calls") or []), *calls]

    async def auditor_steps() -> AsyncIterator[Mapping[str, Any]]:
        """The Output Auditor's edit loop, then its subject fixation edit, on the draft as it stands."""
        nonlocal final_text
        if audit_enabled and final_text and not client.is_aborted:
            yield {"type": "step", "step": "output_auditor"}
            async for ev in _editor_events(
                timed_events(
                    _run_edit_loop(
                        client,
                        base,
                        effective_msg,
                        final_text,
                        settings,
                        phrase_bank,
                        writer_request=writer_msg,
                        kv_tracker=kv_tracker,
                        reasoning_on=reasoning_on,
                        reasoning_prefill=reasoning_prefill,
                        audit_context_msgs=audit_context_msgs,
                    ),
                    timing_entries,
                    "editor",
                    "Output Auditor",
                    stopped=lambda: client.is_aborted,
                )
            ):
                if ev["type"] == "done":
                    done["debug"] = ev["debug"]
                    add_calls(ev.get("tool_calls"))
                    if ev["draft"] is not None:
                        final_text = ev["draft"]
                else:
                    yield ev

        if subject_history is not None and final_text and not client.is_aborted:
            async for ev in _editor_events(
                _reporting_failures(
                    timed_events(
                        subject_fixation_step(
                            client,
                            base,
                            final_text,
                            settings,
                            subject_history,
                            writer_request=writer_msg,
                            kv_tracker=kv_tracker,
                            reasoning_on=reasoning_on,
                            reasoning_prefill=reasoning_prefill,
                        ),
                        timing_entries,
                        "editor",
                        "Subject fixation",
                        stopped=lambda: client.is_aborted,
                    ),
                    during="subject_fixation",
                    note="Subject fixation edit failed; keeping the draft",
                )
            ):
                if ev["type"] == "done":
                    fixed: ReplyEditResult = ev["result"]
                    final_text = fixed.draft
                    add_calls(fixed.tool_calls)
                else:
                    yield ev

    # The auditor runs before recast and rewrite fragments, or after them when the user asks it to clean up their output.
    audit_after = bool(settings.get("editor_audit_after_fragments", 0))
    if not audit_after:
        async for ev in auditor_steps():
            yield ev

    # Recast and rewrite fragments run as one ordered step, which names each kind as it starts.
    if reply_edit_fragments and not client.is_aborted:
        async for ev in _editor_events(
            reply_edit_step(
                client,
                base,
                final_text,
                settings,
                reply_edit_fragments,
                writer_request=writer_msg,
                effective_msg=effective_msg,
                conditions=conditions,
                judge_config=judge_config,
                recent_replies=_baseline_window(base, audit_context_msgs),
                macros=macros,
                timing_entries=timing_entries,
                kv_tracker=kv_tracker,
                reasoning_on=reasoning_on,
                reasoning_prefill=reasoning_prefill,
            )
        ):
            if ev["type"] == "done":
                edits: ReplyEditResult = ev["result"]
                final_text = edits.draft
                add_calls(edits.tool_calls)
            else:
                yield ev

    if audit_after:
        async for ev in auditor_steps():
            yield ev

    done["feedback"] = {}
    if feedback_fragments and final_text and not client.is_aborted:
        # Conditions narrow the live view only; the tools blob offers every defined feedback fragment, so it stays cached.
        feedback_fragments, records = _feedback_conditions(
            feedback_fragments, replace(conditions, draft=final_text), macros=macros
        )
        add_calls(records)
    if feedback_fragments and final_text and not client.is_aborted:
        yield {"type": "step", "step": "feedback"}
        async for ev in _editor_events(
            _reporting_failures(
                timed_events(
                    feedback_step(
                        client,
                        base,
                        final_text,
                        settings,
                        feedback_fragments,
                        writer_request=writer_msg,
                        kv_tracker=kv_tracker,
                        reasoning_on=reasoning_on,
                        reasoning_prefill=reasoning_prefill,
                    ),
                    timing_entries,
                    "editor",
                    "Feedback fragments (combined)",
                    stopped=lambda: client.is_aborted,
                ),
                during="feedback",
                note="Feedback step failed; the reply keeps no feedback",
            )
        ):
            if ev["type"] == "done":
                fb: FeedbackResult = ev["result"]
                done["feedback"] = fb.values
                # A feedback fragment fires when it returned a value, as a Director field does.
                for fragment_id in fb.values:
                    yield {"type": "fired", "fragment_id": fragment_id}
            else:
                yield ev

    done["draft"] = final_text if final_text != draft else None
    # elapsed covers the whole editor pass, feedback sub-step included (the edit loop's own elapsed only timed the loop).
    done["elapsed"] = int((time.monotonic() - t0) * 1000)
    yield done


def _feedback_conditions(
    fragments: Sequence[Mapping[str, Any]],
    inputs: ConditionInputs,
    *,
    macros: Macros | None,
) -> tuple[list[Mapping[str, Any]], list[ParsedToolCall]]:
    """The feedback fragments whose conditions hold on *draft*, each with ``{{condition}}`` filled, and the conditions'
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


async def _editor_events(events: AsyncIterator[Mapping[str, Any]]) -> AsyncIterator[Mapping[str, Any]]:
    """A sub-step's events as the editor pass relays them: reasoning on the editor channel, edits, failures, and its ``done``."""
    async for ev in events:
        if ev["type"] == "reasoning":
            yield {**reasoning_delta_event(ev), "pass": "editor"}
        elif ev["type"] in ("step", "draft_update", "fired", "failure", "done"):
            yield ev


async def _reporting_failures(
    events: AsyncIterator[Mapping[str, Any]], *, during: str, note: str
) -> AsyncIterator[Mapping[str, Any]]:
    """Pass *events* through, turning a failure that escapes them into a ``failure`` event *during* that step, logged with
    *note*. The draft stays what the last ``done`` or ``draft_update`` made it."""
    try:
        async for event in events:
            yield event
    except Exception as exc:
        logger.exception(note)
        yield {"type": "failure", "during": during, "label": "", "error": exc}


async def editor_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    turn_message: str,
    phrase_bank: list[PhraseGroup] | None,
    feedback_fragments: Sequence[Mapping[str, Any]],
    reply_edit_fragments: Sequence[Mapping[str, Any]] = (),
    editor_audit_history: Sequence[Mapping[str, Any]] | None,
    kv_tracker: KVCacheTracker,
    judge_config: JudgeConfig | None = None,
    macros: Macros | None = None,
    history: Sequence[Mapping[str, Any]] | None = None,
    speaker_member_id: str | None = None,
) -> AsyncIterator[CoreTurnEvent]:
    """Gating + writer->editor boundary event + editor pass + event translation.

    Decides whether the editor runs (the audit, reply edits or feedback wanted, given a non-empty draft), emits the ``writer_done``
    boundary, then runs :func:`editor_pass` and folds the results back into *state* (``resp_text``, ``reasoning_editor``,
    ``feedback_values``, ``latency``).
    """
    # The feedback step is an editor sub-step (it runs on the final text), not a top-level pass: it shares the editor's
    # reasoning channel and timing and surfaces only its user-facing note. Feedback, recast and rewrite fragments are Post-Writer
    # fragments, gated on that switch (under the Agent) and on at least one enabled fragment, so their LLM calls are fully
    # opt-in. Because they are folded in here, we still enter the editor pass (with audit editing disabled) when only fragment
    # work is wanted.
    post_writer_on = post_writer_enabled(settings)
    feedback_needed = post_writer_on and bool(feedback_fragments)
    # Cooldowns of the fragments that fire here; the caller has already dropped the resting ones.
    cooldowns = {
        str(fragment["id"]): int(fragment.get("cooldown_turns") or 0)
        for fragment in (*feedback_fragments, *reply_edit_fragments)
    }
    reply_edits_needed = post_writer_on and bool(reply_edit_fragments)
    editor_will_run = bool(state.resp_text and (cfg.audit_enabled or reply_edits_needed or feedback_needed))

    # writer_done says whether an Editor sub-step follows; each sub-step emits its own step_start.
    yield {"event": "writer_done", "data": {"editor_will_run": editor_will_run}}

    if editor_will_run:
        logger.info(
            "Editor pass starting (draft=%d chars, phrase_bank=%d groups, audit=%s, reply_edits=%s, feedback=%s)",
            len(state.resp_text),
            len(phrase_bank) if phrase_bank else 0,
            cfg.audit_enabled,
            reply_edits_needed,
            feedback_needed,
        )
        # The draft the browser was last told is authoritative.
        announced = state.resp_text
        # A steered regenerate audits the original branch, without the reply it replaces. Keep the rows so duplicate text
        # cannot admit that reply; each scanner applies its own window, and subject tagging filters by group speaker first.
        editor_audit_msgs = None
        if editor_audit_history is not None:
            history = editor_audit_history
            editor_audit_msgs = [m["content"] for m in reversed(history) if m.get("role") == "assistant"]
        # The turn's own message is never in history yet. A turn without one (a later group speaker, /speak) finds the user's
        # newest message there already; an empty one counts as none, as exchange_history treats it.
        transcript = [(str(m.get("role") or ""), str(m.get("content") or "")) for m in history or ()]
        conditions = ConditionInputs("", [*transcript, ("user", turn_message)] if turn_message else transcript)
        subject_history = None
        if cfg.audit_enabled and history is not None and subjects_enabled(settings):
            try:
                subject_history = await branch_tags(history, HISTORY_WINDOW, speaker_member_id)
            except Exception as exc:
                logger.exception("Subject tagging of the history failed; skipping the subject fixation edit")
                yield step_failure_warning(exc, "subject_fixation", stage=STAGE_EDITOR)
        # A failed Editor call does not abort the turn: editor_pass keeps the best draft reached and reports the failure as a
        # non-terminal ``warning``. A failure outside the sub-steps' own reporting, such as the initial audit, lands here.
        async for event in _reporting_failures(
            editor_pass(
                cfg.agent_lane.client,
                cfg.agent_lane.base,
                state.effective_msg,
                state.resp_text,
                settings,
                phrase_bank or [],
                cfg.audit_enabled,
                kv_tracker=kv_tracker,
                reasoning_on=cfg.editor_reasoning_on,
                reasoning_prefill=cfg.editor_reasoning_prefill,
                audit_context_msgs=editor_audit_msgs,
                writer_request=state.writer_request,
                reply_edit_fragments=reply_edit_fragments if reply_edits_needed else None,
                feedback_fragments=feedback_fragments if feedback_needed else None,
                judge_config=judge_config,
                macros=macros,
                subject_history=subject_history,
                timing_entries=state.latency_breakdown,
                conditions=conditions,
            ),
            during="editor",
            note="Editor pass failed; keeping the draft it had reached",
        ):
            if event["type"] == "step":
                yield {"event": "step_start", "data": {"step": event["step"]}}
            elif event["type"] == "failure":
                yield step_failure_warning(event["error"], event["during"], stage=STAGE_EDITOR, label=event.get("label", ""))
            elif event["type"] == "reasoning":
                # Feedback reasoning is folded into the editor channel (it is an
                # editor sub-step, so it shares the Editor reasoning toggle and box).
                yield {"event": "reasoning", "data": {"pass": "editor", "delta": state.add_reasoning("editor", event)}}
            elif event["type"] == "draft_update":
                # Each one is a finished patch batch, rewrite, or fragment edit, so the turn keeps it if it is stopped before
                # ``done``. To the browser it stays a cosmetic paint: ``writer_rewrite`` below is still the one announcement of
                # the Editor's result.
                state.resp_text = event["draft"]
                yield {"event": "draft_update", "data": {"draft": event["draft"]}}
            elif event["type"] == "fired":
                # Applied as it happens, like a draft update, so a stopped turn still saves the cooldown its edit started.
                state.fragment_cooldowns = cooldown.fire(state.fragment_cooldowns, [event["fragment_id"]], cooldowns)
            elif event["type"] == "done":
                refined_draft = event["draft"]
                state.resp_text = announced if refined_draft is None else refined_draft
                if state.resp_text != announced:
                    announced = state.resp_text
                    yield {"event": "writer_rewrite", "data": {"refined_text": state.resp_text}}
                if event.get("tool_calls"):
                    # On state.calls too, so the saved log lists them as the live Inspector does after merging ``editor_done``.
                    state.calls = [*state.calls, *event["tool_calls"]]
                    yield {"event": "editor_done", "data": {"tool_calls": event["tool_calls"]}}
                state.feedback_values = event.get("feedback", {}) or {}
                if state.feedback_values:
                    yield {"event": "feedback", "data": {"values": state.feedback_values}}
        # A pass that failed outside its sub-steps ends without ``done``; the
        # draft it had reached is still the reply, so announce it.
        if state.resp_text != announced:
            yield {"event": "writer_rewrite", "data": {"refined_text": state.resp_text}}
        yield latency_event(state)
    else:
        logger.info(
            "Editor pass skipped (audit=%s, reply_edits=%s, feedback=%s, draft=%d chars)",
            cfg.audit_enabled,
            reply_edits_needed,
            feedback_needed,
            len(state.resp_text),
        )


async def _run_edit_loop(
    client: LLMClient,
    base: CachedBase,
    effective_msg: str,
    draft: str,
    settings: Settings,
    phrase_bank: list[PhraseGroup],
    *,
    writer_request: Sequence[ChatMessage],
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    audit_context_msgs: list[str] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Run the audit edit loop.

    Yield reasoning, whole draft_update snapshots after mutations, failure on a failed iteration, then done with the final
    draft/debug/elapsed. Stopped turns retain completed draft updates. *writer_request* is the Writer's exact messages after history,
    replayed so the editor extends the Writer's KV-cached prefix.
    """
    t0 = time.monotonic()

    # The tools blob lives on the shared ``base`` (built once by the orchestrator from the same enabled-tool set as the director
    # and writer). The editor never rebuilds or narrows it: the schemas sit inside the cached prefix, so changing the list
    # mid-loop would bust the KV cache every iteration. Which single tool the model must call is steered entirely by tool_choice
    # (see _pick_tool_choice, recomputed each iteration) while base.tools stays byte-identical throughout. A forced call can
    # only name a tool that blob already carries, so a rewrite needs ``editor_rewrite`` there. The blob offers it whenever the
    # Agent is on, so structural repetition can ask for a whole-draft rewrite.
    can_rewrite = any(schema["function"]["name"] == "editor_rewrite" for schema in base.tools)

    loop = _EditLoop(
        client=client,
        base=base,
        phrase_bank=phrase_bank,
        effective_msg=effective_msg,
        draft=draft,
        reasoning_on=reasoning_on,
        params={**extract_hyperparams(settings, lane="agent"), **reasoning_cfg(reasoning_on, reasoning_prefill)},
        kv_tracker=kv_tracker,
        audit_toggles=settings.get("editor_audit_toggles") or None,
        # audit_context_msgs lets callers override which messages are used, so that super-regenerate doesn't compare the new
        # draft against the message it replaced.
        assistant_messages=_baseline_window(base, audit_context_msgs),
        can_rewrite=can_rewrite,
    )
    await loop.initial_audit()

    if skip := loop.skip_reason():
        logger.info("Editor: %s, skipping LLM loop", skip)
        yield _editor_done_event(None, loop.debug_parts, t0)
        return

    loop.start(writer_request)
    async for event in loop.run():
        yield event

    elapsed = int((time.monotonic() - t0) * 1000)
    changed = loop.draft != draft
    logger.info("Editor: done in %dms, changed=%s, final_draft=%d chars", elapsed, changed, len(loop.draft))
    yield _editor_done_event(loop.draft if changed else None, loop.debug_parts, t0, loop.calls)


class _Request(NamedTuple):
    """One editor call's prompt and the report it carries; see :func:`_build_editor_request`."""

    prompt: str
    report_text: str
    # The audit categories whose patching rules the prompt carries, or None for a rewrite request.
    ruled: frozenset[str] | None


@dataclass(slots=True)
class _EditLoop:
    """The edit loop's inputs and what it carries from one iteration to the next.

    *report*, *targets*, *rewrite*, and *request* always describe the current *draft*: every edit re-audits, so the ids the
    next call is given number the draft it will patch. *trailing* is the WireMessage buffer the loop mutates in place
    (assistant tool_calls, tool-role results) and hands to ``base.complete_into`` each iteration; ``base.prefix`` stays the
    shared, frozen cached bottom, so the loop can only ever change the top of the stack.
    """

    client: LLMClient
    base: CachedBase
    phrase_bank: list[PhraseGroup]
    effective_msg: str
    draft: str
    # Thinking models get each iteration replayed as structured tool-use/tool-result turns (role=tool); non-thinking models a
    # flat recap that swaps the draft and request in place.
    reasoning_on: bool
    # Sampling and reasoning parameters, the same for every call.
    params: dict[str, Any]
    kv_tracker: KVCacheTracker | None
    # Per-scanner on/off map persisted in settings; None falls back to all-on.
    audit_toggles: dict | None
    assistant_messages: list[str]
    can_rewrite: bool
    report: AuditReport = field(default_factory=AuditReport.clean)
    targets: list[Target] = field(default_factory=list)
    rewrite: bool = False
    request: _Request = _Request("", "", None)
    trailing: list[WireMessage] = field(default_factory=list)
    # The patching rules the conversation carries, for the structured replay, whose tool results must add any a later report
    # needs; None until a patch request has been sent.
    rules_shown: set[str] | None = None
    prev_issues: int = 0
    calls: list[ParsedToolCall] = field(default_factory=list)
    # At most one extra iteration per pass is spent explaining a guard rejection; see _explain_rejection.
    guard_retry_spent: bool = False
    debug_parts: list[str] = field(default_factory=list)

    async def audit(self) -> None:
        """Audit the draft, then re-decide the rewrite and render the next request."""
        self.report, self.targets = await _run_contextual_audit(
            self.draft, self.phrase_bank, self.assistant_messages, self.audit_toggles, self.effective_msg
        )
        self.rewrite = _rewrite_due(self.report, can_rewrite=self.can_rewrite)
        self.request = _build_editor_request(self.report, self.targets, rewrite=self.rewrite)

    async def initial_audit(self) -> None:
        """Audit the Writer's draft and record the report in the debug log."""
        logger.info(
            "Editor: audit on draft (%d chars), %d previous messages, %d phrase groups",
            len(self.draft),
            len(self.assistant_messages),
            len(self.phrase_bank),
        )
        await self.audit()
        _log_initial_audit(self.report, self.targets)
        self.debug_parts.append(f"Initial audit ({self.report.total_issues} issues):\n{self.request.report_text}")

    def skip_reason(self) -> str:
        """Why the loop has nothing to ask the model, or ``""`` when it does."""
        if self.report.is_clean:
            return "audit clean"
        if not self.base.tools:
            return "no editor tools applicable"
        if not self.targets and not self.rewrite:
            return f"{self.report.total_issues} issue(s), none addressable"
        return ""

    def start(self, writer_request: Sequence[ChatMessage]) -> None:
        """Open the replay buffer: the Writer's request, its draft, and the first edit request."""
        self.trailing = [
            *replay_reply(writer_request, self.draft),
            {"role": "user", "content": self.request.prompt},
        ]
        self.rules_shown = set(self.request.ruled) if self.request.ruled is not None else None
        self.prev_issues = self.report.total_issues

    async def run(self) -> AsyncIterator[Mapping[str, Any]]:
        """Iterate until an iteration stops the loop or MAX_EDITOR_ITERATIONS run out.

        A failed iteration stops editing but keeps what the finished iterations produced.
        """
        for n in range(1, MAX_EDITOR_ITERATIONS + 1):
            if self.client.is_aborted:
                logger.info("Editor: abort signal detected at iteration %d, stopping", n)
                return
            if logger.isEnabledFor(logging.DEBUG):
                messages = [*self.base.prefix, *self.trailing]
                logger.debug(
                    "Editor iteration %d/%d, %d issues remaining, sending %d messages to LLM:\n%s",
                    n,
                    MAX_EDITOR_ITERATIONS,
                    self.report.total_issues,
                    len(messages),
                    json.dumps(messages, default=str, indent=2),
                )
            try:
                resp: CompletionMessage = {}
                async for event in self.base.complete_into(
                    self.client,
                    resp,
                    label="editor",
                    trailing=self.trailing,
                    tool_choice=_pick_tool_choice(self.rewrite),
                    kv_tracker=self.kv_tracker,
                    **self.params,
                ):
                    yield event
                settle = self._apply(resp, n)
                if settle is None:
                    return
                yield {"type": "draft_update", "draft": self.draft}
                if not await settle():
                    return
            except Exception as e:
                logger.error("Editor iteration %d failed: %s", n, e, exc_info=True)
                self.debug_parts.append(f"Iteration {n} error: {e}")
                yield {"type": "failure", "during": "output_auditor", "label": "", "error": e}
                return
        logger.warning(
            "Editor: hit max iterations (%d) with %d issues remaining", MAX_EDITOR_ITERATIONS, self.report.total_issues
        )

    def _apply(self, resp: CompletionMessage, n: int) -> Callable[[], Awaitable[bool]] | None:
        """Apply the edit *resp* calls for and return the re-audit that settles it; None when the loop stops here instead."""
        # A stop cuts the call short: a half-streamed rewrite or patch list is
        # not an edit, so the draft stays what the finished iterations made it.
        if self.client.is_aborted:
            logger.info("Editor iteration %d: stopped mid-call, discarding its output", n)
            return None
        self.debug_parts.append(f"Iteration {n} response:\n{json.dumps(resp, default=str)}")
        finish_reason = resp.get("finish_reason") or resp.get("stop_reason")
        if finish_reason:
            logger.info("Editor iteration %d: finish_reason=%s", n, finish_reason)

        parsed = parse_tool_calls(resp)
        if not parsed:
            outcome = "empty" if not resp else f"finish_reason={finish_reason}"
            logger.info("Editor iteration %d: no tool call (resp=%s), stopping", n, outcome)
            return None
        self.calls.extend(parsed)
        if any(tc["name"] == "editor_rewrite" for tc in parsed):
            return self._apply_rewrite(parsed, resp, n)
        if patch_call := next((tc for tc in parsed if tc["name"] == "editor_apply_patch"), None):
            return self._apply_patches(patch_call, resp, n)
        logger.info("Editor iteration %d: unrecognised tool call, stopping", n)
        return None

    def _apply_rewrite(
        self, calls: Sequence[ParsedToolCall], resp: CompletionMessage, n: int
    ) -> Callable[[], Awaitable[bool]] | None:
        rewritten = rewritten_text(calls, resp, label=f"Editor iteration {n}")
        if not rewritten:
            return None
        pre_len = len(self.draft)
        self.draft = rewritten
        logger.info("Editor iteration %d: rewrite applied, draft %d→%d chars", n, pre_len, len(rewritten))
        self.debug_parts.append(f"Iteration {n}: rewrite applied ({pre_len}→{len(rewritten)} chars)")
        return partial(self._after_rewrite, resp)

    def _apply_patches(self, call: ParsedToolCall, resp: CompletionMessage, n: int) -> Callable[[], Awaitable[bool]] | None:
        patches = call.get("arguments", {}).get("patches", [])
        if not patches:
            logger.info("Editor iteration %d: empty patches, stopping", n)
            return None
        pre_len = len(self.draft)
        # `targets` are the ids that numbered the report this call answered;
        # the re-audit in _after_patches replaces them for the next iteration.
        self.draft, errors = apply_id_patches(self.draft, self.targets, patches)
        logger.info("Editor iteration %d: applied %d patches, draft %d→%d chars", n, len(patches), pre_len, len(self.draft))
        for e in errors:
            logger.warning("Editor iteration %d patch error: %s", n, e)
        return partial(self._after_patches, resp, errors, n)

    async def _after_rewrite(self, resp: CompletionMessage) -> bool:
        await self.audit()
        self.debug_parts.append(f"Post-rewrite audit ({self.report.total_issues} issues):\n{self.request.report_text}")
        if self.report.is_clean or self._none_addressable():
            return False
        self._queue(resp, [])
        return True

    async def _after_patches(self, resp: CompletionMessage, errors: list[PatchError], n: int) -> bool:
        await self.audit()
        logger.info("Editor iteration %d: post-audit — %d issues", n, self.report.total_issues)
        self.debug_parts.append(f"Post-iteration {n} audit ({self.report.total_issues} issues):\n{self.request.report_text}")
        explain_rejection = self._explain_rejection(errors, n)
        if self.report.is_clean and not explain_rejection:
            return False
        if self._none_addressable():
            return False
        if self.report.total_issues >= self.prev_issues and not explain_rejection:
            logger.info("Editor: no progress (%d → %d issues), stopping", self.prev_issues, self.report.total_issues)
            return False
        self._queue(resp, errors)
        return True

    def _none_addressable(self) -> bool:
        if self.targets or self.rewrite:
            return False
        logger.info("Editor: %d issue(s) left, none addressable, stopping", self.report.total_issues)
        return True

    def _explain_rejection(self, errors: list[PatchError], n: int) -> bool:
        """Whether to spend one extra structured iteration delivering a protected-sequence rejection via tool-result errors.

        Only while a target remains; otherwise the unchanged issue count would stop before feedback reaches the model. Flat
        recaps have no tool-result slot and keep the original span.
        """
        rejected = [e for e in errors if e.kind == PatchErrorKind.PROTECTED_SEQUENCE]
        if not (rejected and self.reasoning_on and not self.guard_retry_spent and self.targets):
            return False
        self.guard_retry_spent = True
        logger.info(
            "Editor iteration %d: %d patch(es) rejected by the protected-sequence guard, continuing once to tell the model why",
            n,
            len(rejected),
        )
        self.debug_parts.append("Protected-sequence rejection replayed to the model:\n" + "\n".join(rejected))
        return True

    def _queue(self, resp: CompletionMessage, errors: list[PatchError]) -> None:
        """Hand the model the edited draft's re-audit for the next call.

        The structured replay shows the model its exact call, in the form it was trained on, with the re-audit as every tool
        call's result (see :func:`_tool_result_text`). It is the one replay that shows the model its old ids next to a fresh
        report, so the result states the renumbering rather than leaving it to be inferred. The flat recap swaps the draft and
        the request in place so the message list stays flat.
        """
        self.prev_issues = self.report.total_issues
        if not self.reasoning_on:
            self.trailing[-2] = {"role": "assistant", "content": self.draft}
            self.trailing[-1] = {"role": "user", "content": self.request.prompt}
            return
        tool_calls = resp.get("tool_calls", [])
        recap: AssistantToolMessage = {
            "role": "assistant",
            "content": resp.get("content") or "",
            "tool_calls": tool_calls,
            **replay_reasoning(resp),
        }
        self.trailing.append(recap)
        if not tool_calls:
            return
        rules, self.rules_shown = _owed_patch_rules(self.request.ruled, self.rules_shown)
        result = _tool_result_text(errors, self.request.report_text, renumbered=bool(self.targets), rules=rules)
        for tc in tool_calls:
            self.trailing.append({"role": "tool", "tool_call_id": tc.get("id", ""), "content": result})


def _log_initial_audit(report: AuditReport, targets: Sequence[Target]) -> None:
    logger.info(
        "Editor: initial audit — %d issues (cliches=%d, openers=%d, templates=%d, not_but=%d, phrases=%d, echoes=%d, "
        "structural=%d, negated=%d) → %d target(s)",
        report.total_issues,
        report.cliche_result.flagged_count,
        len(report.monotony_result.flagged_openers),
        len(report.template_result.flagged_templates),
        len(report.not_but_result),
        len(report.phrase_result.flagged_phrases) if report.phrase_result else 0,
        len(report.echo_result.flagged_echoes) if report.echo_result else 0,
        int(_structural_rewrite_needed(report)),
        len(report.negation_findings),
        len(targets),
    )


def _structural_rewrite_needed(report: AuditReport) -> bool:
    return report.structural_repetition_result is not None and report.structural_repetition_result.is_repetitive


def _rewrite_due(report: AuditReport, *, can_rewrite: bool) -> bool:
    """Whether this iteration forces ``editor_rewrite`` instead of patching.

    Only a finding with no span to patch calls for a whole-draft rewrite: structural repetition. It needs *can_rewrite*, the
    shared tools blob carrying ``editor_rewrite``: forcing a tool the request does not carry gets prose back, never a call. A
    finding that resolved to no target is not one of them; with nothing else addressable the loop stops.
    """
    return can_rewrite and _structural_rewrite_needed(report)


def _pick_tool_choice(rewrite: bool):
    """Return the ``tool_choice`` value for the editor LLM call."""
    return require_tool("editor_rewrite" if rewrite else "editor_apply_patch")["choice"]


def _build_editor_request(report: AuditReport, targets: Sequence[Target], *, rewrite: bool) -> _Request:
    """The prompt and report for one editor iteration, rendered in lockstep.

    Kept as one call because the prompt's patch/rewrite branch and the report's rendering must agree. The report is numbered
    when the call will patch and sectioned when it will rewrite: the rewrite tool takes whole text and has no ids to address,
    and a flat numbered list cannot carry the structural-repetition finding at all. A numbered report beside rewrite
    instructions offers ids no tool can take, and a sectioned report beside patch instructions offers no ids at all. *rewrite*
    is :func:`_rewrite_due` for this report.
    """
    report_text = format_report(report) if rewrite else format_numbered_report(targets)
    has_issues = not report.is_clean
    structural = rewrite and _structural_rewrite_needed(report)
    categories = frozenset(category for target in targets for category in target.categories)
    prompt = build_editor_prompt(
        has_issues, report_text, structural_rewrite=structural, patchable=bool(targets), patch_categories=categories
    )
    patching = editor_patches(has_issues, structural, bool(targets))
    return _Request(prompt, report_text, categories if patching else None)


def _owed_patch_rules(ruled: frozenset[str] | None, shown: set[str] | None) -> tuple[str, set[str] | None]:
    """``(rules, shown)``: what a replayed tool result must add before a patch request.

    The structured replay sends later reports as tool results, not fresh prompts, so the patching rules a new report needs --
    all of them after a rewrite request, else those of newly flagged kinds -- ride the result.
    """
    if ruled is None:
        return "", shown
    return patch_instructions(ruled, shown=shown), {*(shown or ()), *ruled}


def _tool_result_text(errors: Sequence[str], report_text: str, *, renumbered: bool, rules: str = "") -> str:
    """The tool-result content fed back on the structured-replay path.

    Apply errors first (they name the ids the model just used), then the renumbering notice when the report below carries fresh
    ids, then any patching rules the report needs that the conversation lacks, then the report.
    """
    parts = []
    if errors:
        parts.append("\n".join(errors))
    if renumbered:
        parts.append(EDITOR_RENUMBER_NOTICE)
    if rules:
        parts.append(rules)
    parts.append(report_text)
    return "\n\n".join(parts)
