"""Stable imports for workflow authors."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any

from ..analysis import (
    AxisStyle,
    Dialogue,
    Narration,
    build_targets,
    classify_axes,
    format_numbered_report,
    format_report,
    held_quote_narration,
    narration_only,
    protected_runs,
    run_audit,
    speech_input,
    speech_segments,
    spoken_lines,
)
from ..analysis.text.lexical import count_words

# Shared span primitives used by markup repair, voice shaping, and classification.
from ..analysis.text.roleplay import emphasis_inner, span_role, split_ws, strip_quotes
from ..analysis.text.roleplay_segmentation import extract_block_spans, find_emphasis_spans
from ..core import (
    CardScripts,
    Macros,
    workflow_character_state_lock,
    workflow_config_lock,
    workflow_state_lock,
)
from ..core.domain_types import CastMember, TurnCast
from ..core.settings import Settings
from ..core.text_segmentation import (
    CLOSE_QUOTES,
    OPEN_QUOTES,
    TOGGLE_QUOTES,
    find_quote_spans,
    map_prose,
    split_sentence_units,
    strip_protected_markup,
)
from ..database import (
    get_active_layout_blocks,
    get_active_lorebook_entries,
    get_character_avatar,
    get_character_card,
    get_conversation,
    get_director_state,
    get_effective_world_ids,
    get_group_member_scripts,
    get_interactive_fragments,
    get_message_by_id,
    get_messages,
    get_mood_fragments,
    get_phrase_bank,
    get_settings,
    get_speaker_names,
    get_user_attachments_for_message,
    get_user_persona,
    get_user_personas,
    get_workflow_attachment_by_id,
    message_workflow_attachment_ids,
    resolve_cast,
)
from ..database import (
    get_rolling_compression as _get_rolling_compression,
)
from ..inference import local_ml as _local_ml
from ..prompting import build_prefix as _build_prefix
from ..prompting import char_context as _char_context
from ..prompting import conversation_macro_seed as _conversation_macro_seed
from ..prompting import conversation_sections as _conversation_sections
from ..prompting import macro_identity as _macro_identity
from ..prompting import pass_reasoning
from ..prompting import persona_macros as _persona_macros
from ..prompting import resolve_persona_id as _resolve_persona_id
from ..prompting.lorebook import compute_constant_lorebook_block as _compute_constant_lorebook_block
from . import gpu_swap_host as _gpu_swap_host
from . import spark_tts_host as _spark_tts_host
from . import speech_to_text_host as _speech_to_text_host
from . import voice_clip_host as _voice_clip_host
from . import zonos_tts_host as _zonos_tts_host
from ._forced_call import forced_tool_call
from .attachment_cache import (
    EVICTED_MARKER,
    insert_workflow_attachment,
    insert_workflow_variant,
    set_workflow_consumption_metadata,
)
from .contracts import (
    EV_ATTACH_ARTIFACT,
    EV_DRAFT_REPLACED,
    EV_ENABLE_TOOLS,
    EV_SET_MESSAGE_STATE,
    AttachArtifactEvent,
    DraftReplacedEvent,
    EnableToolsEvent,
    ExportCtx,
    ExportedFile,
    HookType,
    OnDemandCtx,
    PostCtx,
    PostEvent,
    PreCtx,
    PreEvent,
    PublicEvent,
    QueryCtx,
    RegenCtx,
    RerollGenCtx,
    SetMessageStateEvent,
    StandaloneCtx,
    StandaloneReference,
    StandaloneResult,
    ToolSpec,
    UploadCtx,
    WorkflowEventStream,
)
from .errors import WorkflowInputError, WorkflowUnavailableError, WorkflowUserFacingError
from .registry import (
    Subscription,
    Workflow,
    get_workflow_character_state,
    get_workflow_config,
    get_workflow_message_state,
    get_workflow_state,
    overlay_enable_tools,
    set_workflow_character_state,
    set_workflow_config,
    set_workflow_message_state,
    set_workflow_state,
    subscription,
)

logger = logging.getLogger(__name__)

__all__ = [
    "AxisStyle",
    "CLOSE_QUOTES",
    "CastMember",
    "Dialogue",
    "EVICTED_MARKER",
    "EV_ATTACH_ARTIFACT",
    "EV_DRAFT_REPLACED",
    "EV_ENABLE_TOOLS",
    "EV_SET_MESSAGE_STATE",
    "AttachArtifactEvent",
    "DraftReplacedEvent",
    "EnableToolsEvent",
    "PostEvent",
    "PreEvent",
    "PublicEvent",
    "Settings",
    "SetMessageStateEvent",
    "ExportCtx",
    "ExportedFile",
    "HookType",
    "Macros",
    "Narration",
    "OPEN_QUOTES",
    "OnDemandCtx",
    "PostCtx",
    "PreCtx",
    "QueryCtx",
    "RegenCtx",
    "RerollGenCtx",
    "StandaloneCtx",
    "StandaloneReference",
    "StandaloneResult",
    "Subscription",
    "TOGGLE_QUOTES",
    "ToolSpec",
    "TurnCast",
    "UploadCtx",
    "Workflow",
    "WorkflowEventStream",
    "WorkflowInputError",
    "WorkflowUnavailableError",
    "WorkflowUserFacingError",
    "classify_emotions",
    "classify_pov",
    "classify_pov_tense_chunks",
    "classify_axes",
    "comfy_gpu_lease",
    "count_words",
    "markup_axes",
    "emphasis_inner",
    "extract_block_spans",
    "find_emphasis_spans",
    "find_quote_spans",
    "map_prose",
    "span_role",
    "split_sentence_units",
    "split_ws",
    "strip_protected_markup",
    "strip_quotes",
    "forced_tool_call",
    "pass_reasoning",
    "build_targets",
    "format_numbered_report",
    "format_report",
    "get_character_avatar",
    "get_character_card",
    "get_conversation",
    "get_interactive_fragments",
    "get_director_state",
    "get_message_by_id",
    "get_messages",
    "get_mood_fragments",
    "get_phrase_bank",
    "get_scene_cast",
    "get_settings",
    "get_user_attachments_for_message",
    "get_user_personas",
    "get_user_persona",
    "get_workflow_attachment_by_id",
    "get_workflow_character_state",
    "get_workflow_config",
    "get_workflow_message_state",
    "get_workflow_state",
    "gpu_swap_support",
    "insert_workflow_attachment",
    "insert_workflow_variant",
    "message_workflow_attachment_ids",
    "local_feature_available",
    "local_feature_ready",
    "local_model_identity",
    "narration_only",
    "overlay_enable_tools",
    "prepare_voice_clip",
    "spark_voice_clean_reference_text",
    "spark_voice_clean_reference_tokens",
    "spark_voice_clean_tokens",
    "spark_voice_enroll",
    "spark_voice_reference_audio",
    "spark_voice_speak",
    "speech_languages",
    "transcribe_speech",
    "zonos_voice_server",
    "protected_runs",
    "run_audit",
    "spoken_lines",
    "speech_segments",
    "speech_input",
    "build_offturn_prefix",
    "conversation_macros",
    "set_workflow_consumption_metadata",
    "set_workflow_character_state",
    "set_workflow_config",
    "set_workflow_message_state",
    "set_workflow_state",
    "subscription",
    "workflow_character_state_lock",
    "workflow_config_lock",
    "workflow_state_lock",
]


def local_feature_available(feature: str) -> tuple[bool, str]:
    """Return whether a host-provided local classifier is ready."""
    return _local_ml.available(feature)


def local_feature_ready(feature: str, settings: Settings) -> bool:
    """Return whether a local-ML feature is available and enabled."""
    available, _reason = local_feature_available(feature)
    enabled = settings.get("local_ml_enabled")
    return available and (not isinstance(enabled, Mapping) or enabled.get(feature, True) is not False)


def local_model_identity(feature: str) -> str:
    """Return the pinned model identity for caches of classifier results."""
    spec = _local_ml.MODELS[feature]
    return f"{spec.repo_id}@{spec.revision}"


async def classify_emotions(texts: Sequence[str]) -> list[dict[str, float]]:
    """Score each text against every go-emotions label (independent sigmoids), in input order, in one request."""
    return await _local_ml.aemotion_scores(texts)


async def classify_pov(text: str) -> str:
    """Classify narrative point of view through the host inference service."""
    return await _local_ml.aclassify_pov(text)


async def classify_pov_tense_chunks(text: str) -> list[tuple[str, str, str]]:
    """Classify each few-sentence narration window of *text* as (POV, tense, addressee), newest first."""
    return await _local_ml.aclassify_pov_tense_chunks(text)


_MARKUP_FEATURE = "markup_classifier"


async def markup_axes(text: str, settings: Settings) -> AxisStyle:
    """*text*'s markup convention: the local markup classifier's reading, or
    ``classify_axes`` when that model is off, missing, or failing.

    Every consumer reads convention through this one door, so markup repair, voice
    shaping, and the image camera never disagree about a message.
    """
    if not local_feature_ready(_MARKUP_FEATURE, settings):
        return classify_axes(text)
    style = await _classify_markup(text)
    return classify_axes(text) if style is None else held_quote_narration(text, style)


async def _classify_markup(text: str) -> AxisStyle | None:
    try:
        narration, dialogue = await _local_ml.aclassify_markup(text)
    except Exception as e:  # a bad wheel or a wrong head: the heuristic still answers
        logger.warning("markup classifier failed (%r); reading markup heuristically", e)
        return None
    return AxisStyle(dialogue=Dialogue(dialogue), narration=Narration(narration))


def spark_voice_clean_tokens(raw: object) -> list[int]:
    """A stored voice as 32 validated speaker tokens, or ``[]``.

    The shape rule (exactly 32 ints in ``[0, 4096)``) is a property of BiCodec's FSQ quantizer, so it is answered by the model
    slice rather than restated in the workflow -- a hand-rolled copy that drifts is a malformed voice reaching the codec, which
    fails inside an einsum rather than at the boundary.
    """
    return _spark_tts_host.clean_tokens(raw)


def spark_voice_clean_reference_tokens(raw: object) -> list[int]:
    """A stored advanced reference's semantic tokens, validated, or ``[]``."""
    return _spark_tts_host.clean_reference_tokens(raw)


