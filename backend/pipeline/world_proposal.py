"""Run the Dynamic Worlds proposal stage for a turn."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator, Mapping, Sequence
from typing import Any

from .. import database as db
from ..core import ChatMessage
from ..core.settings import Settings
from ..database.models import WorldRow
from ..features.lorebook import dynamic_enabled, split_by_world
from ..inference import (
    CachedBase,
    KVCacheTracker,
    agent_lane_from_settings,
    client_from_settings,
    lane_template_thinking,
    separate_agent_lane_configured,
)
from ..prompting import pass_reasoning
from ..prompting.tool_catalog import enabled_schemas
from ..workflows.toolkit import build_offturn_prefix
from .context import conversation_turn_macros
from .events import CoreTurnEvent
from .failures import STAGE_AFTER_REPLY, step_failure_warning
from .passes.world_change import world_change_step
from .state import PipelineConfig, TurnState, WorldProposalTurn
from .timing import latency_event, timed_events

logger = logging.getLogger(__name__)


async def _load_targets(world_ids: Sequence[str], conversation_id: str) -> tuple[list[WorldRow], list[Mapping[str, Any]]]:
    """Re-read every target World and pool their rows, in the given order.

    The turn-level tool blob was fixed when generation began, but the user's opt-in is authoritative at the moment this optional
    call would run. A cross-tab disable (of the World, or of its Dynamic Worlds switch) during a long writer/editor pass must
    drop that World even though the schema remains harmlessly present in the blob.
    """
    worlds: list[WorldRow] = []
    entries: list[Mapping[str, Any]] = []
    active_ids = await db.get_effective_world_ids(conversation_id)
    for world_id in world_ids:
        world = await db.get_world(world_id)
        if world is None or world_id not in active_ids or not dynamic_enabled(world):
            continue
        worlds.append(world)
        entries.extend(await db.get_lorebook_entries(world_id))
    return worlds, entries


async def world_proposal_stage(
    cfg: PipelineConfig,
    state: TurnState,
    *,
    settings: Settings,
    turn: WorldProposalTurn,
    kv_tracker: KVCacheTracker | None = None,
) -> AsyncIterator[CoreTurnEvent]:
    """Run World proposals into state with Editor-labelled reasoning and Inspector calls.

    Failures leave world_proposals empty and report a ``warning``; this post-reply step must not fail the turn.
    """
    try:
        worlds, entries = await _load_targets(turn.world_ids, turn.conversation_id)
    except Exception as exc:
        logger.exception("World-change stage could not load worlds %s; proposing nothing", list(turn.world_ids))
        yield step_failure_warning(exc, "world_changes", stage=STAGE_AFTER_REPLY)
        return
    if not worlds:
        return

    writer_request: list[ChatMessage] = state.writer_request or [{"role": "user", "content": state.user_message}]
    # The steered paths hand the writer an OOC instruction; the step must judge what the user actually said instead (see
    # build_world_change_prompt). Compared against ``state.user_message`` -- always the writer's *text* input -- rather than
    # the Writer request, whose messages carry the layout's blocks and any attachments.
    steered = state.user_message.strip() != turn.user_message.strip()

    result = None
    # A skipped proposal proposes nothing.
    with cfg.agent_lane.client.abort_token.skippable("world_changes") as scope:
        yield {"event": "step_start", "data": {"step": "world_changes"}}
        async for ev in timed_events(
            world_change_step(
                cfg.agent_lane.client,
                cfg.agent_lane.base,
                settings=settings,
                entries=entries,
                worlds=worlds,
                reply_text=state.resp_text,
                writer_request=writer_request,
                original_user_message=turn.user_message if steered else "",
                exchange_text=f"{turn.user_message}\n{state.resp_text}",
                kv_tracker=kv_tracker,
                reasoning_on=cfg.editor_reasoning_on,
                reasoning_prefill=cfg.editor_reasoning_prefill,
            ),
            state.latency_breakdown,
            "lorebook",
            "Update",
            interrupted=scope.interruption,
        ):
            if ev["type"] == "reasoning":
                yield {"event": "reasoning", "data": {"pass": "editor", "delta": state.add_reasoning("editor", ev)}}
            elif ev["type"] == "failure":
                yield step_failure_warning(ev["error"], "world_changes", stage=STAGE_AFTER_REPLY)
            elif ev["type"] == "done":
                result = ev["result"]

    yield latency_event(state)
    if result is None:
        return
    if result.calls:
        state.calls.extend(result.calls)
    if result.is_empty:
        return

    # One changeset per World touched: each carries its own World's revision, so
    # a concurrent edit to one World cannot stale a proposal about another.
    by_world = {str(w["id"]): w for w in worlds}
    state.world_proposals = [
        {
            "world_id": world_id,
            "base_revision": int(by_world[world_id]["content_revision"]),
            "summary": result.summary,
            "operations": operations,
            "source_conversation_id": turn.conversation_id,
            "source_character_label": turn.character_label,
            "source_conversation_label": turn.conversation_label,
        }
        for world_id, operations in split_by_world(result.operations).items()
        if world_id in by_world
    ]


async def reevaluate_changeset(changeset: Mapping[str, Any]):
    """Re-run a stale World proposal against current data."""
    changeset_id = int(changeset["id"])
    asst_id = changeset.get("source_assistant_message_id")
    user_id = changeset.get("source_user_message_id")
    if asst_id is None:
        raise db.OverlayStateConflict("cannot re-evaluate: the source assistant message is gone")
    assistant_msg = await db.get_message_by_id(int(asst_id))
    user_msg = await db.get_message_by_id(int(user_id)) if user_id is not None else None
    if assistant_msg is None or user_msg is None:
        raise db.OverlayStateConflict("cannot re-evaluate: the source exchange is gone")

    world_id = changeset["world_id"]
    world = await db.get_world(world_id)
    if world is None:
        raise db.OverlayStateConflict(f"cannot re-evaluate: world {world_id} is gone")
    entries = await db.get_lorebook_entries(world_id)

    settings = await db.get_settings()
    conversation_id = assistant_msg["conversation_id"]
    conv = await db.get_conversation(conversation_id)
    if conv is None:
        raise db.OverlayStateConflict("cannot re-evaluate: the source conversation is gone")
    # History up to (but not including) the source exchange: the exchange itself
    # is the step's trailing, exactly as it is during a live turn.
    parent_id = user_msg.get("parent_id")
    history = await db.get_path_to_leaf(conversation_id, parent_id) if parent_id is not None else []
    prefix = await build_offturn_prefix(conversation_id, history, settings)
    if not prefix:
        raise db.OverlayStateConflict("cannot re-evaluate: the Agent context is unavailable")

    # Same substitutions the turn made, so the replayed exchange resolves the way it did when it was written: a group's
    # {{char}} is the scene title (read live, so a rename follows) and {{cast}} is its roster.
    macros = await conversation_turn_macros(conv, settings)
    client = client_from_settings(settings)
    agent_client, model = agent_lane_from_settings(settings, writer_client=client)
    base = CachedBase(
        prefix=tuple(prefix),
        # The stored toggles plus this step's own tool. Deliberately *not* a reconstruction of the turn's shared blob: that one
        # carries per-turn schema overrides (`direct_scene` widened by the interactive fragments, `give_feedback`) and
        # transiently-enabled tools, so reproducing it means duplicating `prepare_turn`'s assembly with nothing pinning the copy
        # -- and a copy that is almost right buys exactly as little as this does. So a re-evaluation re-ingests the prefix rather
        # than riding the conversation's warm cache. It is a rare, explicitly requested action that already spends a generation;
        # the *turn* stage is the one that had to be free, and it is (it reuses the blob it was built into).
        tools=tuple(enabled_schemas({**(settings.get("enabled_tools") or {}), "propose_world_changes": True})),
        model=model,
        resolve_trailing=macros.resolve_prompt_messages,
        template_thinking=lane_template_thinking(
            settings.get("reasoning_enabled_passes") or {},
            lane="agent",
            separate_agent_lane=separate_agent_lane_configured(settings),
        ),
    )

    editor = pass_reasoning(settings, "editor", macros)
    result = None
    async for ev in world_change_step(
        agent_client,
        base,
        settings=settings,
        entries=entries,
        worlds=[world],
        reply_text=assistant_msg["content"],
        writer_request=[{"role": "user", "content": user_msg["content"]}],
        exchange_text=f"{user_msg['content']}\n{assistant_msg['content']}",
        reasoning_on=editor.on,
        reasoning_prefill=editor.prefill,
    ):
        if ev["type"] == "done":
            result = ev["result"]

    if result is None or result.failed:
        raise db.OverlayStateConflict("re-evaluation did not produce a valid decision; the original proposal remains open")
    operations = split_by_world(result.operations).get(str(world_id), []) if not result.is_empty else []
    # No operations means nothing left to propose against the World as it now stands: a valid answer, and a `None` replacement
    # still retires the original rather than leaving it in the queue. Both writes land in one transaction.
    replacement: dict[str, Any] | None = None
    if operations:
        replacement = {
            "world_id": world_id,
            "base_revision": int(world["content_revision"]),
            "summary": result.summary,
            "operations": operations,
            "source_user_message_id": int(user_msg["id"]),
            "source_assistant_message_id": int(assistant_msg["id"]),
            "source_conversation_id": conversation_id,
            "source_character_label": changeset.get("source_character_label", ""),
            "source_conversation_label": changeset.get("source_conversation_label", ""),
            "origin": "re_evaluate",
        }
    return await db.supersede_world_changeset(changeset_id, replacement)
