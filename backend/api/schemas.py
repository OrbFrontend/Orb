"""Pydantic request and response models for the HTTP API."""

from __future__ import annotations

import base64
import json
import re
from typing import Annotated, Any, ClassVar, Literal
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from ..core.agentic import TOOL_LIMIT_RANGE, WAIT_SECONDS_RANGE
from ..core.domain_types import AgentLane, CompletionMode, EndpointKind
from ..core.fragment_state import STATE_MAX_ENTRIES_CEILING
from ..features.assistant import MAX_ITEM_CHARS, MAX_SELECTION_CHARS


class _PartialUpdate(BaseModel):
    """Omission leaves a field alone; explicit null is valid only for nullable columns."""

    nullable_fields: ClassVar[frozenset[str]] = frozenset()

    @model_validator(mode="before")
    @classmethod
    def _reject_nulls(cls, data: Any) -> Any:
        if isinstance(data, dict):
            for name, value in data.items():
                if name in cls.model_fields and value is None and name not in cls.nullable_fields:
                    raise ValueError(f"{name} cannot be null")
        return data


class SettingsUpdate(_PartialUpdate):
    nullable_fields = frozenset({"active_persona_id", "active_endpoint_id", "agent_endpoint_id"})
    # The connection (endpoint_url, api_key), model_name and hyperparameters (temperature, min_p, top_k, top_p,
    # repetition_penalty, max_tokens) are NOT on this contract: they live on the active endpoint and its model_config, edited
    # via /endpoints/{id} and /models/{id}, and get_settings() overlays them for reads. The frontend still includes them in its
    # /settings PUT payload; extra fields are ignored (default Pydantic behavior), mirroring completion_mode.
    user_name: str | None = None
    user_description: str | None = None
    enabled_tools: dict[str, bool] | None = None
    enable_agent: bool | None = None
    agentic_lorebook_enabled: bool | None = None
    lorebook_recursive_scan: bool | None = None
    reasoning_enabled_passes: dict | None = None
    reasoning_prefill_passes: dict | None = None
    active_persona_id: int | None = None
    character_library_view: str | None = None
    character_library_sort: str | None = None
    active_endpoint_id: int | None = None
    show_editor_diff: bool | None = None
    show_chat_avatars: bool | None = None
    inspector_inline: bool | None = None
    show_mood_injection: bool | None = None
    editor_audit_toggles: dict | None = None
    # Document-mode Output Auditor (doc-owned columns; deliberately not shared
    # with editor_audit_toggles so a doc-mode save can't perturb chat scanners).
    document_audit_enabled: bool | None = None
    document_audit_autopatch: bool | None = None
    document_audit_toggles: dict | None = None
    document_prose_rewriter_enabled: bool | None = None
    hide_streaming_until_baked: bool | None = None
    expression_rendering: Literal["classic", "expression"] | None = None
    prevent_prompt_overrides: bool | None = None
    agent_same_as_writer: bool | None = None
    agent_endpoint_id: int | None = None
    assistant_instructions: str | None = Field(default=None, max_length=MAX_ITEM_CHARS)
    assistant_reasoning: bool | None = None
    # Group id -> on; a missing id is on. Ids the server does not know are kept and ignored.
    assistant_tool_groups: dict[Annotated[str, Field(min_length=1, max_length=32)], bool] | None = Field(
        default=None, max_length=32
    )
    searxng_url: str | None = Field(default=None, max_length=500)

    @field_validator("searxng_url")
    @classmethod
    def _validate_searxng_url(cls, v: str | None) -> str | None:
        # Empty means no search server. A set value is the server's base address, stored without a trailing slash.
        if v is None:
            return v
        v = v.strip().rstrip("/")
        if v and urlsplit(v).scheme.lower() not in ("http", "https"):
            raise ValueError("SearXNG URL must start with http:// or https://")
        return v

    director_individual_fragments: bool | None = None
    editor_reply_edits_enabled: bool | None = None
    editor_individual_fragments: bool | None = None
    editor_audit_after_fragments: bool | None = None
    inspector_open_states: dict | None = None
    workflows_globally_enabled: bool | None = None
    # Floor, not a formality: the cap is enforced by evicting on the next
    # attachment write, so a fumbled 0 would blank the whole artifact cache.
    attachment_cache_budget_bytes: int | None = Field(default=None, ge=50 * 1024 * 1024)


class StateOperation(BaseModel):
    """One manual State-tab operation, anchored server-side to the active leaf.

    ``set``/``clear`` apply to a one-value fragment; ``add`` to a multiple-entry
    one; ``revise`` and ``retire`` name an active ``entry_id`` in either mode.
    """

    fragment_id: str
    op: Literal["set", "clear", "add", "revise", "retire"]
    text: str = ""
    entry_id: str = ""


class WorkflowConfigUpdate(BaseModel):
    # Required (no default): a body lacking "config" is a 422, not a silent
    # clear; an explicit {"config": {}} is the intentional reset-to-defaults.
    config: dict


class WorkflowEnabledUpdate(BaseModel):
    # Required (no default): a body lacking "enabled" is a 422, mirroring
    # WorkflowConfigUpdate -- the per-workflow toggle is never an implicit value.
    enabled: bool