def spark_voice_clean_reference_text(raw: object) -> str:
    """A stored advanced reference's transcript on one line, within the model's limit."""
    return _spark_tts_host.clean_reference_text(raw)


async def spark_voice_enroll(data: bytes, settings: Settings, *, filename: str = "") -> dict[str, Any]:
    """Enroll an uploaded clip as a voice, with the advanced reference when it can be prepared.

    Returns ``speaker_tokens``, ``reference_tokens``, ``reference_text``, and ``reference_note`` (why the reference is missing
    or needs editing). Raises ``WorkflowInputError`` for an unreadable file and ``WorkflowUnavailableError`` when the voice
    models are not set up.
    """
    enrollment = await _spark_tts_host.enroll_voice(data, settings, filename=filename)
    return {
        "speaker_tokens": enrollment.speaker_tokens,
        "reference_tokens": enrollment.reference_tokens,
        "reference_text": enrollment.reference_text,
        "reference_note": enrollment.reference_note,
    }


async def spark_voice_speak(
    text: str,
    speaker_tokens: Sequence[int],
    settings: Settings,
    *,
    reference_tokens: Sequence[int] = (),
    reference_text: str = "",
) -> tuple[bytes, int]:
    """Speak *text* in an enrolled voice."""
    return await _spark_tts_host.synthesize(
        text, speaker_tokens, settings, reference_tokens=reference_tokens, reference_text=reference_text
    )


