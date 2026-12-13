"""0112_phrase_bank_occurrences -- how many matches of a phrase group, all its variants together, one reply holds before they
count as slop; 1 (every match) for existing groups."""

from __future__ import annotations

from .helpers import column_migration

migrate = column_migration("phrase_bank", "min_occurrences INTEGER NOT NULL DEFAULT 1", migration="0112")
