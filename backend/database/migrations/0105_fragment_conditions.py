"""0105_fragment_conditions -- a condition on Editor fragments, and the Length Guard folded into a rewrite fragment.

Adds ``interactive_fragments.gate_script``: an expression over the reply's text that must hold for a recast, rewrite or feedback
fragment to run.

The Length Guard was a hard-wired Editor step: a rewrite when the reply ran over ``length_guard_max_words``. Each profile now gets
a rewrite fragment ``length_guard`` (``length_guard_2`` and so on when the id is taken) with the condition
``ai(0).words > <max words>``, enabled when the guard was. It sorts one place ahead of the profile's other recast and rewrite
fragments, so it still runs first among them. Its Enforce option, a line asking the Writer to keep under the limits, becomes a
custom user block just before the User message block of the profile's layout, where the guard was enabled with Enforce on.

The active profile's guard is read from the live settings row, every other profile's from its ``config.settings``, whose
``length_guard_*`` keys then go. The four settings columns stay, unread: 0066 rebuilds the table from today's DDL, and 0101 and
this migration read them. A profile that already has a Length Guard fragment with a condition, which only this migration or the
seed can make, is left alone, so a rerun folds nothing again.
"""

from __future__ import annotations

import json
import sqlite3
import uuid
from typing import Any

from .helpers import add_columns

_KEYS = ("length_guard_enabled", "length_guard_enforce", "length_guard_max_words", "length_guard_max_paragraphs")
_DEFAULTS: dict[str, int] = {
    "length_guard_enabled": 0,
    "length_guard_enforce": 0,
    "length_guard_max_words": 240,
    "length_guard_max_paragraphs": 4,
}
# Snapshots of the seed text and the old Writer nudge; later changes do not rewrite existing rows.
_DESCRIPTION = (
    "The draft is too long. It tripped this length check, which fires when a draft runs over the word limit:\n"
    "{{{{condition}}}}\n\n"
    "Shorten it to that word limit or fewer and use at most {max_paragraphs} paragraphs. "
    "Preserve the author's voice, vocabulary, creative word choices and all key story beats. Vary sentence starters. "
    "Cut repetition and condense comma-separated adjectives into stronger, more precise words "
    "(for example, “old, ruined building” becomes “decrepit building”). "
    "Keep the meaning of each line of dialogue and preserve its markup. Maintain coherence and narrative flow."
)
_NUDGE = "**Keep your response under {max_words} words and {max_paragraphs} paragraphs.**"
_LABEL = "Length Guard"


def _int(value: Any, default: int) -> int:
    try:
        return int(value)
    except (TypeError, ValueError):
        return default


def _guard(source: dict[str, Any]) -> dict[str, int]:
    return {key: _int(source.get(key, default), default) for key, default in _DEFAULTS.items()}


def _fragment_id(conn: sqlite3.Connection, profile_id: str) -> str:
    taken = {row[0] for row in conn.execute("SELECT id FROM interactive_fragments WHERE profile_id = ?", (profile_id,))}
    candidate, n = "length_guard", 1
    while candidate in taken:
        n += 1
        candidate = f"length_guard_{n}"
    return candidate


def _folded(conn: sqlite3.Connection, profile_id: str) -> bool:
    return (
        conn.execute(
            "SELECT 1 FROM interactive_fragments WHERE profile_id = ? AND gate_script != '' "
            "AND (id = 'length_guard' OR id GLOB 'length_guard_[0-9]*')",
            (profile_id,),
        ).fetchone()
        is not None
    )


def _add_fragment(conn: sqlite3.Connection, profile_id: str, guard: dict[str, int]) -> str:
    first = conn.execute(
        "SELECT MIN(sort_order) FROM interactive_fragments WHERE profile_id = ? AND field_type IN ('recast', 'rewrite')",
        (profile_id,),
    ).fetchone()[0]
    if first is None:
        first = conn.execute(
            "SELECT COALESCE(MAX(sort_order), 0) + 2 FROM interactive_fragments WHERE profile_id = ?", (profile_id,)
        ).fetchone()[0]
    fragment_id = _fragment_id(conn, profile_id)
    conn.execute(
        "INSERT INTO interactive_fragments (profile_id, id, label, description, field_type, required, enabled, "
        "injection_label, sort_order, cooldown_turns, gate_script) VALUES (?, ?, ?, ?, 'rewrite', 0, ?, ?, ?, 0, ?)",
        (
            profile_id,
            fragment_id,
            _LABEL,
            _DESCRIPTION.format(max_paragraphs=guard["length_guard_max_paragraphs"]),
            1 if guard["length_guard_enabled"] else 0,
            _LABEL,
            first - 1,
            f"ai(0).words > {guard['length_guard_max_words']}",
        ),
    )
    return fragment_id


