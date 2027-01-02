"""Define database-owned data contracts."""

from __future__ import annotations

from typing import Any, Literal, NotRequired, TypedDict

from ..core.domain_types import AgentLane, CompletionMode, EndpointKind, MessageRole
from ..core.prompt_layout import LayoutRegion, LayoutRole


# A phrase-bank group is one of three shapes. ``get_phrase_bank()`` emits the two ``{"kind": ...}`` dicts; the bare
# ``list[str]`` is a legacy literal group still accepted by the detector for backwards compatibility. The matching semantics
# that consume these shapes live in backend/analysis/detectors/slop_detector.py.
class LiteralPhraseGroup(TypedDict):
    """A set of equivalent literal variant phrases."""

    kind: Literal["literal"]
    variants: list[str]
    instruction: NotRequired[str]
    min_occurrences: NotRequired[int]


class RegexPhraseGroup(TypedDict):
    """A single regex, matched case-insensitively against each sentence."""

    kind: Literal["regex"]
    pattern: str
    instruction: NotRequired[str]
    # The group's matches in one text, all variants counted together, before they count as slop; 1 when unset.
    min_occurrences: NotRequired[int]


PhraseGroup = list[str] | LiteralPhraseGroup | RegexPhraseGroup


class PhraseBankRow(TypedDict):
    """A ``phrase_bank`` row as get_phrase_bank_rows() exposes it for UI management -- distinct from :data:`PhraseGroup` (the
    detector-facing shape). ``variants`` is the JSON-*decoded* list; ``kind`` is normalised to ``"literal"`` when the column
    is NULL, and ``pattern`` to ``""``. ``instruction`` is the group's own edit instruction, ``""`` for the default rule.
    ``min_occurrences`` is the match count in one reply from which the group is slop.
    """

    id: int
    kind: str
    variants: list[str]
    pattern: str
    instruction: str
    min_occurrences: int


class SlopSuggestionDraft(TypedDict):
    """A mined suggestion before it is stored. ``stats``, ``fillers`` and
    ``examples`` are free-form JSON the UI only displays."""

    key: str
    lane: Literal["new", "longstanding"]
    label: str
    pattern: str
    stats: dict
    fillers: list
    examples: list


class SlopSuggestionRow(SlopSuggestionDraft):
    """A ``slop_suggestions`` row with its JSON columns decoded."""

    id: int
    mined_at: str


class SlopMiningStateRow(TypedDict):
    """The miner's ``slop_mining_state`` row."""

    last_run_at: str | None
    last_status: str


class MessageSubjectsRow(TypedDict):
    """A ``message_subjects`` row with ``probs`` decoded: ``{category: [absent, action, description]}``."""

    message_id: int
    content_hash: str
    version: str
    probs: dict[str, list[float]]


class AgenticRunRow(TypedDict):
    """An ``agentic_runs`` row, its JSON decoded. ``answer`` is the text alone; ``sources`` says where it comes from."""

    id: str
    conversation_id: str
    fragment_key: str
    anchor_message_id: int
    input_digest: str
    # "found", "nothing", "limit", "late", "skipped", "stopped" or "failed".
    status: str
    answer: str | None
    sources: list[dict[str, Any]]
    # Each tool run, the calls, tokens and time, and why a run without an Answer ended. Blanked with old logs.
    trace: dict[str, Any]
    created_at: str
    finished_at: str | None


class AgenticProposalRow(TypedDict):
    """An ``agentic_proposals`` row, its JSON decoded: one change a run about the reply ``message_id`` proposed."""

    id: str
    conversation_id: str
    message_id: int
    run_id: str
    # The fragment's label when it ran.
    fragment_label: str
    # What changes, as the assistant's proposals name it: its kind and ids, "edit" or "delete", its name for the user, the field.
    kind: str
    action: str
    target: dict[str, Any]
    label: str
    field: str
    before: str | list[str]
    after: str | list[str]
    options: dict[str, Any]
    # "pending", "applied", "rejected" or "superseded".
    status: str
    created_at: str
    decided_at: str | None


class ReplyPromptRow(TypedDict):
    """A ``reply_prompts`` row: the raw prompt and generated head behind a chat's latest reply."""

    conversation_id: str
    message_id: int
    model: str
    prompt: str
    head: str


