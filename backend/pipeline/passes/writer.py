"""Stream the main Writer response."""

from __future__ import annotations

import json
import logging
import re
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import TYPE_CHECKING, Any

from ...core import (
    CastMember,
    ChatMessage,
    GroupContextMode,
    Macros,
    build_multimodal_content,
    extract_hyperparams,
    resolve_inline,
)
from ...core.llm_types import ContentDelta, ReasoningDelta
from ...core.prompt_layout import LayoutBlock, cast_template, default_layout
from ...core.settings import Settings
from ...inference import CachedBase, KVCacheTracker, LLMClient, TextCallRecord, reasoning_cfg
from ...prompting import member_macros, member_place, render_member_card, speaker_instructions, tail_carries_identity
from ...prompting.layout import (
    TOOL_NOTICE,
    SectionInputs,
    WriterInputs,
    WriterRequest,
    prefill_start,
    render_writer_request,
)
from ..events import CoreTurnEvent
from ..timing import latency_event, timed_events

if TYPE_CHECKING:
    from ..state import PipelineConfig, TurnState

logger = logging.getLogger(__name__)


def strip_speaker_label(text: str, speaker_name: str) -> str:
    """Remove a leading plain/Markdown label for the complete speaker name.

    A **colon** is what makes a label a label -- ``Alice smiled.`` is prose and always was, and ``**Alice** walked to the
    door.`` is the same sentence in bold. The one colon-free form accepted is a name that owns its whole line (a heading, or
    bold with nothing after it), which prose never is.
    """
    if not text or not speaker_name.strip():
        return text
    name = re.escape(speaker_name.strip())
    emph = r"(?:\*\*|__)"
    label = re.compile(
        rf"\A[ \t]*(?:"
        # **Alice:** / **Alice**: / __Alice__:
        rf"{emph}\s*{name}\s*:\s*{emph}[ \t]*:?[ \t]*"
        rf"|{emph}\s*{name}\s*{emph}[ \t]*:[ \t]*"
        # **Alice** alone on its line -- no colon, but nothing follows it either.
        rf"|{emph}\s*{name}\s*{emph}[ \t]*(?=\r?\n)"
        rf"|\[\s*{name}\s*\]\s*:[ \t]*"
        rf"|\#{{1,6}}[ \t]+{name}\s*:?[ \t]*(?:\r?\n)?"
        rf"|{name}\s*:[ \t]*"
        rf")[ \t]*(?:\r?\n)?",
        re.IGNORECASE,
    )
    return label.sub("", text, count=1)


def speaker_closing(speaker: CastMember | None) -> str:
    """The line that ends a group speaker's Writer request; nothing on a solo turn."""
    if speaker is None:
        return ""
    return f"Write the next reply as {speaker.name} only. Do not write dialogue or actions for another cast member."


def speaker_parts(
    speaker: CastMember | None,
    macros: Macros | None,
    context_mode: GroupContextMode,
    template: str,
    sections: SectionInputs,
    *,
    prevent_prompt_overrides: bool,
) -> tuple[str, str, Macros | None]:
    """The group speaker's card where the Writer request carries it (Private), rendered from the Group cast *template*; their
    card's post-history instructions; and the macros scoped to the speaker. Empty parts and *macros* on a solo turn."""
    if speaker is None:
        return "", "", macros
    speaker_macros = member_macros(macros, speaker, macros.cast if macros else "")
    card = ""
    if tail_carries_identity(context_mode):
        card = render_member_card(speaker, macros, macros.cast if macros else "", template, sections)
    instructions = speaker_instructions(speaker, prevent_prompt_overrides=prevent_prompt_overrides)
    if instructions and speaker_macros:
        # The place the cast section rolls the same text at.
        instructions = speaker_macros.at(member_place(speaker, "instructions")).resolve_message(instructions)
    return card, instructions, speaker_macros


