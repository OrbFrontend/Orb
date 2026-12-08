"""0107_phrase_bank_instructions -- a phrase group's own edit instruction, which the Auditor's report gives for its matches in
place of the default banned-phrase rule; '' keeps the default."""

from __future__ import annotations

from .helpers import column_migration

migrate = column_migration("phrase_bank", "instruction TEXT NOT NULL DEFAULT ''", migration="0107")
