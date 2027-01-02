"""The stage an interactive fragment runs in; order counts within a stage, and decisions and agentic fragments share the
Director's."""

from __future__ import annotations

from typing import Literal

from .agentic import AGENTIC_FIELD_TYPE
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
# Listed in the Director's stage for their order, but never fields it fills.
BESIDE_DIRECTOR_FIELD_TYPES = frozenset((DECISION_FIELD_TYPE, AGENTIC_FIELD_TYPE))
# A strict reply-edit fragment's most edits after its first; uncapped, a model that cannot meet its gate would edit until Stop.
STRICT_MAX_RETRIES = 3


def fragment_stage(field_type: str) -> FragmentStage:
    if field_type == STATE_FIELD_TYPE:
        return "state"
    return "editor" if field_type in EDITOR_FIELD_TYPES else "director"


def is_director_fragment(field_type: str) -> bool:
    """Whether a fragment of *field_type* is one the Director fills, as opposed to a decision or an agentic fragment sharing its
    stage."""
    return field_type not in BESIDE_DIRECTOR_FIELD_TYPES and fragment_stage(field_type) == "director"