class SlopReplyRow(TypedDict):
    """A model reply as the suggestion miner reads it. ``character_key`` is the
    speaking group member's card or name, else the conversation's card, name, or
    id, each prefixed with its kind so the namespaces cannot collide."""

    character_key: str
    created_at: str
    content: str


class SlopCardRow(TypedDict):
    """The card fields the suggestion miner reads: authored roleplay prose for
    the baseline, and the profile prose that names come from. ``alternate_greetings``
    is JSON-decoded."""

    name: str
    description: str
    personality: str
    scenario: str
    first_mes: str
    alternate_greetings: list
    mes_example: str


# TypedDicts describe query-boundary dicts without changing their runtime shape.
# Mirror schema columns; type JSON as decoded only where the reader decodes it.


class CardSourceAuth(TypedDict):
    """One card source's saved login: one entry of the ``settings.card_source_auth`` JSON object, keyed by source name.

    Holds the site's session token, never the password; the site alone decides when it has expired. get_settings() leaves the
    column out, so the token never reaches the settings payload.
    """

    username: str
    token: str


class ConversationRow(TypedDict):
    """A row from the ``conversations`` table (schema.py).

    ``workflow_state`` is left as the raw JSON string; it is decoded per-slot by get_workflow_state(), not eagerly here.
    """

    id: str
    title: str
    character_card_id: str | None
    character_name: str
    character_scenario: str
    post_history_instructions: str
    created_at: str
    updated_at: str | None
    last_accessed_at: str | None
    active_leaf_id: int | None
    workflow_state: str | None
    persona_lock_id: int | None
    # {{random}} seed override; '' = use the conversation's own id. Set by
    # checkpoint/compress so seeded picks match the copied history.
    macro_seed: str
    kind: str
    group_turn_mode: str
    group_max_speakers: int
    # Which character information every group generation carries; see
    # ``core.domain_types.GroupContextMode``. Stored but ignored when solo.
    group_context_mode: str
    # Opt-in to the post-exchange sheet-update pass. Off by default: it is one billed call per member the exchange touched, and
    # staleness is a property of a *long* scene, which a new one is not.
    group_sheet_updates: int
    # The group family this conversation belongs to: the id of the conversation it descends from, or None when it *is* that
    # root. Read it through ``group_root_of()`` rather than directly -- None is a value, not a gap.
    group_root_id: str | None
    compression_threshold: NotRequired[int | None]


class RollingCompression(TypedDict):
    message_id: int
    covered: int
    source_hash: str
    summary: str


class GroupMemberRow(TypedDict):
    id: str
    conversation_id: str
    speaker_key: str
    character_card_id: str | None
    display_name: str
    public_profile_override: str | None
    # What the member reads about *itself* this scene, replacing the card's description/personality join. ``None`` falls back to
    # the card; ``""`` is a deliberate blanking. See ``queries.group_members.resolve_private_sheet``.
    card_sheet_override: str | None
    member_kind: str
    sort_order: int
    muted: int
    active: int
    workflow_state: str | None


class ConversationListRow(ConversationRow, total=False):
    """A ``ConversationRow`` plus the aggregate columns list_conversations() selects for the sidebar. ``total=False`` because
    they exist only on that query's rows, not on the base table. Solo rows leave out ``character_scenario`` and
    ``post_history_instructions``, which only a group's settings read from the list.
    """

    last_message_preview: str | None
    message_count: int
    group_card_ids: list[str]
    group_member_names: list[str]


class MessageRow(TypedDict):
    """Message row with decoded cooldowns and decision evaluations for path/list readers.

    get_message_by_id leaves those fields as raw JSON strings; use
    decision_evaluations_of when reading evaluations from a single row.
    """

    id: int
    conversation_id: str
    role: MessageRole
    content: str
    # Immutable post-Editor output before secondary workflows, with inline macros frozen. The
    # column keeps its legacy name for storage compatibility. NULL means the row predates this capture or did not come from the
    # turn pipeline (for example a greeting).
    writer_draft: str | None
    turn_index: int
    parent_id: int | None
    fragment_cooldowns: dict[str, int]
    created_at: str
    workflow_state: str | None
    speaker_member_id: str | None
    exchange_id: str | None
    persona_id: int | None
    persona_name: str | None
    # This reply's own versioned decision envelope (``{version, evaluations, skipped}``, written by pipeline/passes/judge) and
    # the decision cooldown state as of this reply.
    decision_evaluations: dict
    decision_cooldowns: dict[str, int]


