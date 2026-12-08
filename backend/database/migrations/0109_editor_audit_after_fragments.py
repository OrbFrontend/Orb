"""0109_editor_audit_after_fragments -- whether the Output Auditor runs after recast and rewrite fragments. Defaults to 0,
which keeps the order from before: the auditor runs first."""

from __future__ import annotations

from .helpers import column_migration

migrate = column_migration("settings", "editor_audit_after_fragments INTEGER NOT NULL DEFAULT 0", migration="0109")
