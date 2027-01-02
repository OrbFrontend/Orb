"""What an agentic fragment's run is asked, and which earlier run answers it already. Nothing here awaits or touches the database;
``lookups`` runs them."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence
from typing import Any, NamedTuple

from ..analysis import validate_condition
from ..core import AgenticFragment, agentic_definition_errors
from .passes.judge import (
    AGENTIC_LATER_MACROS,
    AGENTIC_MACROS,
    TEXT_MACROS,
    DecisionSnapshot,
    macro_errors,
    render,
)

_MEMORY = (
    "What you handed over for earlier messages of this chat. It was given for that one reply and is gone from the prompt: where it "
    "still matters now, hand it over again."
)


def agentic_problems(row: Mapping[str, Any]) -> list[str]:
    """Why agentic *row* would not run, every problem found: its settings, its macros and its condition."""
    problems = agentic_definition_errors(row)
    settings = row.get("agentic")
    situation = settings.get("situation") if isinstance(settings, Mapping) else None
    for text, field, allowed in (
        (row.get("description"), "Instructions", TEXT_MACROS),
        (situation, "Situation", AGENTIC_MACROS),
    ):
        if isinstance(text, str):
            problems.extend(macro_errors(text, allowed=allowed, field=field, later=AGENTIC_LATER_MACROS))
    if problem := validate_condition(row.get("gate_script") or "", before_reply=True):
        problems.append(f"Condition: {problem}")
    return problems


class LookupRequest(NamedTuple):
    """One run's request, rendered; *digest* is the same only when a run would be asked the same."""

    instructions: str
    situation: str
    memory: str
    digest: str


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
    answers: Sequence[Mapping[str, Any]],
    reach: Mapping[str, Any],
) -> LookupRequest:
    """Render *fragment* over *snapshot*, the branch as it was at the message the run is about.

    *answers* come from the fragment's runs about earlier messages only: one about this message would change the request a
    regenerate has to match. *reach* is what decides which chats its searches cover. Random macros are seeded by that
    message, as a decision's are.
    """

    def filled(template: str, allowed: frozenset[str], field: str) -> str:
        seeds = {"seed": snapshot.roll_seed(fragment.id, field), "pick_seed": snapshot.pick_seed(fragment.id, field)}
        return render(template, snapshot, allowed=allowed, **seeds)

    instructions = filled(fragment.instructions, TEXT_MACROS, "instructions")
    situation = filled(fragment.situation, AGENTIC_MACROS, "situation")
    memory = _memory(history, answers)
    # *message* may be searched for first, whatever the Situation shows of it.
    asked = [fragment.tools, fragment.think, instructions, situation, memory, message, reach]
    digest = hashlib.sha256(json.dumps(asked, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
    return LookupRequest(instructions, situation, memory, digest)
