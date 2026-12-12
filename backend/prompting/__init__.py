"""Deterministic, provider-independent model-facing construction."""

from .base import build_prefix, format_message_with_attachments, group_speaker_label, recap_text, render_history, text_chars
from .conversation import (
    CharContext,
    PassReasoning,
    char_context,
    chat_instructions,
    conversation_macro_seed,
    conversation_sections,
    pass_reasoning,
    persona_macros,
    resolve_persona_id,
)
from .fragment_state import render_state_body
from .group_context import (
    continue_context_mode,
    largest_cast_section,
    macro_identity,
    member_macros,
    member_place,
    prefix_cache_shape,
    prefix_is_speaker_scoped,
    render_cast_section,
    render_member_card,
    speaker_instructions,
    tail_carries_identity,
)
from .scene_direction import (
    build_style_injection,
    compute_style_injection_block,
    headed_scene_guidance,
    resolve_mood_fragment_randoms,
    scene_field_text,
)
