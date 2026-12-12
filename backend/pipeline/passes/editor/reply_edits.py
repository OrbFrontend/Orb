"""Run fragment-defined edits over the Writer draft: exact patches (recast) or a whole new draft (rewrite)."""

from __future__ import annotations

import json
import logging
import time
from collections import Counter
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from typing import Any, Literal

from ....analysis import ConditionInputs
from ....analysis.detectors.subject_fixation import confirm, nominate, presence_streaks
from ....analysis.healing import heal_deletion
from ....analysis.text.markup import narration_mask
from ....core import STRICT_MAX_RETRIES, ChatMessage, Macros, extract_hyperparams
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....core.settings import Settings
from ....database.models import GenerationTimingRow
from ....inference import CachedBase, DecisionCancelled, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting.layout import replay_reply
from ....prompting.tool_schemas import EDITOR_FIND_REPLACE_CHOICE, EDITOR_REWRITE_CHOICE
from ...events import step_data
from ...subject_tags import TaggedReply, tag_text
from ...timing import measure_step
from ..judge import JudgeConfig
from .gate import (
    CONDITION_MET,
    GATE_BUDGET_SECONDS,
    STRICT_RECORD_NAME,
    condition_gate,
    gate_question,
    judge_gate,
    strict_gates,
)
from .prompts import build_recast_prompt, build_rewrite_prompt, build_subject_fixation_prompt, with_condition
from .rewrite import rewritten_text
from .subject_repeats import repeat_scores

logger = logging.getLogger(__name__)


def apply_find_replace_patches(draft: str, patches: object, *, label: str = "", narration_only: bool = False) -> str:
    """Apply valid exact patches sequentially, skipping every unsafe entry.

    A patch is safe only when it has string ``find`` and ``replace`` values, the find is non-empty and differs from the
    replacement, and the evolving draft contains exactly one case-sensitive match; with *narration_only*, edits must preserve
    the original draft's dialogue, including when a deletion heals its seam. Invalid entries do not prevent later valid patches
    from being considered; each one skipped is logged with its reason, under the fragment *label*.
    """
    if not isinstance(patches, list):
        if patches is not None:
            logger.warning("Find/replace %r: patches is not a list, nothing applied: %r", label, patches)
        return draft

    current = draft
    # Keep the original speech protected even if edits remove the markup that identified bare dialogue.
    mask = narration_mask(draft) if narration_only else None
    for index, patch in enumerate(patches):
        reason = ""
        if not isinstance(patch, Mapping):
            reason = "not a find/replace object"
        else:
            find = patch.get("find")
            replace = patch.get("replace")
            if not isinstance(find, str) or not isinstance(replace, str):
                reason = "find and replace must both be strings"
            elif not find:
                reason = "empty find"
            elif find == replace:
                reason = "replace repeats the find"
            else:
                first = current.find(find)
                if first < 0:
                    reason = "find not found in the draft"
                elif current.find(find, first + 1) >= 0:
                    reason = "find matches more than one place"
                elif mask is not None and not all(mask[first : first + len(find)]):
                    reason = "find reaches into dialogue"
                else:
                    start, end = first, first + len(find)
                    if not replace.strip():
                        start, end, replace = heal_deletion(current, start, end)
                    # Healing may trim boundary whitespace, but cannot change protected speech.
                    if mask is not None and any(not mask[i] and not current[i].isspace() for i in range(start, end)):
                        reason = "healed deletion reaches into dialogue"
                    else:
                        current = current[:start] + replace + current[end:]
                        if mask is not None:
                            mask[start:end] = [True] * len(replace)
        if reason:
            logger.warning("Find/replace %r: patch %d skipped (%s): %r", label, index, reason, patch)
    return current


def _apply_find_replace_calls(
    draft: str, calls: Sequence[ParsedToolCall], *, label: str = "", narration_only: bool = False
) -> str:
    """Apply every ``editor_find_replace`` call's patches to *draft* in order."""
    patches = []
    for call in calls:
        if call.get("name") == "editor_find_replace":
            entries = call.get("arguments", {}).get("patches")
            if isinstance(entries, list):
                patches.extend(entries)
            elif entries is not None:
                logger.warning("Find/replace %r: patches is not a list, nothing applied: %r", label, entries)
    return apply_find_replace_patches(draft, patches, label=label, narration_only=narration_only)


