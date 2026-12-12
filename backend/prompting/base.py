"""Shared construction of model-facing message prefixes."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ..core import CardScripts, ChatMessage, ContentPart, Macros, TurnCast
from ..core.llm_types import PrefixBoundary
from ..core.prompt_layout import LayoutBlock, cast_template, default_layout
from .group_context import render_cast_section
from .layout import PrefixInputs, SectionInputs, join_history, render_prefix


def format_message_with_attachments(
    message: Mapping[str, Any], macros: Macros | None, scripts: CardScripts | None = None
) -> ChatMessage:
    """Convert a message dict to chat format, embedding user attachments.

    Workflow attachment bytes never enter the prefix; annotations from root rows are appended as text.
    """
    role = message["role"]
    raw = message.get("content", "")
    text = macros.resolve_prompt(raw) if macros else raw

    if scripts:
        text = scripts.apply(text, "prompt", role, macros.resolve_prompt if macros else None)

    user_atts: list[dict] = list(message.get("user_attachments") or [])
    workflow_annotations: list[str] = []
    for attachment in message.get("workflow_attachments") or []:
        if attachment.get("parent_attachment_id") is not None:
            continue
        annotation = attachment.get("annotation")
        if isinstance(annotation, str) and annotation.strip():
            workflow_annotations.append(annotation)

    text_parts = [text] if text else []
    text_parts.extend(workflow_annotations)
    combined_text = "\n\n".join(text_parts)

    if not user_atts:
        return {"role": role, "content": combined_text}

    parts: list[ContentPart] = []
    if combined_text:
        parts.append({"type": "text", "text": combined_text})
    for attachment in user_atts:
        mime = attachment["mime_type"]
        b64 = attachment["data_b64"]
        parts.append({"type": "image_url", "image_url": {"url": f"data:{mime};base64,{b64}"}})
    return {"role": role, "content": parts}


def group_speaker_label(speaker_names: Mapping[str, str], speaker_member_id: object) -> str:
    """Return the label used for one group assistant history row."""
    if not speaker_member_id:
        return "Summary"
    return speaker_names.get(str(speaker_member_id), "Unknown speaker")


def render_history(
    messages: Sequence[Mapping[str, Any]],
    macros: Macros | None,
    *,
    cast: TurnCast | None = None,
    speaker_names: Mapping[str, str] | None = None,
    scripts: CardScripts | None = None,
    speaker_scripts: Mapping[str, CardScripts] | None = None,
) -> list[ChatMessage]:
    """Project stored history into the text and labels the model receives."""
    processed_messages = [
        format_message_with_attachments(
            message,
            macros,
            (speaker_scripts or {}).get(str(message.get("speaker_member_id"))) if cast and cast.grouped else scripts,
        )
        for message in messages
    ]
    if cast and cast.grouped:
        labelled: list[ChatMessage] = []
        names = dict(speaker_names or {})
        names.update({member.member_id: member.name for member in cast.members})
        for original, rendered in zip(messages, processed_messages, strict=True):
            if rendered["role"] != "assistant":
                labelled.append(rendered)
                continue
            label = group_speaker_label(names, original.get("speaker_member_id"))
            content = rendered["content"]
            if isinstance(content, str):
                text = f"{label}: {content}"
                if labelled and labelled[-1]["role"] == "assistant" and isinstance(labelled[-1]["content"], str):
                    labelled[-1] = {"role": "assistant", "content": str(labelled[-1]["content"]) + "\n\n" + text}
                else:
                    labelled.append({"role": "assistant", "content": text})
            else:
                content_parts: list[ContentPart] = list(content)
                if content_parts and content_parts[0]["type"] == "text":
                    first = content_parts[0]
                    content_parts = [{"type": "text", "text": f"{label}: {first['text']}"}, *content_parts[1:]]
                else:
                    content_parts.insert(0, {"type": "text", "text": f"{label}:"})
                labelled.append({"role": "assistant", "content": content_parts})
        processed_messages = labelled
    return processed_messages


def text_chars(messages: Sequence[ChatMessage]) -> int:
    """Text only, excluding image bytes."""
    total = 0
    for message in messages:
        content = message["content"]
        total += len(content) if isinstance(content, str) else sum(len(p["text"]) for p in content if p["type"] == "text")
    return total


def recap_text(summary: str) -> str:
    return f"Story so far (earlier events)\n{summary}" if summary else ""


def build_prefix(
    system_prompt: str,
    sections: SectionInputs,
    messages: Sequence[Mapping[str, Any]] | None = None,
    macros: Macros | None = None,
    *,
    summary: str = "",
    constant_lorebook_block: str = "",
    cast: TurnCast | None = None,
    speaker_names: Mapping[str, str] | None = None,
    scripts: CardScripts | None = None,
    speaker_scripts: Mapping[str, CardScripts] | None = None,
    layout: Sequence[LayoutBlock] | None = None,
) -> list[ChatMessage]:
    """Build the system message, the layout's pre-history messages, and the rendered history.

    *system_prompt* is the raw Main prompt text; the layout resolves its macros and fills the sections it names. *sections*
    arrive resolved (``prompting.conversation_sections``). *layout* defaults to :func:`default_layout`, the built-in order.
    """
    blocks = layout if layout is not None else default_layout()
    inputs = PrefixInputs(
        main_prompt=system_prompt,
        cast=render_cast_section(cast, macros, cast_template(blocks), sections).lstrip("\n") if cast and cast.grouped else "",
        constant_lore=constant_lorebook_block,
        sections=sections,
    )
    head = render_prefix(blocks, inputs, macros)
    history = render_history(
        messages or [], macros, cast=cast, speaker_names=speaker_names, scripts=scripts, speaker_scripts=speaker_scripts
    )
    if summary:
        # Keep recap prose literal. It has no speaker, scripts or second macro pass.
        # Each paragraph gets a stable block boundary. Appending one never changes the last byte of an older
        # paragraph. Keep the live exchange separate even when it too opens with a user message.
        paragraphs = [p.strip() for p in recap_text(summary).split("\n\n") if p.strip()]
        for index, paragraph in enumerate(paragraphs):
            text = paragraph + "\n\n"
            head.append({"role": "user", "content": PrefixBoundary(text) if index == len(paragraphs) - 1 else text})
        return join_history([*head, {"role": "user", "content": "Recent conversation"}], history)
    return join_history(head, history)
