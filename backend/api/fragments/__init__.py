"""The interactive fragment write rules the fragment routes and the assistant share."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...analysis import validate_condition
from ...core import (
    AGENTIC_DEFAULTS,
    AGENTIC_FIELD_TYPE,
    CONDITION_FIELD_TYPES,
    DECISION_COLUMNS,
    DECISION_FIELD_TYPE,
    DEFAULT_AGENTIC_INJECT,
    DEFAULT_DECISION_INJECT,
    DEFAULT_STATE_INJECT,
    DEFAULT_STATE_MAX_ENTRIES,
    DEFAULT_STATE_MODE,
    DEFAULT_STATE_UPDATE,
    REPLY_EDIT_FIELD_TYPES,
    STATE_COLUMNS,
    STATE_FIELD_TYPE,
    definition_digest,
    is_agentic_row,
    parse_agentic_fragment,
)
from ...database import get_agentic_grants
from ...pipeline import agentic_problems
from ...pipeline.passes.judge import definition_problems

__all__ = ["DecisionProblems", "checked_interactive_write", "with_grants"]

_STATE_DEFAULTS = {
    "state_mode": DEFAULT_STATE_MODE,
    "state_update": DEFAULT_STATE_UPDATE,
    "state_inject": DEFAULT_STATE_INJECT,
    "state_max_entries": DEFAULT_STATE_MAX_ENTRIES,
}


class DecisionProblems(ValueError):
    """A decision or agentic definition, or a fragment's condition, that would not run, with every problem found."""

    def __init__(self, problems: list[str]):
        self.problems = problems
        super().__init__("; ".join(problems))


def _checked_decision_write(payload: dict, existing: Mapping[str, Any] | None) -> dict:
    """Validate the merged decision definition and clear its fields on type changes."""
    merged = {**(existing or {}), **payload}
    if merged.get("field_type") != DECISION_FIELD_TYPE:
        # A partial update that omits field_type leaves the existing type alone.
        if "field_type" in payload:
            payload.update({column: None for column in DECISION_COLUMNS})
        return payload
    problems = definition_problems(merged)
    if problems:
        raise DecisionProblems(problems)
    # Stored explicitly, like a state fragment's settings, so the row says where it goes.
    if not merged.get("decision_inject"):
        payload["decision_inject"] = DEFAULT_DECISION_INJECT
    return payload


def _checked_state_write(payload: dict, existing: Mapping[str, Any] | None) -> dict:
    """Keep state settings on state fragments only, filling defaults for a new one; an agentic fragment has state_inject too.

    A type change away from state clears them. Changing a state fragment's mode
    rewrites nothing: its saved entries keep their ids and fold the same way.
    """
    field_type = payload.get("field_type", (existing or {}).get("field_type"))
    if field_type != STATE_FIELD_TYPE:
        foreign = [c for c in STATE_COLUMNS if c != "state_inject" or field_type != AGENTIC_FIELD_TYPE]
        if "field_type" in payload:
            payload.update({column: None for column in foreign})
        else:
            for column in foreign:
                payload.pop(column, None)
        return payload
    for column, default in _STATE_DEFAULTS.items():
        if payload.get(column) is None and not (existing or {}).get(column):
            payload[column] = default
        elif payload.get(column) is None:
            payload.pop(column, None)
    return payload


def _checked_agentic_write(payload: dict, existing: Mapping[str, Any] | None) -> dict:
    """Keep agentic settings on agentic fragments only, and validate the merged definition.

    The settings named in *payload* go over the stored ones, and a new fragment's over the defaults, so the stored column always
    spells out what a grant covers. A write grants nothing (``database.grant_agentic_fragment`` does).
    """
    stored = existing if existing and existing.get("field_type") == AGENTIC_FIELD_TYPE else {}
    if payload.get("field_type", (existing or {}).get("field_type")) != AGENTIC_FIELD_TYPE:
        if "field_type" in payload:
            payload["agentic"] = None
        else:
            payload.pop("agentic", None)
        return payload
    given = {key: value for key, value in (payload.pop("agentic", None) or {}).items() if value is not None}
    settings = {**AGENTIC_DEFAULTS, **(stored.get("agentic") or {}), **given}
    if settings != stored.get("agentic"):
        payload["agentic"] = settings
    if payload.get("state_inject") is None:
        payload.pop("state_inject", None)
        if not stored.get("state_inject"):
            payload["state_inject"] = DEFAULT_AGENTIC_INJECT
    if problems := agentic_problems({**(existing or {}), **payload}):
        raise DecisionProblems(problems)
    return payload


def _checked_gate_write(payload: dict, existing: Mapping[str, Any] | None) -> dict:
    """Keep a Judge gate and strictness on recast and rewrite fragments only, and a condition on those, feedback and agentic
    fragments.

    A type change away from them clears it, and a partial write to another type discards an incoming one. A condition that
    would not run is refused with the reason.
    """
    field_type = payload.get("field_type", (existing or {}).get("field_type"))
    if field_type not in REPLY_EDIT_FIELD_TYPES:
        if "field_type" in payload:
            payload["gate_question"] = ""
            payload["gate_replies"] = 0
            payload["gate_script_strict"] = False
            payload["gate_question_strict"] = False
        else:
            payload.pop("gate_question", None)
            payload.pop("gate_replies", None)
            payload.pop("gate_script_strict", None)
            payload.pop("gate_question_strict", None)
    if field_type not in CONDITION_FIELD_TYPES:
        if "field_type" in payload:
            payload["gate_script"] = ""
        else:
            payload.pop("gate_script", None)
    elif isinstance(payload.get("gate_script"), str):
        payload["gate_script"] = payload["gate_script"].strip()
        if problem := validate_condition(payload["gate_script"], before_reply=field_type == AGENTIC_FIELD_TYPE):
            raise DecisionProblems([f"Condition: {problem}"])
    return payload


def checked_interactive_write(payload: dict, existing: Mapping[str, Any] | None = None) -> dict:
    """*payload* for a create (no *existing*) or an update of *existing*, its decision, state, agentic and gate settings kept
    to their own types and defaulted; :class:`DecisionProblems` when it leaves a definition that would not run.

    Switching a fragment off is always possible, also where a newer version or an import left what this one cannot run.
    """
    if existing and payload == {"enabled": False}:
        return payload
    for checked in (_checked_decision_write, _checked_state_write, _checked_agentic_write, _checked_gate_write):
        payload = checked(payload, existing)
    return payload


def _grant(row: Mapping[str, Any], grants: Mapping[str, str]) -> dict[str, str]:
    """Whether agentic *row* may run as it is now: its ``digest``, which allowing it names, and a ``state`` of ``allowed``, ``none``,
    ``changed`` since it was allowed, or ``invalid`` for what this version cannot run, with the ``problem``."""
    problems = agentic_problems(row)
    fragment = None if problems else parse_agentic_fragment(row)
    if fragment is None:
        return {"digest": "", "state": "invalid", "problem": "; ".join(problems)}
    digest = definition_digest(fragment)
    given = grants.get(fragment.id)
    return {"digest": digest, "state": "allowed" if given == digest else "changed" if given else "none", "problem": ""}


async def with_grants(rows: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """*rows* of the active profile as the API returns them, each agentic one with its ``agentic_grant``."""
    grants = await get_agentic_grants() if any(is_agentic_row(row) for row in rows) else {}
    return [{**row, "agentic_grant": _grant(row, grants)} if is_agentic_row(row) else dict(row) for row in rows]