class UserAttachmentRow(TypedDict, total=False):
    """A row from ``user_attachments`` (schema.py)."""

    id: int
    message_id: int
    mime_type: str
    data_b64: str
    filename: str | None
    size: int | None
    created_at: str


class UserAttachmentSummary(TypedDict):
    """A ``user_attachments`` row without its bytes, as the message listing
    projects it. The client loads the bytes from the attachment content route.
    """

    id: int
    message_id: int
    mime_type: str
    filename: str | None
    size: int | None
    created_at: str


class _WorkflowAttachmentColumns(TypedDict):
    """Every ``workflow_attachments`` column but the bytes and the FK."""

    id: int
    mime_type: str
    filename: str | None
    created_at: str
    workflow_id: str
    parent_attachment_id: int | None
    annotation: str | None
    seed: str | None
    generation_metadata: str | None
    consumption_metadata: str | None
    active_sibling_id: int | None
    recent_accesses: str | None


class WorkflowAttachmentRowBase(_WorkflowAttachmentColumns):
    """Common byte-reading attachment projection; WorkflowAttachmentRow adds message_id.

    Message-scoped readers omit that redundant FK. data_b64 becomes EVICTED_MARKER after eviction; see secondary-workflow.md section 9.
    """

    data_b64: str


class WorkflowAttachmentSummary(TypedDict):
    """A ``workflow_attachments`` row as the message listing projects it: without its bytes, and without the server-only
    ``generation_metadata`` and ``recent_accesses``. ``evicted`` is 1 when ``data_b64`` holds EVICTED_MARKER, which is the only
    thing the listing needs to know about the bytes; the client loads them from the attachment content route.
    """

    id: int
    message_id: int
    mime_type: str
    filename: str | None
    created_at: str
    workflow_id: str
    parent_attachment_id: int | None
    annotation: str | None
    seed: str | None
    consumption_metadata: str | None
    active_sibling_id: int | None
    evicted: int


class WorkflowAttachmentMeta(_WorkflowAttachmentColumns):
    """A ``workflow_attachments`` row with nothing read from its bytes -- not even the listing's ``evicted`` flag, which has to
    load them -- as get_workflow_attachment_meta() returns it.
    """

    message_id: int


class WorkflowAttachmentRow(WorkflowAttachmentRowBase):
    """A fully-projected ``workflow_attachments`` row -- the shared columns plus the ``message_id`` FK -- as
    get_workflow_attachment_by_id() and the per-message attachment glue return it.
    """

    message_id: int


class ImageAttachmentRef(TypedDict):
    """An image attachment on a message with nothing read from its bytes, from either table.

    ``source`` names the table: ``workflow`` for ``workflow_attachments``, ``upload`` for ``user_attachments``, whose rows carry
    NULL for the workflow columns.
    """

    id: int
    message_id: int
    source: Literal["workflow", "upload"]
    mime_type: str
    workflow_id: str | None
    parent_attachment_id: int | None
    active_sibling_id: int | None


class KeptMessageRow(TypedDict):
    """One message of a kept branch as a search across chats reads it; *depth* counts back from the last message read."""

    id: int
    conversation_id: str
    depth: int
    role: str
    content: str
    created_at: str
    persona_name: str | None
    speaker_member_id: str | None


class MessageWithAttachments(MessageRow, total=False):
    """A ``MessageRow`` after the query layer glues on its attachment rows in place. The extra keys are not columns;
    _attach_attachments() populates them, hence ``total=False``.
    """

    user_attachments: list[UserAttachmentRow]
    workflow_attachments: list[WorkflowAttachmentRow | WorkflowAttachmentMeta]


class MessageListing(MessageRow, total=False):
    """A ``MessageRow`` as get_messages_with_branch_info() shapes it for the
    client: byte-free attachment summaries plus branch navigation metadata.
    """

    user_attachments: list[UserAttachmentSummary]
    workflow_attachments: list[WorkflowAttachmentSummary]
    branch_count: int
    branch_index: int
    prev_branch_id: int | None
    next_branch_id: int | None