class EndpointCreate(BaseModel):
    """A saved connection. ``kind`` picks the lane that may select it: the Writer/Agent ``chat`` pool, or the decision
    classifier's own ``judge`` rows. It is set once, at creation, and ``EndpointUpdate`` deliberately omits it -- a row that
    changed lanes would silently take its credentials somewhere the user never pointed them.
    """

    url: str
    api_key: str = ""
    kind: EndpointKind = "chat"


class EndpointUpdate(_PartialUpdate):
    nullable_fields = frozenset({"active_model_config_id", "agent_active_model_config_id"})
    url: str | None = None
    api_key: str | None = None
    active_model_config_id: int | None = None
    agent_active_model_config_id: int | None = None
    completion_mode: CompletionMode | None = None
    proxy: str | None = None

    @field_validator("proxy")
    @classmethod
    def _validate_proxy(cls, v: str | None) -> str | None:
        # Empty/blank means "no proxy". A set value must use a scheme httpx accepts (http/https, or socks5 via the httpx[socks]
        # extra); reject anything else here so a typo fails at save time, not on every LLM turn.
        if v is None:
            return v
        v = v.strip()
        if not v:
            return ""
        if urlsplit(v).scheme.lower() not in ("http", "https", "socks5"):
            raise ValueError("proxy URL must start with http://, https://, or socks5://")
        return v


# RFC 7230 token: the only characters a header name may contain. h11 rejects anything else when the request is sent, and that
# exception is not retryable, so an unchecked name kills every subsequent turn with an opaque error.
_HEADER_NAME_RE = re.compile(r"[A-Za-z0-9!#$%&'*+.^_`|~-]+")


def _check_extra_headers(v: str) -> str:
    """Validate optional extra request headers."""
    v = v.strip()
    if not v:
        return ""
    for raw in v.splitlines():
        line = raw.strip()
        if not line or line.startswith("#"):
            continue
        name, sep, value = line.partition(":")
        name, value = name.strip(), value.strip()
        if not sep or not name:
            raise ValueError(f"each header line must be 'Name: value' (got {line!r})")
        if not _HEADER_NAME_RE.fullmatch(name):
            raise ValueError(f"header name must be an HTTP token (got {line!r})")
        if not value.isascii() or any(ord(c) < 0x20 and c != "\t" for c in value):
            raise ValueError(f"header value must be ASCII without control characters (got {line!r})")
    return v


def _check_extra_body(v: str) -> str:
    """Validate an extra-body field: it must be a JSON object.

    It is merged into the request body, so a list or scalar has nothing to merge.
    """
    v = v.strip()
    if not v:
        return ""
    try:
        parsed = json.loads(v)
    except ValueError as e:
        raise ValueError(f"extra body must be valid JSON: {e}") from e
    if not isinstance(parsed, dict):
        raise ValueError(f"extra body must be a JSON object, not {type(parsed).__name__}")
    return v


class ModelConfigCreate(BaseModel):
    model_config = {"protected_namespaces": ()}

    model_name: str
    # ``null`` is deliberate: it means omit this key from the provider request
    # and let that endpoint apply its own default.  The numeric defaults still
    # apply when a field is absent while creating a config.
    temperature: float | None = 0.8
    min_p: float | None = 0.0
    top_k: int | None = 40
    top_p: float | None = 0.95
    repetition_penalty: float | None = 1.0
    max_tokens: int | None = 4096
    role: AgentLane = "writer"
    reasoning_effort: str = ""
    reasoning_effort_param: str = ""
    reasoning_effort_value: str = ""
    extra_headers: str = ""
    extra_body: str = ""

    _check_headers = field_validator("extra_headers")(_check_extra_headers)
    _check_body = field_validator("extra_body")(_check_extra_body)


class ModelConfigUpdate(_PartialUpdate):
    model_config = {"protected_namespaces": ()}
    nullable_fields = frozenset({"temperature", "min_p", "top_k", "top_p", "repetition_penalty", "max_tokens"})

    model_name: str | None = None
    temperature: float | None = None
    min_p: float | None = None
    top_k: int | None = None
    top_p: float | None = None
    repetition_penalty: float | None = None
    max_tokens: int | None = None
    reasoning_effort: str | None = None
    reasoning_effort_param: str | None = None
    reasoning_effort_value: str | None = None
    extra_headers: str | None = None
    extra_body: str | None = None

    # ``exclude_unset=True`` distinguishes an absent PATCH field from an explicit
    # ``null``.  The latter clears a model-config value and omits it on the wire.
    @field_validator("extra_headers")
    @classmethod
    def _validate_extra_headers(cls, v: str | None) -> str | None:
        return v if v is None else _check_extra_headers(v)

    @field_validator("extra_body")
    @classmethod
    def _validate_extra_body(cls, v: str | None) -> str | None:
        return v if v is None else _check_extra_body(v)


class ProfileCreate(BaseModel):
    name: str = Field(min_length=1, max_length=120)
    copy_from: str | None = None


class ProfileRename(BaseModel):
    name: str = Field(min_length=1, max_length=120)


class ProfileActive(BaseModel):
    id: str


class PromptBlockCreate(BaseModel):
    label: str = ""
    content: str = ""
    # None takes the region's default role.
    role: Literal["system", "user", "assistant"] | None = None
    region: Literal["prefix", "writer"] = "writer"


class PromptBlockUpdate(BaseModel):
    label: str | None = None
    content: str | None = None
    role: Literal["system", "user", "assistant"] | None = None
    enabled: bool | None = None


class PromptBlockOrder(BaseModel):
    prefix: list[str]
    writer: list[str]


