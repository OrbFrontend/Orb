"""0106_fragment_strict_gates -- strictness per gate on recast and rewrite fragments: ``gate_script_strict`` re-checks the
condition after each edit and ``gate_question_strict`` asks the Judge gate again, and the Editor edits again while they hold."""

from __future__ import annotations

from .helpers import column_migration

migrate = column_migration(
    "interactive_fragments",
    "gate_script_strict INTEGER NOT NULL DEFAULT 0",
    "gate_question_strict INTEGER NOT NULL DEFAULT 0",
    migration="0106",
)