# NOTE on the ``int`` columns below: SQLite has no boolean type. Columns the schema declares ``BOOLEAN`` / flags (enabled,
# required, case_insensitive, constant, ...) come back from ``dict(row)`` as 0/1 ints, so they are typed ``int`` to match the
# runtime value, not ``bool``.


class EndpointRow(TypedDict):
    """A row from the ``endpoints`` table. Every query selects exactly these
    columns (avatar/secret columns are never projected here)."""

    id: int
    url: str
    api_key: str
    active_model_config_id: int | None
    agent_active_model_config_id: int | None
    completion_mode: CompletionMode
    proxy: str
    # 'chat' for Writer/Agent endpoints, 'judge' for classifier endpoints.
    kind: EndpointKind


class ModelConfigRow(TypedDict):
    """A row from the ``model_configs`` table (``SELECT *``)."""

    id: int
    endpoint_id: int
    model_name: str
    temperature: float | None
    min_p: float | None
    top_k: int | None
    top_p: float | None
    repetition_penalty: float | None
    max_tokens: int | None
    role: AgentLane
    reasoning_effort: str
    reasoning_effort_param: str
    reasoning_effort_value: str
    extra_headers: str
    extra_body: str


class WorldRow(TypedDict):
    """World row. content_revision changes on lore mutations, including apply/undo/reset,
    but not enablement toggles or renames, which must not stale pending proposals.
    """

    id: str
    name: str
    is_global: int  # whether the active profile marks it global; profile_worlds holds the marks
    dynamic_enabled: int
    content_revision: int
    created_at: str
    updated_at: str


class LorebookEntryRow(TypedDict):
    """Persisted lorebook entry."""

    id: int
    world_id: str
    name: str
    content: str
    keywords: list
    case_insensitive: int
    constant: int
    at_depth: int
    use_regex: int
    selective: int
    secondary_keys: list
    exclude_recursion: int
    prevent_recursion: int
    delay_until_recursion: int
    probability: int
    priority: int
    enabled: int
    sort_order: int
    entry_layer: str
    entry_revision: int
    overlay_action: str
    supersedes_entry_id: int | None
    archived: int
    created_at: str
    updated_at: str


class MemberSheetProposalRow(TypedDict):
    """One staged scene-sheet rewrite per member, derived from an exchange.

    base_sheet guards against intervening edits; exchange_id records provenance because the pass runs once per exchange.
    """

    id: int
    conversation_id: str
    member_id: str
    exchange_id: str
    base_sheet: str
    proposed_sheet: str
    summary: str
    status: str
    created_at: str
    decided_at: str | None


class WorldChangesetRow(TypedDict):
    """World changeset with decoded operations and before/after snapshots.

    Re-evaluated originals end as superseded, even without a replacement. Source
    ids use SET NULL; stored labels keep history readable after chat deletion.
    """

    id: int
    world_id: str
    status: str
    base_revision: int
    applied_revision: int | None
    source_user_message_id: int | None
    source_assistant_message_id: int | None
    source_conversation_id: str | None
    source_character_label: str
    source_conversation_label: str
    origin: str
    summary: str
    operations: list
    before_entries: list
    after_entries: list
    reverts_changeset_id: int | None
    supersedes_changeset_id: int | None
    created_at: str
    decided_at: str | None
    applied_at: str | None


class ActiveLorebookEntryRow(LorebookEntryRow):
    """A :class:`LorebookEntryRow` joined with its world's name, as ``get_active_lorebook_entries()`` returns it (it selects
    ``w.name AS world_name`` on top of ``le.*``). Required-base + extension idiom: the single-entry readers project only
    ``le.*`` and return the base, while this join reader projects a strict superset and adds ``world_name`` (used to group
    the Director's agentic-lorebook catalog by world).
    """

    world_name: str


LibrarySqlCell = str | int | float | None


class LibraryQueryResult(TypedDict, total=False):
    """One sandboxed library query: rows, or an ``error`` sentence instead.

    ``more_rows`` is set when the row limit or the result-size cap cut rows off.
    """

    columns: list[str]
    rows: list[list[LibrarySqlCell]]
    more_rows: bool
    error: str


