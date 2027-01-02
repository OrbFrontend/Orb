"""Renaming a fragment id: its row in every profile and every chat record that names it, in one transaction."""

from __future__ import annotations

import json
from collections.abc import Callable
from typing import Any

import aiosqlite

from ..connection import immediate_tx


class FragmentIdTaken(ValueError):
    pass


Edit = Callable[[Any], bool]


def _key(old: str, new: str) -> Edit:
    def edit(value: Any) -> bool:
        if isinstance(value, dict) and old in value:
            value[new] = value.pop(old)
            return True
        return False

    return edit


def _item(old: str, new: str) -> Edit:
    def edit(value: Any) -> bool:
        if isinstance(value, list) and old in value:
            value[:] = [new if item == old else item for item in value]
            return True
        return False

    return edit


def _key_prefix(old: str, new: str) -> Edit:
    def edit(value: Any) -> bool:
        if not isinstance(value, dict) or not any(key.startswith(old) for key in value):
            return False
        renamed = {(new + key[len(old) :] if key.startswith(old) else key): choice for key, choice in value.items()}
        value.clear()
        value.update(renamed)
        return True

    return edit


def _decision_records(old: str, new: str) -> Edit:
    def edit(value: Any) -> bool:
        changed = False
        rows = [*(value.get("evaluations") or []), *(value.get("skipped") or [])] if isinstance(value, dict) else []
        for row in rows:
            if not isinstance(row, dict):
                continue
            if row.get("fragment_id") == old:
                row["fragment_id"] = new
                changed = True
            if "point_label" in row and row.get("point") == old:
                row["point"] = new
                changed = True
        return changed

    return edit


async def _rewrite(db: aiosqlite.Connection, table: str, key: str, column: str, needle: str, edit: Edit) -> None:
    rows = await db.execute_fetchall(
        f"SELECT {key}, {column} FROM {table} WHERE instr({column}, ?) > 0",  # nosec B608 -- names from this module
        (needle,),
    )
    updates = []
    for row_key, raw in rows:
        try:
            value = json.loads(raw)
        except ValueError:
            continue
        if edit(value):
            updates.append((json.dumps(value, ensure_ascii=False), row_key))
    if updates:
        await db.executemany(f"UPDATE {table} SET {column} = ? WHERE {key} = ?", updates)  # nosec B608 -- names from this module


async def _claim(db: aiosqlite.Connection, table: str, old: str, new: str) -> None:
    taken = await db.execute_fetchall(
        "SELECT 1 FROM mood_fragments WHERE id = ? UNION ALL SELECT 1 FROM interactive_fragments WHERE id = ? LIMIT 1",
        (new, new),
    )
    if taken:
        raise FragmentIdTaken(f"A fragment with the ID '{new}' already exists")
    await db.execute(f"UPDATE {table} SET id = ? WHERE id = ?", (new, old))  # nosec B608 -- table from this module


async def rename_mood_fragment(old: str, new: str) -> None:
    quoted = json.dumps(old)
    async with immediate_tx() as db:
        await _claim(db, "mood_fragments", old, new)
        await _rewrite(db, "director_state", "conversation_id", "active_moods", quoted, _item(old, new))
        picks = f"mood:{old}:"
        await _rewrite(db, "director_state", "conversation_id", "macro_choices", picks, _key_prefix(picks, f"mood:{new}:"))
        await _rewrite(db, "conversation_logs", "id", "active_moods_after", quoted, _item(old, new))
        await _rewrite(db, "messages", "id", "fragment_cooldowns", quoted, _key(old, new))


async def rename_interactive_fragment(old: str, new: str) -> None:
    quoted = json.dumps(old)
    async with immediate_tx() as db:
        await _claim(db, "interactive_fragments", old, new)
        await db.execute("UPDATE fragment_state_events SET fragment_id = ? WHERE fragment_id = ?", (new, old))
        # No fragment holds the new id, so a grant that does is left from one an import replaced.
        await db.execute("DELETE FROM agentic_grants WHERE owner_kind = 'profile' AND fragment_id = ?", (new,))
        await db.execute(
            "UPDATE agentic_grants SET fragment_id = ? WHERE owner_kind = 'profile' AND fragment_id = ?", (new, old)
        )
        await db.execute("UPDATE agentic_runs SET fragment_key = ? WHERE fragment_key = ?", (new, old))
        await _rewrite(db, "messages", "id", "fragment_cooldowns", quoted, _key(old, new))
        await _rewrite(db, "messages", "id", "decision_cooldowns", quoted, _key(old, new))
        await _rewrite(db, "messages", "id", "decision_evaluations", quoted, _decision_records(old, new))
