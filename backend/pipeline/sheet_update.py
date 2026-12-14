"""Stage scene-local sheet updates after a group exchange."""

from __future__ import annotations

import logging
from collections.abc import AsyncIterator

from .. import database as db
from ..core.settings import Settings
from ..features.cards import SHEET_TOOL_NAME, SheetUpdateUnavailable, build_exchange_transcript, propose_sheet_update
from ..prompting import PassReasoning
from .events import CoreTurnEvent
from .failures import STAGE_AFTER_REPLY, step_failure_warning
from .state import PipelineConfig, SheetUpdateTurn, TurnState

logger = logging.getLogger(__name__)


def _exchange_transcript(turn: SheetUpdateTurn, state: TurnState, speaker_name: str) -> str:
    """The exchange as one block: the user's message, the persisted replies, this draft."""
    lines: list[tuple[str, str]] = []
    if turn.user_message.strip():
        lines.append(("User", turn.user_message))
    lines.extend(turn.lines)
    if state.resp_text.strip():
        lines.append((speaker_name or "Speaker", state.resp_text))
    return build_exchange_transcript(lines)


async def sheet_update_stage(
    cfg: PipelineConfig, state: TurnState, *, settings: Settings, turn: SheetUpdateTurn
) -> AsyncIterator[CoreTurnEvent]:
    """Propose and stage sheet updates for the members this exchange touched.

    A failure that costs proposals reports a ``warning`` and never fails the exchange.
    """
    try:
        conv = await db.get_conversation(turn.conversation_id)
        # Re-resolved here rather than read off the turn: the sheet a proposal is derived from is also the value its apply
        # re-checks, so it has to be the member's sheet as it stands *now* -- after the exchange's own latency, and after any
        # hand edit made while the exchange was generating.
        cast = await db.resolve_cast(conv) if conv else None
    except Exception as exc:
        logger.exception("Sheet-update stage could not resolve the cast for %s; proposing nothing", turn.conversation_id)
        yield step_failure_warning(exc, "sheet_updates", stage=STAGE_AFTER_REPLY)
        return
    if cast is None or not cast.grouped:
        return
    by_id = {member.member_id: member for member in cast.members}
    # ``dict.fromkeys`` and not ``set``: a member that spoke twice this exchange is
    # one target, and the order the driver sent is the order the exchange ran in.
    targets = [by_id[mid] for mid in dict.fromkeys(turn.member_ids) if mid in by_id]
    if not targets:
        return
    try:
        pending = await db.get_pending_sheet_proposals(turn.conversation_id)
    except Exception:
        # A queue that cannot be read costs the carry-forward, not the exchange: the pass falls back to staging against the
        # stored sheet, which is what it did before the two were chained.
        logger.exception("Could not read pending sheet proposals for %s; staging without carry-forward", turn.conversation_id)
        pending = {}

    transcript = _exchange_transcript(turn, state, turn.speaker_name)
    if not transcript.strip():
        return

    # A standalone two-message call on the agent lane's client, *not* an extension of its cached base -- the same posture the
    # public-profile drafter takes. A per-member call carrying the whole scene prefix would bill the cast's context once per
    # touched member for a question that only needs one sheet and one exchange.
    # One skippable step: a Skip ends it, and the members already finished still stage.
    with cfg.agent_lane.client.abort_token.skippable("sheet_updates"):
        yield {"event": "step_start", "data": {"step": "sheet_updates"}}
        client, model = cfg.agent_lane.client, cfg.agent_lane.base.model
        staged: list[dict] = []
        for member in targets:
            if client.is_cut:
                break
            # The sheet this exchange reasons *from*: the member's undecided proposal when it still applies, otherwise what the
            # member actually reads today. Only a proposal whose base still matches is carried -- a mismatch means the user edited
            # the sheet by hand since, and their text wins.
            prior = pending.get(member.member_id)
            carried = (
                str(prior["proposed_sheet"])
                if prior is not None and str(prior["base_sheet"]) == member.private_sheet
                else member.private_sheet
            )
            # A member with no sheet at all has nothing to carry forward, and a proposal built from "" would be the model inventing
            # a character rather than recording a change to one.
            if not carried.strip():
                continue
            try:
                update = await propose_sheet_update(
                    client,
                    model,
                    member_name=member.name,
                    sheet=carried,
                    transcript=transcript,
                    settings=settings,
                    reasoning=PassReasoning(cfg.editor_reasoning_on, cfg.editor_reasoning_prefill),
                )
            except SheetUpdateUnavailable as exc:
                logger.info("Sheet update for %s produced nothing usable: %s", member.name, exc)
                continue
            except Exception as exc:
                if client.is_cut:
                    break
                logger.exception(
                    "Sheet update call failed for member %s; the rest of the exchange is unaffected", member.member_id
                )
                yield step_failure_warning(exc, "sheet_updates", stage=STAGE_AFTER_REPLY)
                continue
            # A stop or skip cut this call short; the members already finished still stage.
            if client.is_cut:
                break
            # On state.calls for the same reason the world stage puts its call there: the pass bills one request per touched member,
            # and a billed call the inspector and the turn log never show is a cost with no record.
            state.calls.append(
                {
                    "name": SHEET_TOOL_NAME,
                    "arguments": {
                        "member": member.name,
                        "changed": update is not None,
                        **({"summary": update["summary"]} if update else {}),
                    },
                }
            )
            if update is None:
                continue
            staged.append(
                {
                    "conversation_id": turn.conversation_id,
                    "member_id": member.member_id,
                    "exchange_id": turn.exchange_id,
                    # The member's *stored* sheet, not the text the call reasoned from: this is the value the apply re-checks
                    # against, and by review time the member may have been hand-edited, which is exactly the case this has to
                    # detect. When a pending proposal was carried forward the two differ, and it is this one -- the one an apply can
                    # actually match -- that has to be recorded.
                    "base_sheet": member.private_sheet,
                    "proposed_sheet": update["sheet"],
                    "summary": update["summary"],
                }
            )
    if not staged:
        return
    # Persisted here rather than at the ``_result`` boundary the world proposals ride: a sheet proposal names an *exchange*,
    # which is already known, so it has nothing to wait for the assistant row's id for.
    try:
        rows = await db.create_sheet_proposals(staged)
        logger.info("Staged %d sheet proposal(s) for exchange %s", len(rows), turn.exchange_id)
    except Exception as exc:
        logger.exception(
            "Failed to stage %d sheet proposal(s) for exchange %s; the reply is unaffected", len(staged), turn.exchange_id
        )
        yield step_failure_warning(exc, "sheet_updates", stage=STAGE_AFTER_REPLY)