def _with_attachments(request: WriterRequest, attachments: Sequence[Mapping[str, Any]]) -> list[ChatMessage]:
    """*request*'s messages, the turn's attachments on its anchor message, or on a user message of their own when no user
    message can carry them, ahead of any trailing assistant text the reply continues."""
    messages = list(request.messages)
    if not attachments:
        return messages
    if request.attach_to is None:
        cut = prefill_start([message["role"] for message in messages])
        return [*messages[:cut], {"role": "user", "content": build_multimodal_content("", attachments)}, *messages[cut:]]
    anchor = messages[request.attach_to]
    messages[request.attach_to] = {"role": "user", "content": build_multimodal_content(str(anchor["content"]), attachments)}
    return messages


async def writer_pass(
    client: LLMClient,
    base: CachedBase,
    settings: Settings,
    request: Sequence[ChatMessage],
    *,
    kv_tracker: KVCacheTracker | None = None,
    reasoning_on: bool,
    reasoning_prefill: str = "",
    text_record: TextCallRecord | None = None,
) -> AsyncIterator[ContentDelta | ReasoningDelta]:
    """Yield ``{"type": "content"|"reasoning", "delta": str}`` dicts.

    *request* is the Writer's messages after history, prebuilt by :func:`writer_stage` and replayed by the later passes. The
    tool blob comes from *base* so it stays byte-identical with the director and editor passes.
    """
    trailing = list(request)

    hyperparams = extract_hyperparams(settings)
    logger.info(
        "Writer pass: tools included=%s", json.dumps([t["function"]["name"] for t in base.tools]) if base.tools else "[]"
    )

    async for item in base.complete(
        client,
        label="writer",
        metrics_role="writer",
        trailing=trailing,
        # base.tools is empty in dual-model (Invariant 5) -> no tools, no tool_choice; otherwise the writer ships the shared blob
        # but is barred from calling anything.
        tool_choice="none" if base.tools else None,
        kv_tracker=kv_tracker,
        text_record=text_record,
        **reasoning_cfg(reasoning_on, reasoning_prefill),
        **hyperparams,
    ):
        if item["type"] == "done":
            return
        if item["type"] == "content" or item["type"] == "reasoning":
            yield item


