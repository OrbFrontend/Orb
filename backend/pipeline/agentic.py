"""What an agentic fragment's run is asked, and which earlier run answers it already. Nothing here awaits or touches the database;
``lookups`` runs them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from dataclasses import replace
from typing import Any, NamedTuple

from ..analysis import validate_condition
from ..core import AgenticFragment, agentic_definition_errors, definition_digest
from .passes.judge import (
    AGENTIC_LATER_MACROS,
    AGENTIC_MACROS,
    TEXT_MACROS,
    DecisionSnapshot,
    macro_errors,
    render,
)

# {{new_messages}} on a fragment's first run.
_FIRST_NEW_MESSAGES = 10
_MEMORY = (
    "What you reported for earlier messages of this chat. The writer no longer has it: if it still matters now, look it up again and "
    "report it again."
)


def agentic_problems(row: Mapping[str, Any]) -> list[str]:
    """Why agentic *row* would not run, every problem found: its settings, its macros and its condition."""
    problems = agentic_definition_errors(row)
    settings = row.get("agentic")
    situation = settings.get("situation") if isinstance(settings, Mapping) else None
    for text, field, allowed in (
        (row.get("description"), "Task", TEXT_MACROS),
        (situation, "Situation", AGENTIC_MACROS),
    ):
        if isinstance(text, str):
            problems.extend(macro_errors(text, allowed=allowed, field=field, later=AGENTIC_LATER_MACROS))
    if problem := validate_condition(row.get("gate_script") or "", before_reply=True):
        problems.append(f"Condition: {problem}")
    return problems


class LookupRequest(NamedTuple):
    """One run's request, rendered; *digest* is the same only when a run would be asked the same."""

    task: str
    situation: str
    memory: str
    digest: str


def _new_messages(snapshot: DecisionSnapshot, history: Sequence[Mapping[str, Any]], last_anchor: int | None) -> str:
    """The messages *history* gained after the message *last_anchor*, where the fragment's last finished run was about it, or its
    latest few on a first run; no more than a Situation can show."""
    at = next((i for i, row in enumerate(history) if row["id"] == last_anchor), None)
    count = _FIRST_NEW_MESSAGES if at is None else len(history) - at - 1
    return "\n\n".join(snapshot.history[-count:]) if count else ""


def _memory(history: Sequence[Mapping[str, Any]], runs: Sequence[Mapping[str, Any]]) -> str:
    numbers = {row["id"]: number for number, row in enumerate(history, 1)}
    found = [
        f"- For message #{numbers[run['anchor_message_id']]}: {run['answer']}"
        for run in reversed(runs)
        if run["anchor_message_id"] in numbers
    ]
    return "\n".join([_MEMORY, *found]) if found else ""


def build_request(
    fragment: AgenticFragment,
    snapshot: DecisionSnapshot,
    history: Sequence[Mapping[str, Any]],
    message: str,
    *,
    last_anchor: int | None,
    answers: Sequence[Mapping[str, Any]],
    reach: Mapping[str, Any],
) -> LookupRequest:
    """Render *fragment* over *snapshot*, the branch as it was at the message the run is about.

    *last_anchor* and *answers* come from the fragment's runs about earlier messages only: one about this message would change the
    request a regenerate has to match. *reach* is what else decides which chats the run may read. Random macros are seeded by that
    message, as a decision's are.
    """

    def filled(template: str, allowed: frozenset[str], field: str) -> str:
        seeds = {"seed": snapshot.roll_seed(fragment.id, field), "pick_seed": snapshot.pick_seed(fragment.id, field)}
        return render(template, snapshot, allowed=allowed, **seeds)

    snapshot = replace(snapshot, new_messages=_new_messages(snapshot, history, last_anchor))
    task = filled(fragment.task, TEXT_MACROS, "task")
    situation = filled(fragment.situation, AGENTIC_MACROS, "situation")
    memory = _memory(history, answers)
    # *message* is searched for first, whatever the Situation shows of it.
    asked = [definition_digest(fragment), task, situation, memory, message, reach]
    digest = hashlib.sha256(json.dumps(asked, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return LookupRequest(task, situation, memory, digest)


def shows_everything(situation: str, history: Sequence[Mapping[str, Any]], message: str) -> bool:
    """Whether *situation* holds every message of the chat already, so a run that reads only this chat could find nothing more. A
    message that macros or card scripts changed there does not count as shown."""
    return all((text or "").strip() in situation for text in (*(row["content"] for row in history), message))
