"""The phrase bank, each group a row of one profile. Without a ``profile_id`` every function acts on the active profile."""

from __future__ import annotations

import json
from typing import cast

from ..connection import get_db, select_rows
from ..models import PhraseBankRow, PhraseGroup
from .active_profile import get_active_profile_id


async def get_phrase_bank_rows(profile_id: str | None = None) -> list[PhraseBankRow]:
    """Return phrase bank rows with ids for UI management."""
    profile_id = profile_id or await get_active_profile_id()
    rows = await select_rows(
        "SELECT id, variants, kind, pattern, instruction, min_occurrences FROM phrase_bank WHERE profile_id = ? ORDER BY id ASC",
        (profile_id,),
    )
    return [
        cast(
            PhraseBankRow,
            {
                "id": r["id"],
                "kind": r["kind"] or "literal",
                "variants": json.loads(r["variants"]),
                "pattern": r["pattern"] or "",
                "instruction": r["instruction"] or "",
                "min_occurrences": r["min_occurrences"] or 1,
            },
        )
        for r in rows
    ]


def _detector_group(row: PhraseBankRow) -> PhraseGroup:
    """A phrase-bank row in the shape the slop detector reads."""
    if row["kind"] == "regex":
        return {
            "kind": "regex",
            "pattern": row["pattern"],
            "instruction": row["instruction"],
            "min_occurrences": row["min_occurrences"],
        }
    return {
        "kind": "literal",
        "variants": row["variants"],
        "instruction": row["instruction"],
        "min_occurrences": row["min_occurrences"],
    }


async def get_phrase_bank(profile_id: str | None = None) -> list[PhraseGroup]:
    """Return phrase bank groups (literal or regex) for the slop detector."""
    return [_detector_group(row) for row in await get_phrase_bank_rows(profile_id)]


async def add_phrase_group(
    variants: list[str],
    kind: str = "literal",
    pattern: str = "",
    instruction: str = "",
    profile_id: str | None = None,
    min_occurrences: int = 1,
) -> int:
    """Add a new phrase group (literal variants or a single regex). Returns the new row id."""
    profile_id = profile_id or await get_active_profile_id()
    async with get_db() as db:
        cur = await db.execute(
            "INSERT INTO phrase_bank (profile_id, variants, kind, pattern, instruction, min_occurrences) VALUES (?, ?, ?, ?, ?, ?)",
            (profile_id, json.dumps(variants), kind, pattern or None, instruction, min_occurrences),
        )
        await db.commit()
        assert cur.lastrowid is not None
        return cur.lastrowid


async def update_phrase_group(
    group_id: int,
    variants: list[str],
    kind: str = "literal",
    pattern: str = "",
    instruction: str = "",
    profile_id: str | None = None,
    min_occurrences: int = 1,
) -> bool:
    profile_id = profile_id or await get_active_profile_id()
    async with get_db() as db:
        cur = await db.execute(
            "UPDATE phrase_bank SET variants = ?, kind = ?, pattern = ?, instruction = ?, min_occurrences = ? "
            "WHERE id = ? AND profile_id = ?",
            (json.dumps(variants), kind, pattern or None, instruction, min_occurrences, group_id, profile_id),
        )
        await db.commit()
        return cur.rowcount > 0


async def delete_phrase_group(group_id: int, profile_id: str | None = None) -> bool:
    profile_id = profile_id or await get_active_profile_id()
    async with get_db() as db:
        cur = await db.execute("DELETE FROM phrase_bank WHERE id = ? AND profile_id = ?", (group_id, profile_id))
        await db.commit()
        return cur.rowcount > 0