async def _forced_edit_call(
    client: LLMClient,
    base: CachedBase,
    resp: CompletionMessage,
    draft: str,
    prompt: str,
    settings: Settings,
    *,
    writer_request: Sequence[ChatMessage],
    tool_choice: dict,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
) -> AsyncIterator[Mapping[str, Any]]:
    """One Editor call over *draft*, forced to the tool *tool_choice* names, that extends the Writer's prefix; the reply lands
    in *resp*."""
    trailing: list[ChatMessage] = [
        *replay_reply(writer_request, draft),
        {"role": "user", "content": prompt},
    ]
    async for event in base.complete_into(
        client,
        resp,
        label="editor",
        metrics_role="editor",
        trailing=trailing,
        cache_replay_len=len(trailing) - 2,  # The next edit can change both draft and instruction.
        tool_choice=tool_choice,
        kv_tracker=kv_tracker,
        **extract_hyperparams(settings, lane="agent"),
        **reasoning_cfg(reasoning_on, reasoning_prefill),
    ):
        yield event


# Each reply-edit kind's request builder and forced tool.
_KINDS: Mapping[str, tuple[Callable[..., str], dict]] = {
    "recast": (build_recast_prompt, EDITOR_FIND_REPLACE_CHOICE),
    "rewrite": (build_rewrite_prompt, EDITOR_REWRITE_CHOICE),
}


def _attempt(record: ParsedToolCall, attempt: int) -> ParsedToolCall:
    """*record*, marked with its strict *attempt* after the first."""
    if attempt > 1:
        record["arguments"]["attempt"] = attempt
    return record


def _strict_limit_record(fragment: Mapping[str, Any], edits: int) -> ParsedToolCall:
    return {
        "name": STRICT_RECORD_NAME,
        "arguments": {
            "fragment_id": fragment.get("id", ""),
            "label": fragment.get("label") or fragment.get("id", ""),
            "edits": edits,
            "reason": "edit_limit",
        },
    }


@dataclass(slots=True)
class _JudgeBudget:
    """Seconds of Judge waiting left to the gates that share it."""

    seconds: float = GATE_BUDGET_SECONDS


# What a fragment's gates say about the draft: edit it, leave it (skipped, or a retry's gates are met), or stop editing it
# (Stop, or a Skip of its call).
_Verdict = Literal["edit", "skip", "stop"]


@dataclass(slots=True)
class _Gates:
    """A reply-edit fragment's condition and Judge gate, checked before its first edit and, when strict, after each edit.

    Only a strict Judge gate is asked again, but the condition costs nothing, so a retry checks it whether it is strict or
    not: a draft it no longer holds on would not run the fragment. ``condition`` is the ``{{condition}}`` text of the latest
    check, and the re-checks share their own allowance of Judge waiting.
    """

    fragment: Mapping[str, Any]
    client: LLMClient
    calls: list[ParsedToolCall]
    conditions: ConditionInputs
    judge_config: JudgeConfig | None
    effective_msg: str
    recent_replies: Sequence[str]
    macros: Macros | None
    strict_condition: bool = False
    strict_judge: bool = False
    condition: str = ""
    rechecks: _JudgeBudget = field(default_factory=_JudgeBudget)

    def __post_init__(self) -> None:
        self.strict_condition, self.strict_judge = strict_gates(self.fragment)

    @property
    def strict(self) -> bool:
        return self.strict_condition or self.strict_judge

    async def check(self, draft: str, attempt: int, first_budget: _JudgeBudget) -> _Verdict:
        """The gates' verdict on *draft* before *attempt*; the first attempt's Judge waits on *first_budget*."""
        retry = attempt > 1
        fragment_id = self.fragment.get("id", "")
        outcome = "met" if retry else "skipped"
        if checked := condition_gate(self.fragment, replace(self.conditions, draft=draft), macros=self.macros):
            result, record, self.condition = checked
            self.calls.append(_attempt(record, attempt))
            if not result.passed:
                logger.info("Reply-edit fragment %r %s by its condition", fragment_id, outcome)
                return "skip"
        if not gate_question(self.fragment) or (retry and not self.strict_judge):
            return "edit"
        budget = self.rechecks if retry else first_budget
        started = time.monotonic()
        try:
            record = await judge_gate(
                self.judge_config,
                self.fragment,
                effective_msg=self.effective_msg,
                draft=draft,
                timeout_seconds=budget.seconds,
                recent_replies=self.recent_replies,
                macros=self.macros,
                abort=self.client.abort_token,
            )
        except DecisionCancelled:
            return "stop"
        finally:
            budget.seconds = max(0.0, budget.seconds - (time.monotonic() - started))
        self.calls.append(_attempt(record, attempt))
        if self.client.is_cut:
            return "stop"
        if not record["arguments"]["fired"]:
            logger.info("Reply-edit fragment %r %s by its gate", fragment_id, outcome)
            return "skip"
        if retry and record["arguments"]["reason"] != CONDITION_MET and not self.strict_condition:
            # A fail-open is no verdict; editing again on it alone could go on to the limit unchecked. A strict condition
            # that still holds is one, so it keeps the retries going.
            logger.warning("Strict fragment %r: the Judge could not re-check its edit; stopping", fragment_id)
            return "skip"
        return "edit"