class MoodFragmentCreate(BaseModel):
    id: str
    label: str
    description: str
    prompt_text: str
    negative_prompt: str = ""
    cooldown_turns: int = Field(0, ge=0)
    enabled: bool = True


class MoodFragmentUpdate(BaseModel):
    id: str | None = None
    label: str | None = None
    description: str | None = None
    prompt_text: str | None = None
    negative_prompt: str | None = None
    cooldown_turns: int | None = Field(None, ge=0)
    enabled: bool | None = None


# Shared decision authoring fields for create and update schemas.
class _DecisionFields(BaseModel):
    decision_type: Literal["noul", "choice", "score"] | None = None
    decision_inject: Literal["director", "writer", "both"] | None = None
    decision_state_template: str | None = None
    decision_instructions: str | None = None
    decision_criteria: dict[str, str] | list[str] | None = None
    decision_outputs: dict[str, str] | None = None
    decision_resolution: Literal["threshold", "roll", "argmax", "weighted", "gated", "nearest"] | None = None
    decision_threshold: float | None = Field(None, ge=0.0, le=1.0)
    decision_confidence_floor: float | None = Field(None, ge=0.0, le=1.0)


# State-fragment settings; NULL for other fragment types, but an agentic one keeps who reads its Answer in state_inject.
class _StateFields(BaseModel):
    state_mode: Literal["value", "entries"] | None = None
    state_update: Literal["after_reply", "before_writer", "manual"] | None = None
    state_inject: Literal["off", "director", "writer", "both"] | None = None
    state_max_entries: int | None = Field(None, ge=0, le=STATE_MAX_ENTRIES_CEILING)


# An agentic fragment's settings. Each may be left out: a new fragment takes its default, an update keeps what is stored.
class AgenticSettings(BaseModel):
    trigger: Literal["before_director"] | None = None
    # Checked against the tools a fragment may have, with the rest of the definition.
    tools: list[Annotated[str, Field(min_length=1, max_length=64)]] | None = Field(None, max_length=64)
    chats: Literal["this_chat", "character_chats", "every_chat"] | None = None
    output: Literal["answer"] | None = None
    situation: str | None = None
    tool_limit: int | None = Field(None, ge=TOOL_LIMIT_RANGE[0], le=TOOL_LIMIT_RANGE[1])
    wait_seconds: int | None = Field(None, ge=WAIT_SECONDS_RANGE[0], le=WAIT_SECONDS_RANGE[1])
    think: bool | None = None
    search_first: bool | None = None
    other_personas: bool | None = None


class InteractiveFragmentCreate(_DecisionFields, _StateFields):
    id: str
    label: str
    description: str
    field_type: Literal["string", "array", "state", "feedback", "recast", "rewrite", "decision", "agentic"] = "string"
    required: bool = False
    enabled: bool = True
    injection_label: str
    sort_order: int | None = None
    cooldown_turns: int = Field(0, ge=0)
    gate_question: str = ""
    gate_replies: int = Field(0, ge=0, le=10)
    gate_script: str = ""
    gate_script_strict: bool = False
    gate_question_strict: bool = False
    agentic: AgenticSettings | None = None


class InteractiveFragmentUpdate(_DecisionFields, _StateFields):
    id: str | None = None
    label: str | None = None
    description: str | None = None
    field_type: Literal["string", "array", "state", "feedback", "recast", "rewrite", "decision", "agentic"] | None = None
    required: bool | None = None
    enabled: bool | None = None
    injection_label: str | None = None
    sort_order: int | None = None
    cooldown_turns: int | None = Field(None, ge=0)
    gate_question: str | None = None
    gate_replies: int | None = Field(None, ge=0, le=10)
    gate_script: str | None = None
    gate_script_strict: bool | None = None
    gate_question_strict: bool | None = None
    agentic: AgenticSettings | None = None


class FragmentConditionCheck(BaseModel):
    script: str = ""
    # For a fragment that runs before there is a reply to read.
    before_reply: bool = False


class AgenticGrant(BaseModel):
    """The definition the user was shown and allows, by its digest."""

    digest: str


class InteractiveFragmentReorder(BaseModel):
    ids: list[str] = Field(min_length=1)

    @model_validator(mode="after")
    def _unique_ids(self):
        if len(set(self.ids)) != len(self.ids):
            raise ValueError("Each interactive fragment may appear only once in a reorder")
        return self


class DecisionConfigUpdate(BaseModel):
    """Judge endpoint and model; the decisions route is derived from the URL."""

    decision_endpoint_id: int | None = None
    decision_model: str | None = None


class WorldCreate(BaseModel):
    is_global: bool = False
    name: str


class ConversationWorldUpdate(BaseModel):
    enabled: bool


class WorldUpdate(BaseModel):
    name: str | None = None
    is_global: bool | None = None
    dynamic_enabled: bool | None = None


class WorldDynamicToggle(BaseModel):
    """Body of the dedicated Dynamic Worlds enable/disable route."""

    enabled: bool


class ChangesetOperation(BaseModel):
    """One reviewed operation in a changeset edit.

    Deliberately permissive: the route re-validates every field against the live World (``features.lorebook.validate_proposal``)
    before anything is applied, so this shape is a transport contract, not the authority on what is legal.
    """

    op: Literal["create", "replace", "suppress", "update", "archive"]
    target_entry_id: int | None = None
    # Round-tripped from the proposal so an edit-then-apply does not drop the before/after the card was reviewed against;
    # re-derived on validation anyway, so a client that omits or fakes them changes nothing.
    target_name: str = ""
    target_content: str = ""
    name: str = ""
    content: str = ""
    activation: Literal["constant", "keywords"] = "keywords"
    keywords: list[str] = []
    rationale: str = ""


