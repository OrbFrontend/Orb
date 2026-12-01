"""Source selection for the on-demand prose rewrite of one saved assistant message."""

from __future__ import annotations

from collections.abc import Mapping
from typing import Any


def retained_draft(message: Mapping[str, Any]) -> str | None:
    """The row's retained pre-rewriter draft, when it carries real text.

    Blank counts as absent: a draft of ``""`` is not a source, and letting it
    through would have the client promise a rewrite of text that is not there.
    """
    draft = message.get("writer_draft")
    return draft if isinstance(draft, str) and draft.strip() else None


def prose_rewrite_source(message: Mapping[str, Any]) -> str | None:
    """Return the text an on-demand rewrite should use."""
    draft = retained_draft(message)
    if draft is not None:
        return draft
    content = message.get("content") or ""
    return content if content.strip() else None