async def writer_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    attachments: Sequence[Mapping[str, Any]],
    kv_tracker: KVCacheTracker,
    depth_block: str = "",
    speaker: CastMember | None = None,
    speaker_cue: str = "",
    macros: Macros | None = None,
    context_mode: GroupContextMode = "private",
    layout: Sequence[LayoutBlock] | None = None,
    sections: SectionInputs | None = None,
) -> AsyncIterator[CoreTurnEvent]:
    """Input-prep + writer pass + event translation.

    Builds ``state.writer_request`` once (replayed verbatim by the editor to extend the writer's KV-cached prefix), runs
    :func:`writer_pass` translating ``content``->``token`` and ``reasoning``->``reasoning`` events, and accumulates the writer's
    wall time into the Inspector breakdown.
    """
    yield {"event": "step_start", "data": {"step": "writer"}}
    # Probe only the message shape that chooses the transport. The final text cannot affect that choice; images in the frozen
    # history or current attachments can. ModelLane then combines it with the actual frozen tools tuple, so an all-false
    # enablement map cannot masquerade as schemas.
    transport_probe: ChatMessage = {"role": "user", "content": build_multimodal_content("", attachments)}
    tools_sent = cfg.writer_lane.sends_tool_schemas([transport_probe])

    blocks = layout if layout is not None else default_layout()
    sections = sections or SectionInputs()
    card, instructions, block_macros = speaker_parts(
        speaker,
        macros,
        context_mode,
        cast_template(blocks),
        sections,
        prevent_prompt_overrides=bool(settings.get("prevent_prompt_overrides")),
    )
    inputs = WriterInputs(
        selected_lore=state.writer_lorebook_block,
        scene_guidance=state.scene_guidance,
        current_state=state.writer_state_block,
        tool_notice=TOOL_NOTICE if tools_sent else "",
        cue=speaker_cue,
        user_message=state.user_message,
        depth_lore=depth_block,
        sections=sections,
        group_turn=speaker is not None,
        speaker_card=card,
        speaker_instructions=instructions,
        speaker_closing=speaker_closing(speaker),
    )
    request = render_writer_request(blocks, inputs, block_macros)
    state.writer_request = _with_attachments(request, attachments)
    state.writer_call = TextCallRecord()
    label_buffer = ""
    label_pending = speaker is not None
    # Long names are intentionally supported. Markdown wrappers, a heading,
    # punctuation and a newline fit inside this name-derived gate.
    label_buffer_bound = len(speaker.name) + 32 if speaker is not None else 0

    # Skippable only once a visible token has streamed: a Writer skipped before that would leave the turn nothing to save. A Skip
    # keeps the partial draft; the label flush and the macro freeze below still run, and the Editor works on it as usual.
    with cfg.writer_lane.client.abort_token.skippable("writer", armed=False) as scope:
        async for item in timed_events(
            writer_pass(
                cfg.writer_lane.client,
                cfg.writer_lane.base,
                settings,
                state.writer_request,
                kv_tracker=kv_tracker,
                reasoning_on=cfg.writer_reasoning_on,
                reasoning_prefill=cfg.writer_reasoning_prefill,
                text_record=state.writer_call,
            ),
            state.latency_breakdown,
            "writer",
            "Writer",
            interrupted=scope.interruption,
        ):
            if item["type"] == "reasoning":
                yield {"event": "reasoning", "data": {"pass": "writer", "delta": state.add_reasoning("writer", item)}}
            else:
                delta = item["delta"]
                if label_pending and speaker is not None:
                    label_buffer += delta
                    stripped = strip_speaker_label(label_buffer, speaker.name)
                    if stripped != label_buffer or "\n" in label_buffer or len(label_buffer) >= label_buffer_bound:
                        label_pending = False
                        label_buffer = ""
                        if stripped:
                            state.resp_text += stripped
                            if stripped.strip():
                                scope.arm()
                            yield {"event": "token", "data": stripped}
                    continue
                state.resp_text += delta
                if delta.strip():
                    scope.arm()
                yield {"event": "token", "data": delta}
        if label_pending and speaker is not None:
            stripped = strip_speaker_label(label_buffer, speaker.name)
            if stripped:
                state.resp_text += stripped
                yield {"event": "token", "data": stripped}
    # Freeze inline macros before any post-writer pass sees the prose. Resolving a raw {{random}} again later could silently
    # change the Editor's input or the pre-rewriter draft retained after editing.
    state.resp_text = resolve_inline(state.resp_text)
    yield latency_event(state)


async def continue_pass(
    client: LLMClient,
    base: CachedBase,
    settings: Settings,
    prefill: str,
    *,
    kv_tracker: KVCacheTracker,
    text_record: TextCallRecord,
) -> AsyncIterator[ContentDelta]:
    """Yield the Writer's continuation of *prefill*, the open final assistant turn after *base*.

    Reasoning stays off and the template renders with the lane's thinking flag, so the prompt keeps the lane's first bytes.
    """
    async for item in base.complete(
        client,
        label="writer",
        metrics_role="writer",
        trailing=[],
        tool_choice="none" if base.tools else None,
        kv_tracker=kv_tracker,
        prefill=prefill,
        prefill_thinking=base.template_thinking,
        text_record=text_record,
        **reasoning_cfg(False),
        **extract_hyperparams(settings),
    ):
        if item["type"] == "done":
            return
        if item["type"] == "content":
            yield item


async def raw_continue_pass(client: LLMClient, settings: Settings, prompt: str) -> AsyncIterator[ContentDelta]:
    """Yield the Writer's continuation of *prompt*, sent to ``/completion`` exactly as given."""
    async for item in client.complete_raw(prompt, settings["model_name"], **extract_hyperparams(settings)):
        if item["type"] == "content":
            yield item