class ChangesetEdit(BaseModel):
    """Edit a pending proposal before deciding on it.

    Omitting a field leaves it as proposed; sending ``operations`` replaces the
    whole list, which is how removing an individual operation is expressed.
    """

    summary: str | None = None
    operations: list[ChangesetOperation] | None = None


class ChangesetApply(ChangesetEdit):
    """Apply a pending proposal, optionally editing it in the same request.

    One request so the edit and the apply share a transaction boundary: what the user reviewed is exactly what commits.
    """


class LorebookEntryCreate(BaseModel):
    name: str
    content: str = ""
    keywords: list[str] = []
    case_insensitive: bool = True
    constant: bool = False
    at_depth: bool = False
    use_regex: bool = False
    selective: bool = False
    secondary_keys: list[str] = []
    exclude_recursion: bool = False
    prevent_recursion: bool = False
    delay_until_recursion: int = Field(default=0, ge=0)  # 0 off, else the recursion level
    probability: int = Field(default=100, ge=0, le=100)  # percent chance an activated entry is inserted
    priority: int = 100
    enabled: bool = True


class LorebookEntryUpdate(BaseModel):
    name: str | None = None
    content: str | None = None
    keywords: list[str] | None = None
    case_insensitive: bool | None = None
    constant: bool | None = None
    at_depth: bool | None = None
    use_regex: bool | None = None
    selective: bool | None = None
    secondary_keys: list[str] | None = None
    exclude_recursion: bool | None = None
    prevent_recursion: bool | None = None
    delay_until_recursion: int | None = Field(default=None, ge=0)
    probability: int | None = Field(default=None, ge=0, le=100)
    priority: int | None = None
    enabled: bool | None = None


class LorebookImportPayload(BaseModel):
    # Accept raw standalone World Info, Tavern V2 or V3 character_book JSON.
    # Entry-field normalization belongs to the lorebook importer.
    entries: Any


class GroupMemberSpec(BaseModel):
    id: str | None = None
    speaker_key: str | None = None
    character_card_id: str | None = None
    display_name: str = ""
    public_profile_override: str | None = None
    # The member's own sheet for this scene. Accepted under every ``group_context_mode``, like ``public_profile_override`` and
    # the scene-profile drafter: which modes *send* it is a UI concern, not a server rule, and a half-gated field would leave
    # the two disagreeing.
    card_sheet_override: str | None = None
    member_kind: Literal["character", "narrator"] = "character"
    muted: bool = False


class ConversationCreate(BaseModel):
    title: str = "New Conversation"
    character_card_id: str | None = None
    character_name: str = ""
    character_scenario: str = ""
    first_mes: str = ""
    post_history_instructions: str = ""
    kind: Literal["solo", "group"] = "solo"
    members: list[GroupMemberSpec] = []
    group_turn_mode: Literal["manual", "round_robin", "director"] = "director"
    group_max_speakers: int = Field(default=3, ge=1, le=8)
    # A new scene has no cast history to reason about, so creation always takes
    # the behaviour-preserving default; the control lives in Group settings.
    group_context_mode: Literal["private", "shared", "swap"] = "private"
    opening_speaker_key: str | None = None


class ConversationUpdate(BaseModel):
    title: str | None = None
    # Persona lock for this conversation; an explicit null clears it (the route
    # uses model_dump(exclude_unset=True), so absence leaves it untouched).
    persona_lock_id: int | None = None
    group_turn_mode: Literal["manual", "round_robin", "director"] | None = None
    group_max_speakers: int | None = Field(default=None, ge=1, le=8)
    group_context_mode: Literal["private", "shared", "swap"] | None = None
    group_sheet_updates: bool | None = None
    character_scenario: str | None = None
    post_history_instructions: str | None = None


class GroupRosterUpdate(BaseModel):
    members: list[GroupMemberSpec]


class SpeakRequest(BaseModel):
    speaker_member_id: str


class PublicProfilePayload(BaseModel):
    appearance: str = ""
    role: str = ""


class SceneProfileGenerateRequest(BaseModel):
    """Draft one member's scene profile.

    Card id is optional for narrator rows. Client cast_names includes unsaved modal members but accepts names only to preserve
    private perspective; omitting it falls back to the stored roster.
    """

    character_card_id: str | None = None
    display_name: str = ""
    cast_names: list[str] = []


class SceneProfileDraft(BaseModel):
    """The rendered two-liner, ready to drop into the override box."""

    profile: str


class RollingCompressionUpdate(BaseModel):
    threshold: int | None = Field(ge=2048, le=1000000)
    summary: Annotated[str, StringConstraints(strip_whitespace=True)] | None = None
    expected_summary: str | None = None
    message_id: int | None = None


class SummarizeRequest(BaseModel):
    keep_count: int  # must be one of 2, 4, 6, 8
    custom_instructions: str | None = None
    # A revision: the summary to rewrite and what to change. Both or neither.
    draft: str | None = None
    revision: str | None = None


class CompressRequest(BaseModel):
    summary: str
    keep_count: int  # must be one of 2, 4, 6, 8


