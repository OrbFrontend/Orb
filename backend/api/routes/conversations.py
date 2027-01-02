"""Handle conversation lifecycle and context routes."""

from __future__ import annotations

import logging
import uuid
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request

from ...core import resolve_inline, scrub_log
from ...database import (
    PROPOSAL_STATUSES,
    REVIEW_STATUSES,
    SheetProposalConflict,
    add_message,
    apply_sheet_proposal,
    configure_rolling_compression,
    convert_to_group,
    copy_message_path,
    copy_state_events,
    create_group_conversation,
    delete_group_family,
    fold_path_state,
    fork_conversation,
    get_active_path,
    get_agentic_runs,
    get_character_card,
    get_conversation,
    get_conversation_logs,
    get_director_logs_for_messages,
    get_director_state,
    get_effective_world_ids,
    get_group_members,
    get_messages,
    get_messages_decisions,
    get_rolling_compression,
    get_run_proposals,
    get_settings,
    get_sheet_proposals,
    get_state_events_for_messages,
    get_user_persona,
    get_world,
    group_family_ids,
    group_root_of,
    list_conversations,
    mark_orphaned_changesets_stale,
    reject_sheet_proposal,
    render_public_profile,
    reroll_conversation_macros,
    set_conversation_world,
    sibling_chat_titles,
    snapshot_state_to_message,
    sync_group_members,
    touch_conversation,
    update_conversation,
)
from ...database.models import AgenticProposalRow, AgenticRunRow, ConversationRow
from ...features.assistant.tools import proposal_card
from ...features.cards import draft_scene_profile
from ...features.chat_titles import name_chat, title_request
from ...features.summarization import stream_summary, summary_request
from ...inference import AbortToken, KVCacheTracker, agent_lane_from_settings, client_from_settings
from ...pipeline import (
    conversation_turn_macros,
    estimate_context_size,
    load_pipeline_context,
    offturn_config,
    remap_decision_anchors,
)
from ...prompting import pass_reasoning
from ...workflows.contracts import PublicEvent
from ..conversation_copy import checkpoint_conversation, checkpoint_title, continuation_title, copy_member_map
from ..conversation_start import start_solo_chat
from ..deletions import delete_chat
from ..deps import (
    CleanupStreamingResponse,
    deleting_resources,
    idle_chats_guard,
    profile_draft_failures,
    require_conversation,
    rows_response,
    skip_stream_step,
    sse_stream,
    stop_active_stream,
)
from ..schemas import (
    CheckpointRequest,
    CompressRequest,
    ConversationCreate,
    ConversationUpdate,
    ConversationWorldUpdate,
    GroupRosterUpdate,
    RollingCompressionUpdate,
    SceneProfileDraft,
    SceneProfileGenerateRequest,
    SkipStepRequest,
    SummarizeRequest,
)

logger = logging.getLogger(__name__)

# How many cast names one scene-profile drafting prompt carries, and how long a single name may be. The roster has no size
# ceiling, so this is a prompt-size guard rather than a roster limit -- and the drafter is told how many names it did not get
# instead of being left to assume the list is the whole cast.
SCENE_PROFILE_CAST_LIMIT = 16
_SCENE_PROFILE_NAME_CHARS = 64

router = APIRouter()


@router.get("/api/conversations")
async def api_list_conversations():
    return rows_response(await list_conversations())


@router.post("/api/conversations")
async def api_create_conversation(data: ConversationCreate):
    cid = str(uuid.uuid4())

    if data.kind == "group":
        if not data.members:
            raise HTTPException(status_code=400, detail="A group needs at least one member")
        member_specs = []
        for spec in data.members:
            payload = spec.model_dump()
            if spec.character_card_id:
                card = await get_character_card(spec.character_card_id)
                if not card:
                    raise HTTPException(status_code=404, detail=f"Character card not found: {spec.character_card_id}")
                if not payload.get("display_name"):
                    payload["display_name"] = card.get("name", "")
            member_specs.append(payload)
        try:
            return await create_group_conversation(
                cid,
                data.title,
                member_specs,
                scenario=data.character_scenario,
                post_history_instructions=data.post_history_instructions,
                turn_mode=data.group_turn_mode,
                max_speakers=data.group_max_speakers,
                context_mode=data.group_context_mode,
                greeting=resolve_inline(data.first_mes),
                greeting_speaker_key=data.opening_speaker_key,
            )
        except ValueError as exc:
            raise HTTPException(status_code=400, detail=str(exc)) from exc

    card = None
    if data.character_card_id:
        card = await get_character_card(data.character_card_id)
        if not card:
            raise HTTPException(status_code=404, detail="Character card not found")
    return await start_solo_chat(
        data.title,
        card,
        char_name=data.character_name,
        char_scenario=data.character_scenario,
        first_mes=data.first_mes,
        post_history_instructions=data.post_history_instructions,
    )