class AvatarVersionRow(TypedDict):
    """A card avatar's version, thumbnail focus, and whether the focus detector is switched on."""

    updated_at: str
    focus: list[float] | None
    focus_stamp: str
    detector_enabled: int


class UserPersonaRow(TypedDict):
    """A user persona without avatar bytes."""

    id: int
    name: str
    description: str
    avatar_color: str | None
    avatar_mime: str | None
    has_avatar: bool
    created_at: str
    updated_at: str


class InteractiveFragmentRow(TypedDict):
    """A row from ``interactive_fragments`` (``SELECT *``). A card-embedded fragment has no ``profile_id``."""

    profile_id: NotRequired[str]
    id: str
    label: str
    description: str
    field_type: str
    required: int
    enabled: int
    injection_label: str
    sort_order: int
    cooldown_turns: int
    # State-only settings, NULL for other fragment types; parsed with defaults by ``core.fragment_state.state_fragment_of``.
    state_mode: str | None
    state_update: str | None
    state_inject: str | None
    state_max_entries: int | None
    # Decision fields are NULL for other fragment types; JSON fields are decoded
    # at query boundaries and the definition is validated as a whole.
    decision_type: str | None
    decision_inject: str | None
    decision_state_template: str | None
    decision_instructions: str | None
    decision_criteria: dict[str, str] | list[str] | None
    decision_outputs: dict[str, str] | None
    decision_resolution: str | None
    decision_threshold: float | None
    decision_confidence_floor: float | None
    # Recast and rewrite only; '' means the fragment runs every turn.
    gate_question: str
    # Recast and rewrite only; previous replies the gate shows the Judge (0 = draft alone).
    gate_replies: int
    # Recast, rewrite, feedback and agentic only; '' = always, None = a malformed value on an imported card.
    gate_script: str | None
    # Recast and rewrite only; 1 = re-check that gate after each edit and edit again while it still holds.
    gate_script_strict: int
    gate_question_strict: int
    # Agentic only, NULL for other fragment types; decoded at the query boundary, parsed by ``core.agentic``.
    agentic: dict[str, Any] | None


class ProfileModels(TypedDict):
    """The model choices that are not lane picks; those are ``ProfileLanes``."""

    agent_same_as_writer: int
    judge_model: str


class LaneRef(TypedDict, total=False):
    """What a lane pick named when it was saved. A backup made without the endpoints leaves the lane's foreign keys NULL, so on
    switch a NULL lane goes to the live endpoint of the lane's kind with this URL, preferring the one with this id, and to its
    model config of the lane's role with this model name, preferring the one with this id."""

    endpoint_id: int
    url: str
    model_config_id: int
    model_name: str


class PersonaRef(TypedDict):
    """What a profile's persona was when it was saved. A backup made without the personas leaves ``persona_id`` NULL, so on
    switch a NULL persona goes to the live persona with this name, preferring the one with this id."""

    persona_id: int
    name: str


class ProfileConfig(TypedDict, total=False):
    """``profiles.config``. Every section is optional: a config read from an older or partial file applies what it has."""

    settings: dict[str, Any]  # the PROFILE_SETTINGS columns, JSON ones decoded
    models: ProfileModels
    lanes: dict[str, LaneRef]  # "writer", "agent" and "judge"; a lane with no pick is left out
    persona: PersonaRef | None  # None: the profile has no active persona
    # By workflow id, the top-level keys of its config slot the workflow declares per-profile; a workflow whose live slot was
    # empty is left out.
    workflows: dict[str, dict[str, Any]]
    # By workflow id, the on/off flag of each workflow that declares its flag per-profile.
    workflow_enabled: dict[str, bool]


class ProfileLanes(TypedDict):
    """A profile's lane picks, the ``profiles`` foreign-key columns. On switch a None lane is looked up by its ``LaneRef``; one it
    does not find keeps its live value for the Writer and the Agent, and turns the Judge off."""

    writer_endpoint_id: int | None
    writer_model_config_id: int | None
    agent_endpoint_id: int | None
    agent_model_config_id: int | None
    judge_endpoint_id: int | None


class ProfileState(ProfileLanes):
    """What a profile's setup holds, and what the live rows hold."""

    config: ProfileConfig
    persona_id: int | None