class SkipStepRequest(BaseModel):
    # The step to skip, as the turn's ``skippable`` event named it: its innermost scope, or an enclosing one to skip the
    # whole stage.
    scope_id: int


class CheckpointRequest(BaseModel):
    title: str | None = None


class DocumentSpan(BaseModel):
    # Offsets are JS/UTF-16-domain and opaque to the backend -- only shape-validated. ge=0 only, deliberately NO coupling to
    # len(content): Python counts code points and JS counts UTF-16 units, so a valid JS offset can legitimately exceed Python's
    # string length on emoji-bearing docs (see plan design table).
    start: int = Field(ge=0)
    end: int = Field(ge=0)


class DocumentCreate(BaseModel):
    title: str | None = None


class DocumentUpdate(BaseModel):
    expected_revision: int | None = Field(default=None, ge=0)
    title: str | None = None
    content: str | None = None
    generated_spans: list[DocumentSpan] | None = None

    @model_validator(mode="after")
    def _spans_need_content(self) -> DocumentUpdate:
        # content and generated_spans must travel together: spans without content would apply offsets to stale server-side text.
        # Title-only updates are unaffected (neither field set). Uses model_fields_set so an explicit content="" still counts as
        # "provided".
        if "generated_spans" in self.model_fields_set and "content" not in self.model_fields_set:
            raise ValueError("generated_spans requires content in the same update")
        if "content" in self.model_fields_set and self.expected_revision is None:
            raise ValueError("content updates require expected_revision")
        return self


class DocumentGenerateRequest(BaseModel):
    prompt: str
    # Assisted continuation: interpret ### SYSTEM/USER/ASSISTANT line macros and
    # render through the model's chat template. Defaults false -> Raw (verbatim).
    assisted: bool = False
    # Capture per-token alternatives (mikupad-style token swapping). Off by default: logprobs cost generation speed on
    # llama.cpp, and providers that can't supply them degrade to no-popup. Emits `event: probs` SSE frames.
    token_probs: bool = False


class DocumentAuditRequest(BaseModel):
    # The generated run to audit/patch. `context` is the FULL document text that preceded the run -- i.e. the generation prompt.
    # /patch byte-extends it so the server's KV prefix survives; the scanners get a server-side cap.
    draft: str
    context: str = ""
    # Same flag as DocumentGenerateRequest -- drives the context-scrubbing
    # heuristic (assisted note macros vs raw template markers).
    assisted: bool = False
    # True when the run ended early (Stop, or finish == "length"); the server
    # trims the dangling partial sentence before auditing/patching.
    truncated: bool = False


class DocumentRewriteRequest(BaseModel):
    # The selected text. Prompt scaffolding for the mode (assisted role macros, raw template-token lines) passes through.
    text: str = Field(min_length=1)
    assisted: bool = False


class AuditReportPayload(BaseModel):
    # Serialized AuditReport (analysis.report_to_dict): one `sections` entry per scanner with issues, keyed by its AUDIT_TYPES
    # name. Every entry also carries `ids` -- the numbered issues /patch addresses, empty when the finding has no patchable span
    # (structural repetition).
    total_issues: int
    is_clean: bool
    sections: dict[str, Any]


class DocumentAuditResponse(BaseModel):
    report: AuditReportPayload
    # "no_complete_sentence" when a truncated draft had nothing auditable left
    # after trimming (the /patch route also uses "clean": nothing to fix).
    skipped: str | None = None
    # True when a truncated tail fragment was excluded from the scan.
    tail_excluded: bool = False


class DocumentPatchResponse(BaseModel):
    # Full replacement text for the run (patched core + any truncated tail
    # fragment reattached verbatim). Unchanged text when nothing applied.
    patched_draft: str
    patch_count: int
    errors: list[str] = []
    report_after: AuditReportPayload
    # "no_complete_sentence" / "clean" as above, plus "no_addressable_findings"
    # when the report has issues but none resolved to a patchable span.
    skipped: str | None = None


class CharacterCardCreate(BaseModel):
    # id and source_format are normally omitted (manual creation). They are supplied by the import flow: /api/characters/import
    # parses the PNG and computes a stable deterministic ID (orb_id embedded in the card, or a SHA-256-derived UUID of the raw
    # bytes), then the frontend passes it back here on Save. Preserving the original ID means re-importing a card after deletion
    # relinks its conversation history instead of creating an orphan.
    id: str | None = Field(default=None, min_length=1, max_length=128, pattern=r"^[A-Za-z0-9_-]+$")
    source_format: str | None = None
    character_version: str = ""
    name: str
    description: str = ""

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, v: str) -> str:
        stripped = v.strip()
        if not stripped:
            raise ValueError("name must not be empty or whitespace-only")
        return stripped

    personality: str = ""
    scenario: str = ""
    first_mes: str = ""
    mes_example: str = ""
    creator_notes: str = ""
    system_prompt: str = ""
    post_history_instructions: str = ""
    tags: list[str] = []
    creator: str = ""
    alternate_greetings: list[str] = []
    avatar_b64: str | None = None
    avatar_mime: str | None = None
    world_id: str | None = None
    character_book: dict | None = None
    # V2 card extensions dict, stored verbatim (third-party keys round-trip through export). Orb's card-embedded fragments live
    # at orb.fragments; card_embedded_fragments() validates that subtree on consumption.
    extensions: dict | None = None


class CharacterImportWorld(BaseModel):
    id: str
    name: str
    content_revision: int = Field(ge=0)
    dynamic_enabled: bool