@router.get("/api/conversations/{cid}/members")
async def api_get_group_members(
    cid: str,
    include_inactive: bool = False,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    if conv.get("kind", "solo") != "group":
        raise HTTPException(status_code=409, detail="Conversation is not a group")
    return await get_group_members(cid, include_inactive=include_inactive)


@router.put("/api/conversations/{cid}/members")
async def api_sync_group_members(
    cid: str,
    data: GroupRosterUpdate,
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    if not data.members:
        raise HTTPException(status_code=400, detail="A group needs at least one active member")
    existing = {member["id"]: member for member in await get_group_members(cid, include_inactive=True)}
    member_specs: list[dict] = []
    for spec in data.members:
        payload = spec.model_dump()
        if spec.character_card_id:
            card = await get_character_card(spec.character_card_id)
            old = existing.get(spec.id or "")
            # A deleted card's stable dangling id is retained on its existing member so re-import can relink it. New/reassigned
            # missing ids are invalid roster input.
            missing_allowed = old is not None and old.get("character_card_id") == spec.character_card_id
            if card is None and not missing_allowed:
                raise HTTPException(status_code=404, detail=f"Character card not found: {spec.character_card_id}")
            if card and not payload.get("display_name"):
                payload["display_name"] = card.get("name", "")
        member_specs.append(payload)
    try:
        return await sync_group_members(cid, member_specs)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc


async def _scene_cast_names(cid: str, data: SceneProfileGenerateRequest) -> tuple[list[str], int]:
    """Return other cast names and the omitted count for a drafting prompt.

    Strip and cap client names while preserving order and duplicates. When omitted,
    use the stored roster minus the target card; unrostered targets retain all rows.
    """
    if "cast_names" in data.model_fields_set:
        supplied = data.cast_names
    else:
        supplied = [
            str(member["display_name"])
            for member in await get_group_members(cid)
            if member.get("character_card_id") != data.character_card_id
        ]
    names = [clean[:_SCENE_PROFILE_NAME_CHARS] for name in supplied if (clean := name.strip())]
    return names[:SCENE_PROFILE_CAST_LIMIT], max(0, len(names) - SCENE_PROFILE_CAST_LIMIT)


@router.post("/api/conversations/{cid}/members/scene-profile/generate")
async def api_generate_scene_profile(
    cid: str,
    data: SceneProfileGenerateRequest,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
) -> SceneProfileDraft:
    """Draft and store a scene-local public profile."""
    if conv.get("kind", "solo") != "group":
        raise HTTPException(status_code=409, detail="Conversation is not a group")
    if not data.character_card_id:
        raise HTTPException(status_code=400, detail="A narrator has no card to draft a scene profile from")
    card = await get_character_card(data.character_card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Character card not found")
    cast_names, omitted = await _scene_cast_names(cid, data)
    orb = (card.get("extensions") or {}).get("orb")
    settings = await get_settings()
    client = client_from_settings(settings)
    agent_client, model = agent_lane_from_settings(settings, writer_client=client)
    with profile_draft_failures(f"Scene-profile generation in conversation {scrub_log(cid)!r}"):
        draft = await draft_scene_profile(
            agent_client,
            model or "",
            card,
            settings=settings,
            reasoning=pass_reasoning(settings, "director", await conversation_turn_macros(conv, settings)),
            display_name=data.display_name,
            cast_names=cast_names,
            # The premise is the server's, never the client's -- it is durable scene configuration, not modal state.
            premise=str(conv.get("character_scenario") or ""),
            card_profile=render_public_profile(orb.get("public_profile") if isinstance(orb, dict) else None),
            omitted_cast=omitted,
        )
    # Rendered through the same join a card-derived profile takes, so a drafted
    # override and a non-overridden member read identically in the prompt.
    return SceneProfileDraft(profile=render_public_profile(draft))


@router.get("/api/conversations/{cid}/sheet-proposals")
async def api_list_sheet_proposals(
    cid: str,
    status: str = "review",
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """List scene-sheet proposals for review."""
    if status == "all":
        statuses = None
    elif status == "review":
        statuses = REVIEW_STATUSES
    elif status in PROPOSAL_STATUSES:
        statuses = (status,)
    else:
        raise HTTPException(status_code=400, detail=f"Unknown proposal status: {status}")
    return await get_sheet_proposals(cid, statuses=statuses)


@router.post("/api/conversations/{cid}/sheet-proposals/{pid}/apply")
async def api_apply_sheet_proposal(
    cid: str,
    pid: int,
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """Write a staged sheet onto its member.

    409 on a proposal that is already decided, whose member has left the scene, or whose sheet has moved since it was derived.
    There is no force-apply and no rebase, for the reason the changeset apply gives: two edits that look unrelated can still
    contradict each other in meaning.
    """
    try:
        return await apply_sheet_proposal(pid, conversation_id=cid)
    except SheetProposalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/conversations/{cid}/sheet-proposals/{pid}/reject")
async def api_reject_sheet_proposal(
    cid: str,
    pid: int,
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    try:
        return await reject_sheet_proposal(pid, conversation_id=cid)
    except SheetProposalConflict as exc:
        raise HTTPException(status_code=409, detail=str(exc)) from exc


@router.post("/api/conversations/{cid}/convert-to-group")
async def api_convert_to_group(cid: str, _conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    try:
        member = await convert_to_group(cid)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return {"conversation": await get_conversation(cid), "member": member}


@router.post("/api/conversations/{cid}/group-conversation")
async def api_new_group_conversation(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    """Start a fresh, empty conversation with the same cast, in the same family.

    The group counterpart of "New conversation" on a character: same roster and scene configuration, no history, and one more
    entry under the group the sidebar already shows -- not a second group.
    """
    if conv.get("kind", "solo") != "group":
        raise HTTPException(status_code=409, detail="Conversation is not a group")
    new_cid = await fork_conversation(conv, conv.get("title") or "New scene")
    return await get_conversation(new_cid)


@router.delete("/api/conversations/{cid}/group")
async def api_delete_group(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    """Delete a whole group -- every conversation in the family, root included.

    ``cid`` may name any member; the family is resolved from its lineage, so the
    sidebar can pass whichever conversation it currently has open.
    """
    if conv.get("kind", "solo") != "group":
        raise HTTPException(status_code=409, detail="Conversation is not a group")
    root_id = group_root_of(conv)
    async with deleting_resources(await group_family_ids(root_id)):
        deleted = await delete_group_family(root_id)
    await mark_orphaned_changesets_stale()
    return {"ok": True, "deleted": deleted}


@router.get("/api/conversations/{cid}/worlds")
async def api_conversation_worlds(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    return {"world_ids": await get_effective_world_ids(cid)}


@router.put("/api/conversations/{cid}/worlds/{world_id}")
async def api_set_conversation_world(
    cid: str,
    world_id: str,
    data: ConversationWorldUpdate,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    if not await get_world(world_id):
        raise HTTPException(status_code=404, detail="World not found")
    await set_conversation_world(cid, world_id, data.enabled)
    return {"world_ids": await get_effective_world_ids(cid)}


@router.delete("/api/conversations/{cid}")
async def api_delete_conversation(cid: str):
    if not await delete_chat(cid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"ok": True}


@router.post("/api/conversations/{cid}/touch")
async def api_touch_conversation(cid: str):
    if not await touch_conversation(cid):
        raise HTTPException(status_code=404, detail="Conversation not found")
    return {"ok": True}


@router.post("/api/conversations/{cid}/reroll-macros")
async def api_reroll_macros(conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    """Roll every macro the conversation keeps fixed again: a new macro seed, and no stored mood picks. Refused while the
    conversation has work running, which would read or save the old picks."""
    with idle_chats_guard([conv]):
        await reroll_conversation_macros(conv["id"])
    return {"ok": True}


@router.put("/api/conversations/{cid}")
async def api_update_conversation(
    cid: str,
    data: ConversationUpdate,
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    update_data = data.model_dump(exclude_unset=True)
    # Migrated DBs carry no FK on the ALTER-added persona_lock_id column, so
    # the API is the only guard against locking to a nonexistent persona.
    if update_data.get("persona_lock_id") is not None and not await get_user_persona(update_data["persona_lock_id"]):
        raise HTTPException(status_code=400, detail="Persona not found")
    return await update_conversation(cid, update_data)


@router.get("/api/conversations/{cid}/rolling-compression")
async def api_rolling_compression(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    messages = await get_active_path(cid)
    recap = await get_rolling_compression(cid, messages)
    shown = {"covered": 0, "message_id": None, "summary": None} | {k: v for k, v in (recap or {}).items() if k != "source_hash"}
    return {"threshold": conv.get("compression_threshold"), "message_count": len(messages), **shown}


@router.put("/api/conversations/{cid}/rolling-compression")
async def api_configure_rolling_compression(
    cid: str,
    data: RollingCompressionUpdate,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    with idle_chats_guard([conv]):
        recap = None
        if data.summary is not None:
            if not data.summary:
                raise HTTPException(status_code=400, detail="The recap cannot be empty.")
            recap = await get_rolling_compression(cid, await get_active_path(cid))
            if not recap or recap["message_id"] != data.message_id or recap["summary"] != data.expected_summary:
                raise HTTPException(status_code=409, detail="This recap changed. Reopen Rolling Compression to review it.")
        await configure_rolling_compression(cid, data.threshold, recap, data.summary)
    return {"ok": True}


@router.post("/api/conversations/{cid}/summarize")
async def api_summarize_conversation(
    cid: str,
    data: SummarizeRequest,
    request: Request,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """Stream a narrative summary of the conversation history, excluding the last keep_count messages."""
    if data.keep_count not in (2, 4, 6, 8):
        raise HTTPException(status_code=400, detail="keep_count must be one of 2, 4, 6, 8")
    draft, revision = (data.draft or "").strip(), (data.revision or "").strip()
    if bool(draft) != bool(revision):
        raise HTTPException(status_code=400, detail="A revision needs both the draft and what to change")

    messages = await get_messages(cid, workflow_bytes=False)
    history_slice = messages[: max(0, len(messages) - data.keep_count)]

    if not history_slice:
        raise HTTPException(status_code=400, detail="Not enough messages to summarize")

    abort_token = AbortToken()
    ctx = await load_pipeline_context(cid, abort_token=abort_token)
    if ctx is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    # The turn that followed the summarized history built this prefix, tool blob and Writer lane, so the summary reads its
    # cached prefix and only the request is new. With Rolling Compression that prefix opens with the recap, which also keeps a
    # chat too long for the model's window summarizable.
    recap = await get_rolling_compression(cid, history_slice) if conv.get("compression_threshold") else None
    cfg = offturn_config(ctx, history_slice, recap=recap)
    lane = cfg.writer_lane
    request_messages = summary_request(
        data.custom_instructions,
        revision=(draft, revision) if draft else None,
        tool_notice=lane.sends_tool_schemas([{"role": "user", "content": ""}]),
    )

    async def _gen() -> AsyncIterator[PublicEvent]:
        async for delta in stream_summary(
            lane.client,
            lane.base,
            ctx.settings,
            request_messages,
            reasoning_on=cfg.writer_reasoning_on,
            reasoning_prefill=cfg.writer_reasoning_prefill,
            kv_tracker=KVCacheTracker(conversation_id=cid),
        ):
            yield {"event": "token", "data": delta}
        yield {"event": "done", "data": ""}

    return CleanupStreamingResponse(
        sse_stream(_gen(), request, abort_token=abort_token, cid=cid), media_type="text/event-stream"
    )


@router.post("/api/conversations/{cid}/title")
async def api_title_conversation(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    """Name the chat from its story so far and save the title."""
    messages = await get_messages(cid, workflow_bytes=False)
    if not any(m["content"].strip() for m in messages):
        raise HTTPException(status_code=400, detail="The chat has no messages to name it from")
    ctx = await load_pipeline_context(cid, abort_token=AbortToken())
    if ctx is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    # The next turn's prefix over the whole history, on the Agent lane with the Director's reasoning: the call warms the prefix
    # that turn's Director reads, and only its request is new.
    recap = await get_rolling_compression(cid, messages) if conv.get("compression_threshold") else None
    cfg = offturn_config(ctx, messages, recap=recap)
    lane = cfg.agent_lane
    try:
        title = await name_chat(
            lane.client,
            lane.base,
            ctx.settings,
            title_request(tool_notice=lane.sends_tool_schemas([{"role": "user", "content": ""}])),
            taken=[t for t in await sibling_chat_titles(conv) if t != conv["title"]],
            reasoning_on=cfg.director_reasoning_on,
            reasoning_prefill=cfg.director_reasoning_prefill,
            kv_tracker=KVCacheTracker(conversation_id=cid),
        )
    except Exception as exc:
        logger.warning("Chat title call failed for %s", scrub_log(cid), exc_info=True)
        raise HTTPException(status_code=502, detail=f"Title request failed: {exc}") from None
    if title is None:
        raise HTTPException(status_code=502, detail="The model gave no usable title; try again or type one")
    updated = await update_conversation(cid, {"title": title})
    return {"title": updated["title"] if updated else title}


@router.post("/api/conversations/{cid}/compress")
async def api_compress_conversation(
    cid: str,
    data: CompressRequest,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """Create a new conversation seeded with a summary, then re-append the last keep_count messages."""
    if data.keep_count not in (2, 4, 6, 8):
        raise HTTPException(status_code=400, detail="keep_count must be one of 2, 4, 6, 8")
    if not data.summary.strip():
        raise HTTPException(status_code=400, detail="summary must not be empty")

    messages = await get_active_path(cid)
    tail = messages[max(0, len(messages) - data.keep_count) :]
    summarized = messages[: len(messages) - len(tail)]

    new_cid = await fork_conversation(conv, continuation_title(conv))

    member_map = await copy_member_map(conv, cid, new_cid)

    summary_id, _ = await add_message(new_cid, "assistant", data.summary.strip(), 0, advance_leaf=True)
    # The state folded up to the kept tail rides the summary as `carried` entries; the tail's own changes are copied onto its
    # re-added messages below. Folding the whole path onto the summary instead would make regenerating the first kept reply
    # apply that reply's changes twice.
    await snapshot_state_to_message(new_cid, await fold_path_state(cid, [m["id"] for m in summarized]), summary_id)

    tail_map = await copy_message_path(cid, new_cid, tail, member_map, remap_decision_anchors, summary_id=summary_id)
    await copy_state_events(cid, new_cid, tail_map)

    return {"new_conversation_id": new_cid}


@router.post("/api/conversations/{cid}/checkpoint")
async def api_checkpoint_conversation(
    cid: str,
    data: CheckpointRequest,
    conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """Duplicate the conversation's active path into a new 'checkpoint'
    conversation. See :func:`~backend.api.conversation_copy.checkpoint_conversation` for
    exactly what is and isn't carried."""
    new_conv = await checkpoint_conversation(cid, checkpoint_title(conv, data.title))
    if new_conv is None:
        raise HTTPException(status_code=404, detail="Conversation not found")
    return new_conv


@router.post("/api/conversations/{cid}/stop")
async def api_stop_generation(cid: str, operation_id: str | None = None):
    """Stop the conversation's active stream and wait, bounded, for it to settle.

    ``settled`` means the stream has finished saving what it keeps and released the conversation, so a refetch now reads the
    final result. ``active: False`` means nothing was registered when this arrived, which a client whose own request is still in
    flight must not read as "stopped".
    """
    result = await stop_active_stream(cid, operation_id=operation_id)
    if result["active"]:
        logger.info(
            "Stop Generation requested for conversation %s — %s",
            scrub_log(cid),
            "settled" if result["settled"] else "still settling",
        )
    return {"ok": True, **result}


@router.post("/api/conversations/{cid}/skip")
async def api_skip_generation_step(cid: str, data: SkipStepRequest, operation_id: str | None = None):
    """Skip one step of the conversation's running turn: cut the call it is making, keep what finished, and go on.

    ``data.scope_id`` names the step as the turn's latest ``skippable`` event did. ``skipped: False`` means nothing was cut: the
    step had already ended, is not skippable yet, the turn is stopping, or *operation_id* names another stream. A stale id is
    never applied to a later step.
    """
    skipped = skip_stream_step(cid, data.scope_id, operation_id=operation_id)
    if skipped:
        logger.info("Skip requested for conversation %s, step %d", scrub_log(cid), data.scope_id)
    return {"ok": True, "skipped": skipped}


@router.get("/api/conversations/{cid}/context-size")
async def api_get_context_size(cid: str, conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    return await estimate_context_size(conv)


# Inspector --


@router.get("/api/conversations/{cid}/director")
async def api_get_director_state(cid: str, _conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    return await get_director_state(cid)


@router.get("/api/conversations/{cid}/logs")
async def api_get_logs(cid: str, _conv: ConversationRow = Depends(require_conversation)):  # noqa: B008
    return await get_conversation_logs(cid)


def _with_findings(
    report: Mapping[str, Any], runs: Mapping[str, AgenticRunRow], proposals: Mapping[str, Sequence[AgenticProposalRow]]
) -> dict[str, Any]:
    """A turn's lookups with what each found and did, from this machine's own record of its runs, as the turn's event had them."""
    if not report:
        return {}
    shown = []
    for run in report.get("runs") or []:
        kept = runs.get(run["run_id"])
        found = {"answer": kept["answer"] or "", "sources": kept["sources"], "trace": kept["trace"]} if kept else {}
        shown.append({**run, **found, "proposals": [proposal_card(row) for row in proposals.get(run["run_id"], [])]})
    return {**report, "runs": shown}


async def _director_log_payloads(cid: str, ids: Sequence[int]) -> dict[int, dict[str, Any]]:
    """Inspector data for the replies in *ids* that belong to *cid*, keyed by message id."""
    decisions = await get_messages_decisions(cid, ids)
    logs = await get_director_logs_for_messages(list(decisions))
    events = await get_state_events_for_messages(list(decisions))
    reports = {mid: log.get("agentic_report") or {} for mid, log in logs.items()}
    used = {run["run_id"] for report in reports.values() for run in report.get("runs") or []}
    runs, proposals = await get_agentic_runs(cid, used), await get_run_proposals(cid, used)
    out: dict[int, dict[str, Any]] = {}
    for mid, evaluations in decisions.items():
        log: Mapping[str, Any] = logs.get(mid) or {}
        report = log.get("state_report") or {}
        out[mid] = {
            "active_moods": log.get("active_moods_after", []),
            "mood_data_available": bool(log),
            "tool_calls": log.get("tool_calls", []),
            "injection_block": log.get("injection_block", ""),
            # None when it matches injection_block, or for turns logged before it was recorded.
            "injection_block_without_moods": log.get("injection_block_without_moods"),
            "agent_latency_ms": log.get("agent_latency_ms", 0),
            "latency_breakdown": log.get("latency_breakdown") or [],
            "models": log.get("models") or {},
            "reasoning_director": log.get("reasoning_director") or "",
            "reasoning_writer": log.get("reasoning_writer") or "",
            "reasoning_editor": log.get("reasoning_editor") or "",
            "feedback": log.get("feedback", {}) or {},
            # The reply's own state changes, from the history; what was refused, from the log.
            "state": {
                "changes": [dict(event) for event in events.get(mid, [])],
                "rejected": report.get("rejected") or [],
                "dropped": report.get("dropped") or [],
            },
            "decision_evaluations": evaluations,
            "agentic": _with_findings(reports.get(mid) or {}, runs, proposals),
        }
    return out


@router.get("/api/conversations/{cid}/messages/{msg_id}/director-log")
async def api_get_message_director_log(
    cid: str,
    msg_id: int,
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    payload = (await _director_log_payloads(cid, [msg_id])).get(msg_id)
    if payload is None:
        raise HTTPException(status_code=404, detail="Message not found")
    return payload


#: Enough for a render window plus a backfill step.
MAX_DIRECTOR_LOG_BATCH = 100


@router.get("/api/conversations/{cid}/director-logs")
async def api_get_director_logs(
    cid: str,
    ids: str = "",
    _conv: ConversationRow = Depends(require_conversation),  # noqa: B008
):
    """Inspector data for several replies, keyed by message id. Ids outside *cid* are left out."""
    try:
        wanted = list(dict.fromkeys(int(part) for part in ids.split(",") if part.strip()))
    except ValueError:
        raise HTTPException(status_code=422, detail="ids must be comma-separated integers") from None
    if len(wanted) > MAX_DIRECTOR_LOG_BATCH:
        raise HTTPException(status_code=422, detail=f"At most {MAX_DIRECTOR_LOG_BATCH} ids per request")
    return await _director_log_payloads(cid, wanted)
