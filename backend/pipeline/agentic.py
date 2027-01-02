"""Agentic fragments in the turn."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any

from ..analysis import validate_condition
from ..core import agentic_definition_errors
from .passes.judge import AGENTIC_LATER_MACROS, AGENTIC_MACROS, TEXT_MACROS, macro_errors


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
