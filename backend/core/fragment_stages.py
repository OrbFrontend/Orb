"""The stage an interactive fragment runs in; order counts within a stage. A decision shares the Director's, and an agentic
fragment the Director's or the Editor's, as the user places it."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any, Literal

from .agentic import AGENTIC_FIELD_TYPE, is_agentic_row, runs_after_reply
from .decisions import DECISION_FIELD_TYPE
from .fragment_state import STATE_FIELD_TYPE

FragmentStage = Literal["director", "state", "editor"]
FRAGMENT_STAGES: tuple[FragmentStage, ...] = ("director", "state", "editor")
# The Editor applies these to the reply in one ordered, gated step: recast patches it, rewrite replaces it whole.
REPLY_EDIT_FIELD_TYPES = frozenset(("recast", "rewrite"))
# The Editor's fragments.
EDITOR_FIELD_TYPES = frozenset(("feedback", *REPLY_EDIT_FIELD_TYPES))
# The fragments that may carry a condition, which decides whether they run.
CONDITION_FIELD_TYPES = EDITOR_FIELD_TYPES | {AGENTIC_FIELD_TYPE}
# May be listed in the Director's stage for their order, but are never fields it fills.
BESIDE_DIRECTOR_FIELD_TYPES = frozenset((DECISION_FIELD_TYPE, AGENTIC_FIELD_TYPE))
# A strict reply-edit fragment's most edits after its first; uncapped, a model that cannot meet its gate would edit until Stop.
STRICT_MAX_RETRIES = 3


def fragment_stage(row: Mapping[str, Any]) -> FragmentStage:
    """The stage of fragment *row*: its type's, or for an agentic one where its ``run`` setting puts it."""
    field_type = row.get("field_type")
    if field_type == STATE_FIELD_TYPE:
        return "state"
    return "editor" if field_type in EDITOR_FIELD_TYPES or runs_after_reply(row) else "director"


def is_director_fragment(field_type: str) -> bool:
    """Whether a fragment of *field_type* is one the Director fills, as opposed to a decision or an agentic fragment sharing its
    stage."""
    return field_type not in BESIDE_DIRECTOR_FIELD_TYPES | EDITOR_FIELD_TYPES | {STATE_FIELD_TYPE}


def condition_precedes_reply(row: Mapping[str, Any]) -> bool:
    """Whether *row*'s condition is checked before there is a reply to read."""
    return is_agentic_row(row) and not runs_after_reply(row)
