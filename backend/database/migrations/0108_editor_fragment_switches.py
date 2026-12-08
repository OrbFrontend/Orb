"""0108_editor_fragment_switches -- the Editor's own switch for recast and rewrite fragments, and its individual fragment
processing flag. Both default to 1, which keeps the behavior from before: every enabled fragment runs, each in its own call."""

from __future__ import annotations

from .helpers import column_migration

migrate = column_migration(
    "settings",
    "editor_reply_edits_enabled INTEGER NOT NULL DEFAULT 1",
    "editor_individual_fragments INTEGER NOT NULL DEFAULT 1",
    migration="0108",
)