class CharacterImportPreview(BaseModel):
    world_id: str | None
    replacement: CharacterImportWorld | None


class CharacterCardImport(CharacterCardCreate):
    preview: CharacterImportPreview


class AvatarFocusUpdate(BaseModel):
    """A thumbnail crop as ``[left, top, right, bottom]`` in fractions of the avatar."""

    focus: list[float]

    @field_validator("focus")
    @classmethod
    def validate_focus(cls, v: list[float]) -> list[float]:
        if len(v) != 4 or not all(0.0 <= x <= 1.0 for x in v) or v[2] <= v[0] or v[3] <= v[1]:
            raise ValueError("focus must be [left, top, right, bottom] within the image")
        return v


class CharacterCardUpdate(BaseModel):
    name: str | None = None
    description: str | None = None

    @field_validator("name")
    @classmethod
    def name_must_not_be_blank(cls, v: str | None) -> str | None:
        if v is not None:
            stripped = v.strip()
            if not stripped:
                raise ValueError("name must not be empty or whitespace-only")
            return stripped
        return v

    personality: str | None = None
    scenario: str | None = None
    first_mes: str | None = None
    mes_example: str | None = None
    creator_notes: str | None = None
    system_prompt: str | None = None
    post_history_instructions: str | None = None
    tags: list[str] | None = None
    creator: str | None = None
    alternate_greetings: list[str] | None = None
    avatar_b64: str | None = None
    avatar_mime: str | None = None
    world_id: str | None = None
    extensions: dict | None = None
    # Persona lock for this character card; an explicit null clears it (handled
    # via model_fields_set in api_update_character since the route drops Nones).
    persona_lock_id: int | None = None


# Attachment ceilings, mirroring what the composer enforces client-side (frontend/validate.js). They are re-checked here because
# the composer is not the only thing that can reach this route, and because an attachment is stored base64 on the message row
# and re-rendered as a `data:` URL on every read of the conversation -- the cost of one oversized upload is paid on every
# repaint, forever.
MAX_ATTACHMENT_BYTES = 10 * 1024 * 1024
MAX_ATTACHMENTS_PER_MESSAGE = 10
MAX_ATTACHMENT_TOTAL_BYTES = 20 * 1024 * 1024
MAX_ATTACHMENT_FILENAME = 255

