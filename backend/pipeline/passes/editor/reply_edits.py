"""Run fragment-defined edits over the Writer draft: exact patches (recast) or a whole new draft (rewrite)."""

from __future__ import annotations

import json
import logging
import time
from collections.abc import AsyncIterator, Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any

from ....analysis.detectors.subject_fixation import confirm, nominate, presence_streaks
from ....analysis.healing import heal_deletion
from ....analysis.text.markup import narration_mask
from ....core import ChatMessage, Macros, extract_hyperparams
from ....core.llm_types import CompletionMessage, ParsedToolCall
from ....core.settings import Settings
from ....database.models import GenerationTimingRow
from ....inference import CachedBase, DecisionCancelled, KVCacheTracker, LLMClient, parse_tool_calls, reasoning_cfg
from ....prompting.layout import replay_reply
from ....prompting.tool_schemas import EDITOR_FIND_REPLACE_CHOICE, EDITOR_REWRITE_CHOICE
from ...subject_tags import TaggedReply, tag_text
from ...timing import measure_step
from ..judge import JudgeConfig
from .gate import GATE_BUDGET_SECONDS, condition_gate, gate_question, gate_script, judge_gate
from .prompts import build_recast_prompt, build_rewrite_prompt, build_subject_fixation_prompt
from .rewrite import rewritten_text
from .subject_repeats import repeat_scores

logger = logging.getLogger(__name__)


def reply_edits_active(reply_edit_fragments: Sequence[Mapping[str, Any]], *, agent_on: bool) -> bool:
    """Return whether fragment-defined Editor work should run this turn."""
    return agent_on and bool(reply_edit_fragments)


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
        trailing=trailing,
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
    judge_config: JudgeConfig | None = None,
    recent_replies: Sequence[str] = (),
    macros: Macros | None = None,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    timing_entries: list[GenerationTimingRow] | None = None,
) -> AsyncIterator[Mapping[str, Any]]:
    """Run one forced Editor call per fragment in ``sort_order``: exact patches for a recast fragment, a whole new draft for a
    rewrite fragment. Each fragment edits the draft the earlier ones left, and a ``step`` event names its kind whenever the
    kind changes.

    A fragment with a condition first evaluates it on the draft as the earlier fragments left it, and is skipped when it does
    not hold (or fails); ``{{condition}}`` in its description then stands for the script and the values it read. A fragment
    with a gate question next asks the Judge about that draft, and is skipped on a no. The gate may also show the Judge some
    of *recent_replies* (newest first). Every gate in the step shares one ``GATE_BUDGET_SECONDS`` of Judge waiting.

    A fragment whose call fails is reported as a ``failure`` event and skipped; the draft keeps the earlier fragments' edits and
    the later ones still run.

    A fragment that changed the draft yields a ``fired`` event after its ``draft_update``.
    """
    current = draft
    all_calls: list[ParsedToolCall] = []
    fragments = sorted(reply_edit_fragments, key=lambda item: item.get("sort_order", 0))
    judge_allowance = GATE_BUDGET_SECONDS
    step = ""

    for fragment in fragments:
        if client.is_aborted:
            break
        kind = "rewrite" if fragment.get("field_type") == "rewrite" else "recast"
        build_prompt, tool_choice = _KINDS[kind]
        label = fragment.get("label") or fragment.get("id", "")
        if kind != step:
            step = kind
            yield {"type": "step", "step": kind}

        with measure_step(
            timing_entries,
            "editor",
            fragment.get("label") or fragment.get("injection_label") or fragment["id"],
            fragment_id=fragment["id"],
            stopped=lambda: client.is_aborted,
        ) as timing:
            condition = ""
            if gate_script(fragment):
                record, condition = condition_gate(
                    fragment,
                    draft=current,
                    previous=recent_replies[0] if recent_replies else "",
                    user=effective_msg,
                    macros=macros,
                )
                all_calls.append(record)
                if not record["arguments"]["passed"]:
                    timing["status"] = "skipped"
                    logger.info("%s fragment %r skipped by its condition", kind.title(), fragment.get("id", ""))
                    continue
            if gate_question(fragment):
                started = time.monotonic()
                try:
                    record = await judge_gate(
                        judge_config,
                        fragment,
                        effective_msg=effective_msg,
                        draft=current,
                        timeout_seconds=judge_allowance,
                        recent_replies=recent_replies,
                        macros=macros,
                        abort=client.abort_token,
                    )
                except DecisionCancelled:
                    break
                finally:
                    judge_allowance = max(0.0, judge_allowance - (time.monotonic() - started))
                all_calls.append(record)
                if client.is_aborted:
                    break
                if not record["arguments"]["fired"]:
                    timing["status"] = "skipped"
                    logger.info("%s fragment %r skipped by its gate", kind.title(), fragment.get("id", ""))
                    continue

            resp: CompletionMessage = {}
            try:
                async for event in _forced_edit_call(
                    client,
                    base,
                    resp,
                    current,
                    build_prompt(fragment, draft=current, condition=condition),
                    settings,
                    writer_request=writer_request,
                    tool_choice=tool_choice,
                    kv_tracker=kv_tracker,
                    reasoning_on=reasoning_on,
                    reasoning_prefill=reasoning_prefill,
                ):
                    yield event
            except Exception as exc:
                timing["status"] = "failed"
                logger.exception("%s fragment %r failed; skipping it", kind.title(), fragment.get("id", ""))
                yield {"type": "failure", "during": kind, "label": label, "error": exc}
                continue
            # A stop cuts the call short; its edits may be half-written, so the
            # draft keeps the earlier fragments' finished edits only.
            if client.is_aborted:
                break

            parsed = parse_tool_calls(resp)
            all_calls.extend(parsed)
            before = current
            if kind == "rewrite":
                current = rewritten_text(parsed, resp, label=f"Rewrite fragment {label!r}") or current
            else:
                current = _apply_find_replace_calls(current, parsed, label=label)
            if current != before:
                yield {"type": "draft_update", "draft": current}
                # A draft step fires when it changed the draft, which starts its cooldown.
                yield {"type": "fired", "fragment_id": fragment["id"]}

            logger.info(
                "%s fragment %r completed (changed=%s): %s",
                kind.title(),
                fragment.get("id", ""),
                current != before,
                json.dumps(resp, default=str),
            )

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
        if client.is_aborted:
            return
        streaks += [streak for category in nominees if (streak := confirm(category, scores[category]))]
    if not streaks:
        return
    yield {"type": "step", "step": "subject_fixation"}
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
    calls = [] if client.is_aborted else parse_tool_calls(resp)
    edited = _apply_find_replace_calls(draft, calls, label="subject_fixation", narration_only=True)
    if edited != draft:
        yield {"type": "draft_update", "draft": edited}
    logger.info("Subject fixation on %s: changed=%s", [streak.category for streak in streaks], edited != draft)
    yield {"type": "done", "result": ReplyEditResult(draft=edited, tool_calls=calls)}
