"""Agentic fragments: a task the model works on with a small toolset before the Director, and the digest a grant names."""

from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any

AGENTIC_FIELD_TYPE = "agentic"

# When a fragment runs, which one preset of tools it gets, and what it leaves behind.
AGENTIC_TRIGGERS = ("before_director",)
AGENTIC_TOOLSETS = ("this_chat", "character_chats", "web")
AGENTIC_OUTPUTS = ("answer",)
# Which passes receive the Answer, kept in ``state_inject``. An Answer nobody reads is a wasted run, so there is no "off".
AGENTIC_INJECTS = ("director", "writer", "both")
DEFAULT_AGENTIC_INJECT = "writer"
TOOL_LIMIT_RANGE = (1, 12)
WAIT_SECONDS_RANGE = (2, 60)

# No clock here: a Situation that changes by the minute would never match the run a regenerate could reuse.
DEFAULT_SITUATION = "Recent messages:\n{{recent_history}}\n\nThe user's new message, not answered yet:\n{{last_message}}"
# What the ``agentic`` column holds, each setting at its default.
AGENTIC_DEFAULTS: Mapping[str, Any] = {
    "trigger": "before_director",
    "toolset": "this_chat",
    "output": "answer",
    "situation": DEFAULT_SITUATION,
    "tool_limit": 6,
    "wait_seconds": 10,
    "think": False,
    # character_chats only: also reads chats recorded only with other personas.
    "other_personas": False,
}


@dataclass(frozen=True, slots=True)
class AgenticFragment:
    """An agentic fragment's whole definition, captured for one check or turn."""

    id: str
    label: str
    # The heading its Answer goes under, falling back to the label.
    heading: str
    task: str
    trigger: str
    toolset: str
    output: str
    situation: str
    tool_limit: int
    wait_seconds: int
    think: bool
    other_personas: bool
    inject: str = DEFAULT_AGENTIC_INJECT
    condition: str = ""
    cooldown_turns: int = 0


def is_agentic_row(row: Mapping[str, Any]) -> bool:
    return row.get("field_type") == AGENTIC_FIELD_TYPE


def _parse(row: Mapping[str, Any]) -> tuple[AgenticFragment | None, list[str]]:
    """Validate *row* as a whole and build its definition in the same pass; a missing setting reads as its default."""
    errors: list[str] = []
    stored = row.get("agentic")
    if stored is not None and not isinstance(stored, Mapping):
        errors.append("agentic must be a JSON object")
    settings = {**AGENTIC_DEFAULTS, **(stored if isinstance(stored, Mapping) else {})}
    for key, allowed in (("trigger", AGENTIC_TRIGGERS), ("toolset", AGENTIC_TOOLSETS), ("output", AGENTIC_OUTPUTS)):
        if settings[key] not in allowed:
            errors.append(f"{key} must be one of {', '.join(allowed)}")
    for key, (low, high) in (("tool_limit", TOOL_LIMIT_RANGE), ("wait_seconds", WAIT_SECONDS_RANGE)):
        if type(settings[key]) is not int or not low <= settings[key] <= high:
            errors.append(f"{key} must be a whole number from {low} to {high}")
    for key in ("think", "other_personas"):
        if not isinstance(settings[key], bool):
            errors.append(f"{key} must be true or false")
    if not isinstance(settings["situation"], str) or not settings["situation"].strip():
        errors.append("situation must not be empty")
    task = row.get("description")
    if not isinstance(task, str) or not task.strip():
        errors.append("description must not be empty: it is the task")
    inject = row.get("state_inject") or DEFAULT_AGENTIC_INJECT
    if inject not in AGENTIC_INJECTS:
        errors.append(f"state_inject must be one of {', '.join(AGENTIC_INJECTS)}")
    if errors:
        return None, errors
    fid = str(row["id"])
    label = str(row.get("label") or "").strip() or fid
    return AgenticFragment(
        id=fid,
        label=label,
        heading=str(row.get("injection_label") or "").strip() or label,
        task=str(task),
        inject=inject,
        condition=str(row.get("gate_script") or ""),
        cooldown_turns=int(row.get("cooldown_turns") or 0),
        **{key: settings[key] for key in AGENTIC_DEFAULTS},
    ), []


def agentic_definition_errors(row: Mapping[str, Any]) -> list[str]:
    return _parse(row)[1]


def parse_agentic_fragment(row: Mapping[str, Any]) -> AgenticFragment | None:
    """The definition of agentic *row*; ``None`` for another type, or a definition that cannot run."""
    return _parse(row)[0] if is_agentic_row(row) else None


def definition_digest(fragment: AgenticFragment) -> str:
    """What a grant names: everything that decides what a run is asked, what it may reach and what it leaves behind.

    The rest (limits, who reads the Answer, when it rests) changes no reach, so changing it keeps the grant.
    """
    definition = {
        "task": fragment.task,
        "trigger": fragment.trigger,
        "toolset": fragment.toolset,
        "output": fragment.output,
        "situation": fragment.situation,
        "other_personas": fragment.other_personas,
    }
    return hashlib.sha256(json.dumps(definition, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def is_granted(fragment: AgenticFragment, grants: Mapping[str, str]) -> bool:
    """Whether *grants*, digests by fragment id, allow *fragment* as it is defined now."""
    return grants.get(fragment.id) == definition_digest(fragment)