# type/subtype, no parameters. The value is interpolated into a `data:` URL in
# the client, so anything that is not a plain MIME type has no business here.
_MIME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}/[A-Za-z0-9][A-Za-z0-9!#$&^_.+-]{0,126}$")


class AttachmentIn(BaseModel):
    b64: str
    mime: str
    filename: str | None = None
    size: int | None = None

    @field_validator("mime")
    @classmethod
    def validate_mime(cls, v: str) -> str:
        mime = v.strip()
        if not _MIME_RE.match(mime):
            raise ValueError("Invalid MIME type")
        return mime.lower()

    @field_validator("filename")
    @classmethod
    def validate_filename(cls, v: str | None) -> str | None:
        if v is None:
            return None
        # Control characters are invisible wherever the name is shown, which is exactly what makes them useful for disguising
        # one. Bound the length too: the name is rendered on every read of the message.
        name = "".join(ch for ch in v if ch.isprintable()).strip()[:MAX_ATTACHMENT_FILENAME]
        return name or None

    @model_validator(mode="after")
    def _payload_within_limits(self) -> AttachmentIn:
        # `size` is client-supplied and was previously the only thing checked, so a client could declare 1 KB and send 500 MB.
        # What is stored is the decoded payload, so that is what is measured -- and `size` is then overwritten with the truth
        # rather than trusted.
        if len(self.b64) // 4 * 3 > MAX_ATTACHMENT_BYTES:
            # Cheap pre-check: refuse before allocating the decoded copy.
            raise ValueError("Attachment size exceeds 10 MB limit")
        try:
            raw = base64.b64decode(self.b64, validate=True)
        except Exception:
            raise ValueError("Invalid base64 string") from None
        if len(raw) > MAX_ATTACHMENT_BYTES:
            raise ValueError("Attachment size exceeds 10 MB limit")
        self.size = len(raw)
        return self


def _attachments_within_limits(atts: list[AttachmentIn]) -> list[AttachmentIn]:
    """Bound a message's attachment set, not just each attachment on its own."""
    if len(atts) > MAX_ATTACHMENTS_PER_MESSAGE:
        raise ValueError(f"At most {MAX_ATTACHMENTS_PER_MESSAGE} attachments per message")
    # Every `size` was replaced with the decoded length by the item validator.
    if sum(a.size or 0 for a in atts) > MAX_ATTACHMENT_TOTAL_BYTES:
        raise ValueError("Attachments exceed the 20 MB total limit")
    return atts


class SendMessage(BaseModel):
    content: str
    enable_agent: bool = True
    turn_index: int | None = None
    attachments: list[AttachmentIn] = []
    speaker_member_id: str | None = None

    _check_attachments = field_validator("attachments")(_attachments_within_limits)


class EditMessage(BaseModel):
    content: str
    enable_agent: bool = True
    attachments: list[AttachmentIn] = []
    speaker_member_id: str | None = None

    _check_attachments = field_validator("attachments")(_attachments_within_limits)


class RegenerateMsg(BaseModel):
    enable_agent: bool = True
    # Shared with `/continue`, which is the one route here that starts a *new* exchange and so may pin its speaker.
    # `/regenerate` and `/super_regenerate` ignore it: they replace an existing assistant row, whose speaker is already recorded
    # on it.
    speaker_member_id: str | None = None
    # `/regenerate` only: run the turn's agentic fragments anew instead of reusing what they handed over.
    look_up_again: bool = False


# No `speaker_member_id`: a magic rewrite always re-writes an existing assistant row, so the speaker is the one on that row and
# a client override could only disagree with history.
class MagicRewriteMsg(BaseModel):
    direction: str


class ProseRewriteSelection(BaseModel):
    # A code-point offset into the saved content and the text found there; a stale selection no longer matches.
    start: int = Field(ge=0)
    text: str = Field(min_length=1)


class ProseRewriteMsg(BaseModel):
    selection: ProseRewriteSelection | None = None


class AutocompleteInput(BaseModel):
    draft: str


# The Auditor's edit instruction for a phrase group's matches; empty keeps the default banned-phrase rule.
PHRASE_INSTRUCTION_CHARS = 500
PhraseInstruction = Annotated[str, StringConstraints(strip_whitespace=True, max_length=PHRASE_INSTRUCTION_CHARS)]
# The group's matches in one reply, all variants together, from which they count as slop; 1 flags every match.
MAX_PHRASE_OCCURRENCES = 99
PhraseOccurrences = Annotated[int, Field(ge=1, le=MAX_PHRASE_OCCURRENCES)]


class PhraseGroupCreate(BaseModel):
    variants: list[str] = []
    kind: str = "literal"
    pattern: str = ""
    instruction: PhraseInstruction = ""
    min_occurrences: PhraseOccurrences = 1


class PhraseGroupUpdate(BaseModel):
    variants: list[str] = []
    kind: str = "literal"
    pattern: str = ""
    instruction: PhraseInstruction = ""
    min_occurrences: PhraseOccurrences = 1


class SlopSuggestionAccept(BaseModel):
    pattern: str
    instruction: PhraseInstruction = ""
    min_occurrences: PhraseOccurrences = 1


# Keep avatar blobs bounded before they reach SQLite.
MAX_PERSONA_AVATAR_BYTES = 2 * 1024 * 1024


def _validate_persona_avatar_b64(v: str | None) -> str | None:
    if v is None:
        return v
    try:
        raw = base64.b64decode(v, validate=True)
    except Exception:
        raise ValueError("Invalid base64 string") from None
    if len(raw) > MAX_PERSONA_AVATAR_BYTES:
        raise ValueError("Avatar exceeds 2 MB limit")
    return v


class UserPersonaCreate(BaseModel):
    name: str
    description: str = ""
    avatar_color: str | None = None
    avatar_b64: str | None = None
    avatar_mime: str | None = None

    @field_validator("avatar_b64")
    @classmethod
    def validate_avatar_b64(cls, v: str | None) -> str | None:
        return _validate_persona_avatar_b64(v)


class UserPersonaUpdate(BaseModel):
    name: str | None = None
    description: str | None = None
    avatar_color: str | None = None
    avatar_b64: str | None = None
    avatar_mime: str | None = None

    @field_validator("avatar_b64")
    @classmethod
    def validate_avatar_b64(cls, v: str | None) -> str | None:
        return _validate_persona_avatar_b64(v)


class ResetConfirm(BaseModel):
    confirm: bool


class CleanupRequest(BaseModel):
    """Age-based data cleanup. ``days=0`` means "everything, regardless of age"."""

    artifacts: bool = False
    logs: bool = False
    days: int = Field(default=0, ge=0)


class ImportUrlRequest(BaseModel):
    source: str
    full_path: str
    # The card detail a browser-searched source's page fetched; the server cannot reach that API.
    detail: dict[str, Any] | None = None


class AccessPasswordUpdate(BaseModel):
    password: str = Field(max_length=1000)


class CardSourceLoginRequest(BaseModel):
    """A card site's sign-in form; the password goes to the site once and is never stored."""

    username: str = Field(min_length=1, max_length=200)
    password: str = Field(min_length=1, max_length=500)


class CardGeneratorRunRequest(BaseModel):
    """Options for one unsaved character card draft."""

    idea: str = ""
    # A reference image the Agent model sees; the idea may be left empty when one is attached.
    image: AttachmentIn | None = None
    reasoning: bool = False
    # ``deep`` researches the library before drafting and always thinks.
    tailoring: Literal["off", "summary", "deep"] = "off"

    @field_validator("idea")
    @classmethod
    def strip_idea(cls, value: str) -> str:
        return value.strip()

    @model_validator(mode="after")
    def idea_or_image(self) -> CardGeneratorRunRequest:
        if not self.idea and self.image is None:
            raise ValueError("Describe a character idea or attach an image first")
        if self.image is not None and not self.image.mime.startswith("image/"):
            raise ValueError("The reference must be an image")
        return self


class AutoTagRunRequest(BaseModel):
    """Options for one auto-tagging run."""

    reasoning: bool = False
    force: bool = False
    lane: Literal["agent", "judge"] = "agent"


class LibraryTagVocabulary(BaseModel):
    """The curated tag vocabulary submitted by the Manager panel."""

    vocabulary: list[str] = Field(default_factory=list)
    base_revision: str


class DuplicateDismissRequest(BaseModel):
    """Pairs to hide from, or restore to, duplicate-scan results."""

    pairs: list[tuple[str, str]] = Field(min_length=1, max_length=512)

    @field_validator("pairs")
    @classmethod
    def validate_pairs(cls, pairs: list[tuple[str, str]]) -> list[tuple[str, str]]:
        if any(not a or not b or a == b for a, b in pairs):
            raise ValueError("Each pair must name two different cards")
        return pairs


class DuplicateResolveRequest(BaseModel):
    """Delete one duplicate, optionally relinking its conversations first."""

    keep_id: str = Field(min_length=1)
    remove_id: str = Field(min_length=1)
    relink: bool = False

    @model_validator(mode="after")
    def validate_distinct_cards(self):
        if self.keep_id == self.remove_id:
            raise ValueError("Keep and remove must name different cards")
        return self


class DuplicateResolveGroupRequest(BaseModel):
    """Keep one card from a duplicate cluster and delete every other member."""

    keep_id: str = Field(min_length=1)
    remove_ids: list[str] = Field(min_length=1, max_length=64)
    relink: bool = False

    @model_validator(mode="after")
    def validate_distinct_cards(self):
        removals = list(dict.fromkeys(self.remove_ids))
        if any(not card_id for card_id in removals):
            raise ValueError("Every removal must name a card")
        if self.keep_id in removals:
            raise ValueError("The keeper cannot also be removed")
        self.remove_ids = removals
        return self


BackupPart = Literal["setup", "fragments", "phrase_bank", "global_lorebooks"]


class PresetExportRequest(BaseModel):
    domains: list[str]
    # Profile id -> the parts to save for it. Without it, every profile takes the parts its domains name.
    profiles: dict[str, list[BackupPart]] | None = None
    strip_keys: bool = True
    label: str = ""


class BackupProfileChoice(BaseModel):
    """Where one of a file's profiles lands, and which of its parts are taken."""

    target: Literal["same", "new"]
    parts: list[BackupPart]


class BackupApplyRequest(BaseModel):
    # File profile id -> its choice. A profile left out takes every part, onto the same profile when that id exists.
    profiles: dict[str, BackupProfileChoice] = Field(default_factory=dict)


class AssistantViewContext(BaseModel):
    """The view an assistant request was sent from. The server checks each id and how they relate."""

    model_config = ConfigDict(extra="forbid")

    mode: Literal["chat", "document", "library"]
    conversation_id: str | None = Field(default=None, min_length=1, max_length=64)
    character_id: str | None = Field(default=None, min_length=1, max_length=64)
    document_id: str | None = Field(default=None, min_length=1, max_length=64)
    # The lorebook drawer's open world and selected entry, over whichever view is behind it.
    world_id: str | None = Field(default=None, min_length=1, max_length=64)
    entry_id: int | None = Field(default=None, ge=1)

    @model_validator(mode="after")
    def entry_needs_its_world(self) -> AssistantViewContext:
        if self.entry_id is not None and self.world_id is None:
            raise ValueError("A lore entry is named with its world")
        return self


class AssistantSelection(BaseModel):
    """The text selected in the view at Send: in the document, or in the chat message *message_id* names."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_SELECTION_CHARS)
    message_id: int | None = Field(default=None, ge=1)


class AssistantRunRequest(BaseModel):
    """One assistant request: the user's words, the conversation they extend, and the view captured at Send."""

    model_config = ConfigDict(extra="forbid")

    text: str = Field(min_length=1, max_length=MAX_ITEM_CHARS)
    context: AssistantViewContext
    selection: AssistantSelection | None = None
    # The browser's own name for its conversation. The server holds that conversation's messages; the browser sends none.
    session: str = Field(min_length=1, max_length=64)
    # The agentic fragment the user works with in this conversation, in place of the assistant.
    fragment_id: str | None = Field(default=None, min_length=1, max_length=200)
    # The browser's name for this request. With ``edit`` it names a request already sent: the conversation goes back to
    # where that one began, and this text takes its place.
    request_id: str | None = Field(default=None, min_length=1, max_length=64)
    edit: bool = False
    # The proposals earlier requests made that the user's card still holds pending: the request is told of them, and a further
    # edit or delete of the same thing replaces one. Ids only; the texts are the server's.
    pending: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(default_factory=list, max_length=32)

    @field_validator("text")
    @classmethod
    def _not_blank(cls, value: str) -> str:
        if not value.strip():
            raise ValueError("A request needs some text")
        return value

    @model_validator(mode="after")
    def edit_names_its_request(self) -> AssistantRunRequest:
        if self.edit and self.request_id is None:
            raise ValueError("An edit names the request it replaces")
        return self


class AssistantForgetRequest(BaseModel):
    """A conversation the browser cleared, by the session id it made for it."""

    model_config = ConfigDict(extra="forbid")

    session: str = Field(min_length=1, max_length=64)


class AssistantApplyRequest(BaseModel):
    """Apply names server-held proposals and nothing else: their targets and texts are the server's, never the client's."""

    model_config = ConfigDict(extra="forbid")

    # As many as the server holds at once.
    proposal_ids: list[Annotated[str, Field(min_length=1, max_length=64)]] = Field(min_length=1, max_length=32)


class AssistantReviseRequest(BaseModel):
    """The user's own text for one pending edit, which Apply then writes in place of the proposed one."""

    model_config = ConfigDict(extra="forbid")

    proposal_id: str = Field(min_length=1, max_length=64)
    text: str = Field(max_length=200_000)