class ProfileRow(ProfileState):
    """A row from ``profiles``."""

    id: str
    name: str


class PromptBlockRow(TypedDict):
    """A row from ``prompt_blocks``: a marker (``kind`` is its id) or a custom block (``kind`` is ``'custom'``)."""

    profile_id: str
    id: str
    kind: str
    label: str
    content: str
    role: LayoutRole
    region: LayoutRegion
    sort_order: int
    enabled: int


class MoodFragmentRow(TypedDict):
    """A row from ``mood_fragments`` (``SELECT *``). A card-embedded fragment has no ``profile_id``."""

    profile_id: NotRequired[str]
    id: str
    label: str
    description: str
    prompt_text: str
    negative_prompt: str
    cooldown_turns: int
    enabled: int


class FragmentStateEventRow(TypedDict):
    """A state event row; mode is captured for display, while source identifies its author."""

    id: int
    conversation_id: str
    message_id: int
    fragment_id: str
    entry_id: str
    op: str
    text: str | None
    mode: str | None
    fragment_label: str
    source: str
    created_at: str


class DirectorStateRow(TypedDict):
    """The director-state dict returned by ``get_director_state()``.

    The JSON columns are decoded before return: ``active_moods`` and ``keywords`` to lists, ``macro_choices`` to a dict. When no
    row exists the query synthesizes the same shape with empty containers.
    """

    conversation_id: str
    active_moods: list
    keywords: list
    macro_choices: dict[str, str]


class GenerationTimingRow(TypedDict):
    """One non-overlapping generation step stored in the Inspector log."""

    phase: str
    label: str
    elapsed_ms: int
    status: str
    fragment_id: NotRequired[str]


class ConversationLogRow(TypedDict):
    """Conversation log with decoded tool_calls, active_moods_after and feedback.

    Unset nullable columns stay None. The single-message reader defaults reasoning
    fields to empty strings; both readers default feedback for pre-feature rows.
    """

    id: int
    conversation_id: str
    turn_index: int
    tool_calls: list
    active_moods_after: list
    injection_block: str | None
    injection_block_without_moods: str | None
    agent_latency_ms: int | None
    latency_breakdown: list[GenerationTimingRow]
    # ``{"writer": name, "agent": name}``; the agent only when the Agent was on. ``{}`` for rows that predate it.
    models: dict[str, str]
    created_at: str
    message_id: int | None
    reasoning_director: str | None
    reasoning_writer: str | None
    reasoning_editor: str | None
    feedback: dict
    # JSON-decoded ``{"rejected": [...], "dropped": [...]}`` for the turn's state
    # operations; ``{}`` for rows that predate it or had nothing to report.
    state_report: dict
    # The turn's agentic runs by id, and the agentic fragments it skipped and why; ``{}`` when it had none.
    agentic_report: dict
    # Decision records joined from the reply message; empty when the turn had none.
    decision_evaluations: dict


class CharacterCardRow(TypedDict, total=False):
    """Persisted character-card row."""

    id: str
    name: str
    description: str
    personality: str
    scenario: str
    first_mes: str
    mes_example: str
    creator_notes: str
    system_prompt: str
    post_history_instructions: str
    tags: list
    creator: str
    character_version: str
    alternate_greetings: list
    avatar_b64: str | None
    avatar_mime: str | None
    source_format: str
    world_id: str | None
    created_at: str
    updated_at: str
    workflow_state: str | None
    persona_lock_id: int | None
    extensions: dict
    has_avatar: bool
    has_expressions: bool
    def_chars: int
    display_scripts: list[dict]
    display_css: str
    #: The avatar thumbnail's version, for its URL's ``?v=``; set by the list route.
    avatar_thumb: str


class DocumentListRow(TypedDict):
    """Lightweight sidebar document projection; DocumentRow adds the full content."""

    id: str
    title: str
    created_at: str
    updated_at: str


class DocumentRow(DocumentListRow):
    """A full ``documents`` row as ``get_document`` returns it. Extends the list
    projection with the body and the decoded spans. ``generated_spans`` is the
    JSON-*decoded* list (only ``get_document`` decodes it -- the list query never
    selects the column)."""

    content: str
    generated_spans: list
    revision: int


class AccessPasswordRow(TypedDict):
    password_hash: str