def _kind(fragment: Mapping[str, Any]) -> str:
    return "rewrite" if fragment.get("field_type") == "rewrite" else "recast"


def _label(fragment: Mapping[str, Any]) -> str:
    return fragment.get("label") or fragment.get("injection_label") or fragment.get("id", "")


def _step_event(
    kind: str, fragments: Sequence[Mapping[str, Any]], *, index: int, total: int, retry: int = 0
) -> Mapping[str, Any]:
    """The ``step`` event announcing a *kind* call over *fragments*."""
    labels = [_label(fragment) for fragment in fragments]
    return {"type": "step", "data": step_data(kind, labels, index=index, total=total, retry=retry)}


async def _triage(gates: Sequence[_Gates], draft: str, attempt: int, budget: _JudgeBudget) -> list[_Gates] | None:
    """The gates whose verdict on *draft* is to edit, in order, or ``None`` on a Stop."""
    live: list[_Gates] = []
    for each in gates:
        verdict = await each.check(draft, attempt, budget)
        if verdict == "stop":
            return None
        if verdict == "edit":
            live.append(each)
    return live


def _edit_calls(reply_edit_fragments: Sequence[Mapping[str, Any]], *, individual: bool) -> list[list[Mapping[str, Any]]]:
    """The Editor calls the step makes, in order, each the fragments of one kind it carries.

    Individually, each fragment is its own call in ``sort_order``. Merged, every rewrite fragment shares one call and every
    recast fragment the next: recast patches match exact text, so they come after the rewrite has settled the wording.
    ``sort_order`` still orders the tasks within a call.
    """
    ordered = sorted(reply_edit_fragments, key=lambda item: item.get("sort_order", 0))
    if individual:
        return [[fragment] for fragment in ordered]
    return [call for kind in ("rewrite", "recast") if (call := [fragment for fragment in ordered if _kind(fragment) == kind])]


@dataclass(slots=True)
class ReplyEditResult:
    """The evolving draft and normalized calls produced by all fragments."""

    draft: str
    tool_calls: list[ParsedToolCall] = field(default_factory=list)


