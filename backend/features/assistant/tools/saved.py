"""The proposals of agentic runs: kept in the database with their run, and decided on by the user at any later time."""

from __future__ import annotations

import asyncio
import math
from collections.abc import Sequence
from typing import Any, Literal, cast

from ....database import decide_agentic_proposal, get_agentic_proposal, revise_agentic_proposal
from ....database.models import AgenticProposalRow
from .host import AssistantHost
from .proposals import (
    FIELD_LABELS,
    Proposal,
    ProposalAction,
    ProposalKind,
    ProposalStore,
    apply_verdict,
    pending_note,
    proposal_lines,
    revision_problem,
    undo_verdict,
)

Decision = Literal["apply", "undo", "reject"]
# How many of the latest rejected changes a run is told of.
_REJECTED_SHOWN = 5
# One decision at a time, so that two clicks on a card write once.
_deciding = asyncio.Lock()


def _proposal(row: AgenticProposalRow) -> Proposal:
    return Proposal(
        row["id"],
        cast(ProposalKind, row["kind"]),
        row["target"],
        row["label"],
        row["field"],
        row["before"],
        row["after"],
        expires=math.inf,
        action=cast(ProposalAction, row["action"]),
        options=row["options"],
        result={"verdict": "applied"} if row["status"] == "applied" else None,
    )


def _change(proposal: Proposal) -> tuple[object, ...]:
    return proposal.target, proposal.action, proposal.name, proposal.after, proposal.options


class RunProposals:
    """What a run may change: the pending proposals of *rows*, which its tools build on, and the changes it makes to them."""

    def __init__(self, rows: Sequence[AgenticProposalRow] = ()) -> None:
        self.held = [_proposal(row) for row in rows if row["status"] == "pending"]
        self._rejected = [_proposal(row) for row in rows if row["status"] == "rejected"]
        self.store = ProposalStore(self.held)

    def note(self) -> str:
        """What its request says of them."""
        rejected = self._rejected[-_REJECTED_SHOWN:]
        refused = (
            f"[The user rejected these changes. Do not propose them again.]\n{proposal_lines(rejected)}" if rejected else ""
        )
        return "\n\n".join(filter(None, (pending_note(self.held), refused)))

    def made(self) -> list[Proposal]:
        """What the run proposed, without what the user has already rejected word for word."""
        known, refused = {proposal.id for proposal in self.held}, [_change(proposal) for proposal in self._rejected]
        return [proposal for proposal in self.store if proposal.id not in known and _change(proposal) not in refused]


def proposal_card(row: AgenticProposalRow) -> dict[str, Any]:
    """The proposal as the browser shows it."""
    shown = ("id", "message_id", "run_id", "fragment_label", "kind", "action", "label", "before", "after", "status")
    # The user's own text can replace a text, where a list is edited item by item and a delete has none.
    editable = row["action"] == "edit" and isinstance(row["after"], str)
    removes = str(row["options"].get("content") or "")
    return {
        **{key: row[key] for key in shown},
        "field_label": FIELD_LABELS[row["field"]],
        "editable": editable,
        "removes": removes,
    }


_GONE = "This proposal no longer exists."
_STALE = "That text has changed since this was proposed, so nothing was applied."


async def _answer(proposal_id: str, verdict: dict[str, Any]) -> dict[str, Any]:
    row = await get_agentic_proposal(proposal_id)
    return {**verdict, "proposal": proposal_card(row) if row else None}


async def decide_saved_proposal(proposal_id: str, decision: Decision, host: AssistantHost) -> dict[str, Any]:
    """Apply, undo or reject the proposal and record it; the verdict as the panel's Apply and Undo give it, with the card as it
    then stands. A change that could not be made leaves the proposal as it was."""
    async with _deciding:
        row = await get_agentic_proposal(proposal_id)
        if row is None:
            return await _answer(proposal_id, {"verdict": "missing", "message": _GONE})
        if row["status"] != ("applied" if decision == "undo" else "pending"):
            return await _answer(proposal_id, {"verdict": "refused", "message": f"This proposal is already {row['status']}."})
        proposal = _proposal(row)
        if decision == "reject":
            verdict: dict[str, Any] = {"verdict": "rejected", "resources": []}
        else:
            verdict = await (apply_verdict if decision == "apply" else undo_verdict)(proposal, host)
            if decision == "apply" and verdict["verdict"] == "stale":
                verdict["message"] = _STALE
        status = {"applied": "applied", "undone": "pending", "rejected": "rejected"}.get(verdict["verdict"])
        if status:
            await decide_agentic_proposal(proposal_id, status)
        return await _answer(proposal_id, verdict)


async def revise_saved_proposal(proposal_id: str, text: str, host: AssistantHost) -> dict[str, Any]:
    """Make *text*, the user's own, what the pending proposal writes."""
    async with _deciding:
        row = await get_agentic_proposal(proposal_id)
        if row is None:
            return await _answer(proposal_id, {"verdict": "missing", "message": _GONE})
        if row["status"] != "pending":
            return await _answer(proposal_id, {"verdict": "refused", "message": f"This proposal is already {row['status']}."})
        if problem := await revision_problem(_proposal(row), text, host):
            return await _answer(proposal_id, {"verdict": "refused", "message": problem})
        await revise_agentic_proposal(proposal_id, text)
        return await _answer(proposal_id, {"verdict": "revised"})