async def spark_voice_reference_audio(reference_tokens: Sequence[int], speaker_tokens: Sequence[int]) -> tuple[bytes, int]:
    """An advanced voice's reference excerpt as ``(pcm16, sample_rate)``, rebuilt from its tokens."""
    return await _spark_tts_host.reference_audio(reference_tokens, speaker_tokens)


async def prepare_voice_clip(data: bytes, settings: Settings, *, filename: str = "") -> tuple[bytes, str]:
    """An uploaded clip as the reference a cloning server should read: its first minute as a 44.1 kHz mono WAV at -20 LUFS,
    with its vocals separated when something plays under the voice and the vocal separator is ready.

    Returns the WAV and a note for the user about sound under the voice, ``""`` when there is none. Raises
    ``WorkflowInputError`` for an unreadable or silent file.
    """
    return await _voice_clip_host.prepare_clip(data, settings, filename=filename)


def speech_languages() -> list[str]:
    """The language codes the built-in speech recognizer knows, ``[]`` before it is downloaded."""
    return _speech_to_text_host.languages()


async def transcribe_speech(pcm16: bytes, settings: Settings, *, language: str = "") -> str:
    """Transcribe 16 kHz mono 16-bit little-endian PCM, at most 30 s, in *language* or the one heard; ``""`` for silence.

    Raises ``WorkflowUnavailableError`` when the recognizer is not set up, ``WorkflowInputError`` for audio it cannot take, and
    ``WorkflowUserFacingError`` when decoding loops instead of ending.
    """
    return await _speech_to_text_host.transcribe(pcm16, settings, language=language)


