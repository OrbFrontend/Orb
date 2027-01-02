"""Dependency-free shared kernel."""

from __future__ import annotations

from .agentic import (
    AGENTIC_CHATS,
    AGENTIC_DEFAULTS,
    AGENTIC_FIELD_TYPE,
    AGENTIC_FINISHED,
    AGENTIC_TOOL_NAMES,
    AGENTIC_TOOLS,
    ANSWER_NOT_KEPT,
    DEFAULT_AGENTIC_INJECT,
    TOOL_LIMIT_RANGE,
    WAIT_SECONDS_RANGE,
    AgenticFragment,
    agentic_definition_errors,
    answer_mark,
    answer_text,
    definition_digest,
    fill_answers,
    is_agentic_row,
    is_granted,
    marked_answers,
    parse_agentic_fragment,
    text_hash,
    web_host,
)
from .card_scripts import CardScripts
from .decisions import (
    DECISION_COLUMNS,
    DECISION_FIELD_TYPE,
    DECISION_INJECTS,
    DECISION_RESOLUTIONS_BY_TYPE,
    DECISION_TYPES,
    DEFAULT_DECISION_INJECT,
    DEFAULT_STATE_TEMPLATE,
    MAX_CHOICE_OPTIONS,
    MAX_SCORE_LEVELS,
    MIN_SCORE_LEVELS,
    OUTCOME_COLUMNS,
    OUTCOME_KEYS,
    DecisionDefinition,
    decision_definition_errors,
    is_decision_row,
    outcome_keys_of,
    outcome_text,
    parse_decision_definition,
    with_outcome_text,
)
from .domain_types import CastMember, GroupContextMode, TurnCast
from .fragment_stages import (
    CONDITION_FIELD_TYPES,
    EDITOR_FIELD_TYPES,
    FRAGMENT_STAGES,
    REPLY_EDIT_FIELD_TYPES,
    STRICT_MAX_RETRIES,
    FragmentStage,
    fragment_stage,
    is_director_fragment,
)
from .fragment_state import (
    DEFAULT_STATE_INJECT,
    DEFAULT_STATE_MAX_ENTRIES,
    DEFAULT_STATE_MODE,
    DEFAULT_STATE_UPDATE,
    RESERVED_FRAGMENT_IDS,
    STATE_COLUMNS,
    STATE_FIELD_TYPE,
    STATE_INJECTS,
    STATE_MAX_ENTRIES_CEILING,
    STATE_MODES,
    STATE_UPDATES,
    StateEntry,
    StateFragment,
    StateOp,
    StateRejection,
    StateView,
    carry_events,
    fold_events,
    legacy_state_settings,
    plan_state_ops,
    state_fragment_of,
    state_fragments_of,
    upgrade_legacy_fragment,
    value_text,
)
from .llm_types import AssistantToolMessage, ChatMessage, ContentPart, WireMessage
from .locks import (
    maintenance_lock,
    wal_anchor_lock,
    workflow_character_state_lock,
    workflow_config_lock,
    workflow_state_lock,
    world_apply_lock,
)
from .macros import (
    Macros,
    card_description,
    card_personality,
    fill_original,
    has_inline_macros,
    outside_literals,
    resolve_inline,
    resolve_stored_random,
)
from .reasoning import CALL_BREAK, ReasoningChannel, joined_delta, mark_call_start, reasoning_delta_event
from .text_segmentation import ends_with_sentence_terminator, find_quote_spans, remove_quoted_spans, split_sentences
from .utils import (
    agent_lane_cut_off,
    agent_lane_max_tokens,
    agent_lane_params,
    build_multimodal_content,
    estimate_tokens,
    extract_hyperparams,
    scrub_log,
)
