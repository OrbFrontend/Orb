"""Bind format and voice normalization to the post-pipeline hook."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from ..toolkit import (
    EV_DRAFT_REPLACED,
    AxisStyle,
    PostCtx,
    PostEvent,
    conversation_macros,
    forced_tool_call,
    get_workflow_config,
    local_feature_ready,
    markup_axes,
    narration_only,
    pass_reasoning,
)
from . import capture
from .config import (
    VOICE_REWRITE_LENGTH_RULE,
    VOICE_REWRITE_TOOL_NAME,
    WORKFLOW_ID,
    normalize_config,
)
from .guard import rejection, unwrap
from .normalization import normalize_to_baseline, vote_axes
from .voice import FEATURE, UNKNOWN_LABELS, VoiceLabels, drift, excuse_absent_user, labels_for, read, target

logger = logging.getLogger(__name__)

BASELINE_WINDOW = 3

# Keep the voice rewrite on a short, constant-prefix lane: it needs the draft and
# one in-voice reference, and must not undo the Editor's length guard.
_SYSTEM = (
    "You are a copy editor. You restate a passage of prose in a different narrative "
    "voice and change nothing else.\n\n"
    "RULES:\n"
    "- Change ONLY the narrative voice. Keep every story beat, every line of "
    "dialogue, the author's vocabulary, and all formatting exactly as they are.\n"
    f"- {VOICE_REWRITE_LENGTH_RULE}\n"
    "- Restate the whole passage, not an excerpt.\n"
    "- Change the person of a pronoun, never who it points to. The character who "
    "acts keeps acting and the person addressed keeps being addressed, so the "
    'speaking character\'s own actions must never become "you". Do not introduce '
    "a character, a name, or a detail the passage does not contain."
)

# One line per drifting axis. Folding two axes into a single "in X and Y" sentence buries the second inside the first one's
# trailing clause, which is how a POV phrase that has to name both parties reads once a tense is appended to it. Name the
# argument, not the function: a schema-less lane (text mode, structured output) never shows the tool, and "call `voice_rewrite`"
# there invites the model to write the call syntax into the passage itself.
_INSTRUCTION = "Restate the passage below and return the result as `rewritten_text`.\n\nREQUIRED VOICE:\n{voice}\n\n"
# The draft alone cannot say who "you" is: a reply that narrates the user's character as "he" reads as already satisfying "the
# person addressed stays you", and a bare "becomes you" swaps in the wrong party. Card and persona names cannot say it either
# ("Pokemon Simulator", "Narrator"), so the rewrite is shown the newest reply already in the target voice.
_REFERENCE = (
    "REFERENCE (an earlier passage of the same story, already in the required voice; "
    'the same people are "you" and "he", "she" or "they" as here):\n{reference}\n\n'
)
_PASSAGE = "PASSAGE:\n{draft}"


def _baseline_window(history: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Return up to three recent plain-text assistant rows, newest first."""
    window: list[Mapping[str, Any]] = []
    for msg in reversed(history):
        if msg.get("role") == "assistant":
            content = msg.get("content", "")
            if isinstance(content, str):
                window.append(msg)
                if len(window) >= BASELINE_WINDOW:
                    break
    return window


async def _voice_enabled(ctx: PostCtx) -> bool:
    """Whether the local classifier and opt-in voice check are enabled."""
    if not local_feature_ready(FEATURE, ctx.settings):
        return False
    return normalize_config(await get_workflow_config(WORKFLOW_ID))["voice_consistency"]