def zonos_voice_server(settings: Settings, *, enroll: bool = False) -> AbstractAsyncContextManager[str]:
    """The built-in ZONOS3 server's base URL, with the server kept running for the ``async with`` block.

    With *enroll* the server must also be able to read a clip into reference codes. Entering raises
    ``WorkflowUnavailableError`` when the model is not set up or the server will not start.
    """
    return _zonos_tts_host.server(settings, enroll=enroll)


@asynccontextmanager
async def comfy_gpu_lease(notify: Callable[[str], Awaitable[None] | None] | None = None) -> AsyncIterator[None]:
    """Hold the GPU for one ComfyUI render when the GPU swap option is on; a no-op otherwise.

    Waits for live turns and LLM calls, then unloads the local LLM. *notify* hears ``waiting``, ``saving`` and ``unloading``. A
    swap that cannot finish raises ``WorkflowUnavailableError`` and the render does not start.
    """
    async with _gpu_swap_host.comfy_lease(notify):
        yield


async def gpu_swap_support(settings: Settings) -> dict[str, Any]:
    """Whether a Writer or Agent endpoint can be unloaded: ``{"available", "lanes", "reason"}``; never loads a model."""
    return await _gpu_swap_host.support(settings)


async def get_scene_cast(conversation_id: str) -> TurnCast:
    """Return the conversation's resolved cast."""
    conv = await get_conversation(conversation_id)
    return await resolve_cast(conv) if conv is not None else TurnCast(False, ())


async def _turn_macros(
    conv: Mapping[str, Any],
    settings: Settings,
    card: Mapping[str, Any] | None,
    cast: TurnCast,
    *,
    seed: str | None = None,
) -> tuple[Macros, str]:
    """Build the turn's identity macros and the user description it renders."""
    persona_id = _resolve_persona_id(conv, card, settings)
    persona = await get_user_persona(persona_id) if persona_id else None
    macro_char, cast_names = _macro_identity(conv, cast)
    return _persona_macros(
        settings, macro_char, persona, seed=_conversation_macro_seed(conv) if seed is None else seed, card=card, cast=cast_names
    )


async def conversation_macros(
    conversation_id: str, settings: Settings, *, seed: str | None = None, fresh: bool = False
) -> Macros:
    """Build the macros for workflow-owned text in a conversation.

    *fresh* rolls random and roll anew on every resolve while a pick stays fixed for the conversation and its place
    (``Macros.at``); *seed* ``""`` rolls everything fresh.
    """
    conv = await get_conversation(conversation_id)
    if conv is None:
        return Macros(user=str(settings.get("user_name") or "User"), char="", seed=seed or "", fresh=fresh)
    card_id = conv.get("character_card_id")
    card = await get_character_card(card_id) if card_id else None
    macros, _ = await _turn_macros(conv, settings, card, await resolve_cast(conv), seed=seed)
    return macros._replace(fresh=fresh)


async def build_offturn_prefix(conversation_id: str, history: Sequence[Mapping[str, Any]], settings: Settings) -> list[Any]:
    """Build the character and persona prefix for an off-turn call; every model lane shares it."""
    conv = await get_conversation(conversation_id)
    if conv is None:
        return []
    card_id = conv.get("character_card_id")
    card = await get_character_card(card_id) if card_id else None
    # A group names no single character: the scene's title is {{char}}, the cast section stands in for the card, and each
    # replayed reply is attributed to the member who wrote it. Resolved through the same reader the turn uses, against the
    # *neutral* base (no speaker) -- which is the base the Director runs on in every mode, Classic card swap included.
    turn_cast = await resolve_cast(conv)
    layout = await get_active_layout_blocks()
    card_text = _char_context(settings, card, layout)
    macros, user_description = await _turn_macros(conv, settings, card, turn_cast)
    speaker_names = await get_speaker_names(conversation_id) if turn_cast.grouped else {}
    speaker_scripts = await get_group_member_scripts(conversation_id) if turn_cast.grouped else {}
    recap = await _get_rolling_compression(conversation_id, history) if conv.get("compression_threshold") else None
    return _build_prefix(
        card_text.system_prompt,
        _conversation_sections(settings, conv, card_text, macros, user_description, turn_cast),
        history[recap["covered"] :] if recap else history,
        macros,
        summary=recap["summary"] if recap else "",
        constant_lorebook_block=_compute_constant_lorebook_block(
            await get_active_lorebook_entries(await get_effective_world_ids(conversation_id)), macros
        ),
        cast=turn_cast,
        speaker_names=speaker_names,
        scripts=CardScripts.from_extensions(card.get("extensions") if card else None),
        speaker_scripts=speaker_scripts,
        layout=layout,
    )