async def reply_edit_step(
    client: LLMClient,
    base: CachedBase,
    draft: str,
    settings: Settings,
    reply_edit_fragments: Sequence[Mapping[str, Any]],
    *,
    writer_request: Sequence[ChatMessage],
    effective_msg: str,
    conditions: ConditionInputs,
    judge_config: JudgeConfig | None = None,
    recent_replies: Sequence[str] = (),
    macros: Macros | None = None,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    timing_entries: list[GenerationTimingRow] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Run the fragments' forced Editor calls (see :func:`_edit_calls`): exact patches for recast fragments, a whole new draft
    for rewrite fragments. Each call edits the draft the earlier ones left, and a ``step`` event announces it: its kind, its
    fragments, and its place among the calls of that kind; a strict fragment's further edits announce themselves as retries.
    ``editor_individual_fragments`` off merges the fragments of each kind into one call.

    A fragment with a condition first evaluates it on the draft as the earlier calls left it, reading the other texts and the
    reply count from *conditions*, and is skipped when it does not hold (or fails); ``{{condition}}`` in its description then
    stands for the script and the values it read. A fragment with a gate question next asks the Judge about that draft, and
    is skipped on a no. The gate may also show the Judge some of *recent_replies* (newest first). Every first gate in the step
    shares one ``GATE_BUDGET_SECONDS`` of Judge waiting. A merged call checks all its fragments' gates on the same draft and
    carries only the fragments they let through; none makes no call.

    A strict fragment (``gate_script_strict`` or ``gate_question_strict``, on a gate that is set) checks its gates again on
    each edit that changed the draft, and edits again while every strict gate and the condition still hold, up to
    ``STRICT_MAX_RETRIES`` more times; a lenient Judge gate is asked only before the first edit. A merged retry carries only
    the strict fragments still triggering. Each strict fragment's Judge re-checks share their own ``GATE_BUDGET_SECONDS``, and
    one the Judge cannot answer ends the retries unless a strict condition still holds. Re-check records carry their
    ``attempt``, and hitting the limit adds a ``fragment_strict`` record.

    A call that fails is reported as a ``failure`` event and its fragments are skipped; the draft keeps the earlier edits and
    the later calls still run.

    Each fragment a call carried yields a ``fired`` event after the call's first ``draft_update``: a merged edit cannot be
    told apart by fragment, so every fragment in it starts its cooldown.
    """
    current = draft
    all_calls: list[ParsedToolCall] = []
    judge_budget = _JudgeBudget()
    individual = bool(settings.get("editor_individual_fragments", 1))
    calls = _edit_calls(reply_edit_fragments, individual=individual)
    totals = Counter(_kind(fragments[0]) for fragments in calls)
    made: Counter[str] = Counter()

    for fragments in calls:
        # Stop, or a Skip of the whole Editor. A skipped call ends only its own fragments: a Judge gate it cut leaves them
        # unedited, and the next call still runs.
        if client.is_cut:
            break
        kind = _kind(fragments[0])
        build_prompt, tool_choice = _KINDS[kind]
        made[kind] += 1
        index = made[kind]
        only = fragments[0] if len(fragments) == 1 else None
        only_label = _label(only) if only else ""
        with client.abort_token.skippable(kind, only_label) as scope:
            yield _step_event(kind, fragments, index=index, total=totals[kind])

            with measure_step(
                timing_entries,
                "editor",
                only_label if only else f"{kind.title()} fragments (combined)",
                fragment_id=only["id"] if only else "",
                interrupted=scope.interruption,
            ) as timing:
                checked = await _triage(
                    [
                        _Gates(each, client, all_calls, conditions, judge_config, effective_msg, recent_replies, macros)
                        for each in fragments
                    ],
                    current,
                    1,
                    judge_budget,
                )
                live = checked or []
                if checked == []:
                    timing["status"] = "skipped"
                max_edits = 1 + (STRICT_MAX_RETRIES if any(gates.strict for gates in live) else 0)
                edits = 0
                fired: set[str] = set()
                while live:
                    if edits == max_edits:
                        # Only strict fragments are still live after the first edit.
                        for gates in live:
                            all_calls.append(_strict_limit_record(gates.fragment, edits))
                            logger.warning(
                                "Strict fragment %r still triggered after %d edits; keeping the last",
                                gates.fragment["id"],
                                edits,
                            )
                        break
                    edits += 1
                    if edits > 1:
                        yield _step_event(
                            kind, [gates.fragment for gates in live], index=index, total=totals[kind], retry=edits - 1
                        )
                    label = ", ".join(_label(gates.fragment) for gates in live)
                    ids = [gates.fragment.get("id", "") for gates in live]
                    resp: CompletionMessage = {}
                    try:
                        async for event in _forced_edit_call(
                            client,
                            base,
                            resp,
                            current,
                            build_prompt(*(with_condition(gates.fragment, gates.condition) for gates in live), draft=current),
                            settings,
                            writer_request=writer_request,
                            tool_choice=tool_choice,
                            kv_tracker=kv_tracker,
                            reasoning_on=reasoning_on,
                            reasoning_prefill=reasoning_prefill,
                        ):
                            yield event
                    except Exception as exc:
                        if scope.cut:
                            break
                        timing["status"] = "failed"
                        logger.exception("%s fragments %r failed; skipping them", kind.title(), ids)
                        yield {"type": "failure", "during": kind, "label": label, "error": exc}
                        break
                    # A stop or skip cuts the call short; its edits may be half-written, so
                    # the draft keeps the earlier finished edits only.
                    if scope.cut:
                        break

                    parsed = parse_tool_calls(resp)
                    all_calls.extend(parsed)
                    before = current
                    if kind == "rewrite":
                        current = rewritten_text(parsed, resp, label=f"Rewrite fragment {label!r}") or current
                    else:
                        current = _apply_find_replace_calls(current, parsed, label=label)
                    changed = current != before
                    if changed:
                        yield {"type": "draft_update", "draft": current}
                        # A fragment fires when its call changed the draft, which starts its cooldown.
                        for fragment_id in ids:
                            if fragment_id not in fired:
                                fired.add(fragment_id)
                                yield {"type": "fired", "fragment_id": fragment_id}
                    logger.info(
                        "%s fragments %r completed (edit=%d, changed=%s): %s",
                        kind.title(),
                        ids,
                        edits,
                        changed,
                        json.dumps(resp, default=str),
                    )
                    live = [gates for gates in live if gates.strict]
                    # An edit that left the draft as it was leaves every verdict as it was too.
                    if changed and live:
                        live = await _triage(live, current, edits + 1, judge_budget) or []

    yield {"type": "done", "result": ReplyEditResult(draft=current, tool_calls=all_calls)}


async def subject_fixation_step(
    client: LLMClient,
    base: CachedBase,
    draft: str,
    settings: Settings,
    history: Sequence[TaggedReply],
    *,
    writer_request: Sequence[ChatMessage],
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
) -> AsyncIterator[Mapping[str, Any]]:
    """Tag *draft*; flag subjects every recent reply in *history* (newest first) also had, and ask the pair comparer whether
    other descriptions repeat a detail from those replies. One forced exact-edit call reduces the flagged focus in narration
    while preserving important actions and new information.

    Nothing to cut changes nothing. A stop keeps the draft."""
    tags = await tag_text(draft)
    history_tags = [reply.probs for reply in history]
    streaks = presence_streaks(tags, history_tags)
    present = {streak.category for streak in streaks}
    nominees = [category for category in nominate(tags, history_tags) if category not in present]
    if nominees:
        scores = await repeat_scores(draft, [reply.text for reply in history], nominees)
        if client.is_cut:
            return
        streaks += [streak for category in nominees if (streak := confirm(category, scores[category]))]
    if not streaks:
        return
    yield {"type": "step", "data": {"step": "subject_fixation"}}
    resp: CompletionMessage = {}
    async for event in _forced_edit_call(
        client,
        base,
        resp,
        draft,
        build_subject_fixation_prompt(streaks, draft=draft),
        settings,
        writer_request=writer_request,
        tool_choice=EDITOR_FIND_REPLACE_CHOICE,
        kv_tracker=kv_tracker,
        reasoning_on=reasoning_on,
        reasoning_prefill=reasoning_prefill,
    ):
        yield event
    calls = [] if client.is_cut else parse_tool_calls(resp)
    edited = _apply_find_replace_calls(draft, calls, label="subject_fixation", narration_only=True)
    if edited != draft:
        yield {"type": "draft_update", "draft": edited}
    logger.info("Subject fixation on %s: changed=%s", [streak.category for streak in streaks], edited != draft)
    yield {"type": "done", "result": ReplyEditResult(draft=edited, tool_calls=calls)}