def _add_enforce_block(conn: sqlite3.Connection, profile_id: str, guard: dict[str, int]) -> None:
    row = conn.execute(
        "SELECT sort_order FROM prompt_blocks WHERE profile_id = ? AND id = 'user_message'", (profile_id,)
    ).fetchone()
    if row is None:
        place = conn.execute(
            "SELECT COALESCE(MAX(sort_order), -1) + 1 FROM prompt_blocks WHERE profile_id = ?", (profile_id,)
        ).fetchone()[0]
    else:
        place = row[0]
        conn.execute(
            "UPDATE prompt_blocks SET sort_order = sort_order + 1 WHERE profile_id = ? AND sort_order >= ?",
            (profile_id, place),
        )
    text = _NUDGE.format(max_words=guard["length_guard_max_words"], max_paragraphs=guard["length_guard_max_paragraphs"])
    conn.execute(
        "INSERT INTO prompt_blocks (profile_id, id, kind, label, content, role, region, sort_order, enabled) "
        "VALUES (?, ?, 'custom', ?, ?, 'user', 'writer', ?, 1)",
        (profile_id, uuid.uuid4().hex, _LABEL, text, place),
    )


def _config(raw: Any) -> dict[str, Any]:
    try:
        config = json.loads(raw) if raw else {}
    except ValueError:
        return {}
    return config if isinstance(config, dict) else {}


def migrate(conn: sqlite3.Connection) -> None:
    tables = {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}
    if "interactive_fragments" not in tables or "profiles" not in tables:
        return
    add_columns(conn, "interactive_fragments", "gate_script TEXT NOT NULL DEFAULT ''", migration="0105")

    live: dict[str, Any] = {}
    if "settings" in tables:
        cursor = conn.execute("SELECT * FROM settings WHERE id = 1")
        row = cursor.fetchone()
        live = dict(zip([d[0] for d in cursor.description], row, strict=True)) if row else {}
    # The live app falls back to the first profile. A partial export can omit the active profile while retaining its settings
    # row, so the remaining profiles must each use their own saved settings.
    profiles = [
        (row[0], _config(row[1]))
        for row in conn.execute("SELECT id, config FROM profiles ORDER BY id != 'default', name COLLATE NOCASE")
    ]
    ids = [profile_id for profile_id, _ in profiles]
    active = live.get("active_profile_id")
    if live and active not in ids and "orb_preset_meta" not in tables:
        active = ids[0] if ids else None

    for profile_id, config in profiles:
        saved = config.get("settings")
        saved = saved if isinstance(saved, dict) else {}
        if any(key in saved for key in _KEYS):
            config["settings"] = {key: value for key, value in saved.items() if key not in _KEYS}
            conn.execute("UPDATE profiles SET config = ? WHERE id = ?", (json.dumps(config, ensure_ascii=False), profile_id))
        if _folded(conn, profile_id):
            continue
        guard = _guard(live if profile_id == active else saved)
        fragment = _add_fragment(conn, profile_id, guard)
        enforce = bool(guard["length_guard_enabled"] and guard["length_guard_enforce"] and "prompt_blocks" in tables)
        if enforce:
            _add_enforce_block(conn, profile_id, guard)
        print(
            f"[migrations] 0105: profile {profile_id!r}: rewrite fragment {fragment!r}, ai(0).words > "
            f"{guard['length_guard_max_words']}, {'enabled' if guard['length_guard_enabled'] else 'disabled'}; "
            f"Enforce block: {'added' if enforce else 'none'}"
        )
    conn.commit()