async def _voice_rewrite(ctx: PostCtx, text: str, phrases: list[str], reference: str = "") -> str:
    """Restate *text* on a self-contained voice-rewrite lane."""
    instruction = _INSTRUCTION.format(voice="\n".join(f"- {p}" for p in phrases))
    if reference:
        instruction += _REFERENCE.format(reference=reference)
    instruction += _PASSAGE.format(draft=text)
    reasoning = pass_reasoning(ctx.settings, "editor", await conversation_macros(ctx.conversation_id, ctx.settings))
    args: dict = {}
    async for event in forced_tool_call(
        client=ctx.agent_client or ctx.client,
        prefix=[{"role": "system", "content": _SYSTEM}],
        tail_messages=[{"role": "user", "content": instruction}],
        tool_name=VOICE_REWRITE_TOOL_NAME,
        settings=ctx.settings,
        model_name=ctx.agent_model_name or None,
        # None makes forced_tool_call send only the forced tool.
        enabled_tools=None,
        kv_tracker=ctx.kv_tracker,
        cache_shape="format_consistency:voice_rewrite",
        reasoning_on=reasoning.on,
        reasoning_prefill=reasoning.prefill,
    ):
        if event.get("type") == "result" and isinstance(event.get("args"), dict):
            args = event["args"]
    rewritten = args.get("rewritten_text")
    return rewritten if isinstance(rewritten, str) else ""


async def _hold_voice(ctx: PostCtx, text: str, window: list[Mapping[str, Any]], styles: list[AxisStyle]) -> str:
    """Return *text* in the window's voice, or unchanged when it is ambiguous.

    *styles* are the window rows' markup readings, in window order.
    """
    window_labels: list[VoiceLabels] = []
    for msg, style in zip(window, styles, strict=True):
        labels = await labels_for(msg, style)
        if labels is None:
            return text
        window_labels.append(labels)
    baseline = target(window_labels)
    if baseline == UNKNOWN_LABELS:
        return text
    reference = next(
        (msg.get("content", "") for msg, labels in zip(window, window_labels, strict=True) if labels == baseline), ""
    )
    style = await markup_axes(text, ctx.settings)
    source = await read(text, style)
    if source is None:
        return text
    user_name = (await conversation_macros(ctx.conversation_id, ctx.settings)).user
    source = excuse_absent_user(source, baseline, narration_only(text, style.dialogue), user_name)
    phrases = drift(source, baseline)
    if not phrases:
        return text
    logger.info("format-consistency: voice drift %s -> %s; requesting a rewrite in %s", source, baseline, ", ".join(phrases))
    rewritten = await _voice_rewrite(ctx, text, phrases, reference)
    if not rewritten:
        logger.info("format-consistency: the voice rewrite returned no %s call; keeping the draft", VOICE_REWRITE_TOOL_NAME)
        return text
    healed = unwrap(text, rewritten)
    if healed != rewritten:
        logger.info("format-consistency: unwrapped a %s(...) call echoed into the rewrite", VOICE_REWRITE_TOOL_NAME)
        rewritten = healed
    reason = rejection(text, rewritten)
    if reason:
        logger.info("format-consistency: discarding the voice rewrite (%s)", reason)
        return text
    return rewritten


async def post_pipeline(ctx: PostCtx) -> AsyncIterator[PostEvent]:
    """Normalize the finished draft's markup and, optionally, its narrative voice."""
    window = _baseline_window(ctx.history)
    baseline_msgs = [msg.get("content", "") for msg in window]
    # One markup reading per window row serves both halves: the voted markup target
    # here, and each row's narration extraction in the voice check.
    styles = [await markup_axes(content, ctx.settings) for content in baseline_msgs]
    convention = vote_axes(styles)
    text = ctx.draft

    # Voice failures must not prevent the always-on markup normalization.
    voice_status = False
    try:
        if await _voice_enabled(ctx):
            voice_status = True
            yield {
                "event": "phase_status",
                "data": {"channel": f"workflow:{WORKFLOW_ID}", "label": "Matching voice and format…"},
            }
            text = await _hold_voice(ctx, text, window, styles)
    except Exception:
        logger.exception("format-consistency: voice check failed; normalizing markup only")
        text = ctx.draft

    # Run markup normalization last because the voice rewrite can reintroduce drift.
    draft = text
    source = await markup_axes(draft, ctx.settings)
    text, report = normalize_to_baseline(draft, baseline_msgs, enabled=True, target=convention, source=source)
    if report.changed:
        logger.info("format-consistency: normalized draft (%s)", report.transition())
    await capture.record(ctx, window=window, draft=draft, report=report, output=text)
    if text != ctx.draft:
        yield {"type": EV_DRAFT_REPLACED, "draft": text}
    if voice_status:
        yield {"event": "phase_status", "data": {"channel": f"workflow:{WORKFLOW_ID}", "state": "done"}}
