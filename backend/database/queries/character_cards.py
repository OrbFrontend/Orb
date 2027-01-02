from __future__ import annotations

import base64
import json
import re
from collections.abc import Callable, Mapping, Sequence
from contextlib import AsyncExitStack
from datetime import UTC, datetime
from typing import Any, cast

import aiosqlite

from ...core import (
    AGENTIC_FIELD_TYPE,
    DECISION_COLUMNS,
    DECISION_FIELD_TYPE,
    DEFAULT_DECISION_INJECT,
    DEFAULT_STATE_INJECT,
    DEFAULT_STATE_MODE,
    DEFAULT_STATE_UPDATE,
    EDITOR_FIELD_TYPES,
    REPLY_EDIT_FIELD_TYPES,
    RESERVED_FRAGMENT_IDS,
    STATE_FIELD_TYPE,
    STATE_INJECTS,
    STATE_MAX_ENTRIES_CEILING,
    STATE_MODES,
    STATE_UPDATES,
    TurnCast,
    has_inline_macros,
    is_director_fragment,
    resolve_inline,
    upgrade_legacy_fragment,
)
from ...core.card_scripts import card_render_options, is_display_script
from ..connection import (
    StaleWrite,
    build_set_clause,
    check_expected,
    get_db,
    get_workflow_slot,
    immediate_tx,
    select_rows,
    set_workflow_slot,
)
from ..models import CharacterCardRow, InteractiveFragmentRow, MoodFragmentRow
from .worlds import bump_revision, insert_entry, insert_world


async def list_character_cards() -> list[CharacterCardRow]:
    # Project sidebar metadata without heavy card bodies; the editor loads them on demand. def_chars measures description,
    # personality and mes_example for group-mode recommendations. Exclude post_history_instructions, shared by all modes.
    rows = await select_rows(
        "SELECT c.extensions, c.id, c.name, c.creator_notes, c.tags, c.creator, c.character_version, c.source_format, c.created_at, c.updated_at, c.avatar_mime, c.world_id, c.persona_lock_id, "
        "LENGTH(COALESCE(c.description, '')) + LENGTH(COALESCE(c.personality, '')) + LENGTH(COALESCE(c.mes_example, '')) AS def_chars, "
        "EXISTS(SELECT 1 FROM character_expressions e WHERE e.character_card_id = c.id) AS has_expressions "
        "FROM character_cards c ORDER BY c.updated_at DESC"
    )
    result: list[CharacterCardRow] = []
    for r in rows:
        d = dict(r)
        extensions = json.loads(d.pop("extensions") or "{}")
        scripts, css = card_render_options(extensions)
        d["display_scripts"] = [
            {key: script[key] for key in ("findRegex", "replaceString", "placement") if key in script}
            for script in scripts
            if is_display_script(script)
        ]
        d["display_css"] = css
        d["tags"] = json.loads(d["tags"]) if d["tags"] else []
        d["has_avatar"] = d["avatar_mime"] is not None
        del d["avatar_mime"]
        d["has_expressions"] = bool(d["has_expressions"])
        result.append(cast(CharacterCardRow, d))
    return result


async def get_character_card(card_id: str, include_avatar: bool = False) -> CharacterCardRow | None:
    cols = (
        "*"
        if include_avatar
        else (
            "id, name, description, personality, scenario, first_mes, mes_example, "
            "creator_notes, system_prompt, post_history_instructions, tags, creator, "
            "character_version, alternate_greetings, avatar_mime, source_format, world_id, persona_lock_id, "
            "extensions, created_at, updated_at"
        )
    )
    rows = await select_rows(
        f"SELECT {cols} FROM character_cards WHERE id = ?",
        (card_id,),  # nosec B608 -- cols is a hardcoded literal, not user input
    )
    if not rows:
        return None
    d = dict(rows[0])
    d["tags"] = json.loads(d["tags"]) if d.get("tags") else []
    d["alternate_greetings"] = json.loads(d["alternate_greetings"]) if d.get("alternate_greetings") else []
    d["extensions"] = json.loads(d["extensions"]) if d.get("extensions") else {}
    d["has_avatar"] = d.get("avatar_mime") is not None
    return cast(CharacterCardRow, d)


# Server-side mirror of frontend FRAGMENT_ID_REGEX, plus a length cap: card fragment ids become LLM tool-schema property names,
# and some backends enforce a strict charset/length on those.
_CARD_FRAGMENT_ID = re.compile(r"^[a-z0-9][a-z0-9_-]{0,63}$")
_INTERACTIVE_FIELD_TYPES = {"string", "array", STATE_FIELD_TYPE, "feedback", *REPLY_EDIT_FIELD_TYPES, DECISION_FIELD_TYPE}


def _card_fragment_entries(raw: Any) -> list[dict]:
    """Filter a raw fragments list down to well-formed, enabled, unique entries."""
    if not isinstance(raw, list):
        return []
    out: list[dict] = []
    seen: set[str] = set()
    for entry in raw[:50]:
        if not isinstance(entry, dict):
            continue
        fid, label = entry.get("id"), entry.get("label")
        if not (isinstance(fid, str) and _CARD_FRAGMENT_ID.match(fid)):
            continue
        if not (isinstance(label, str) and label.strip()):
            continue
        if fid in seen or not entry.get("enabled", True):
            continue
        seen.add(fid)
        out.append(entry)
    return out


def _text(entry: Mapping[str, Any], key: str, default: str = "") -> str:
    v = entry.get(key, default)
    return v if isinstance(v, str) else default


def _enum(entry: Mapping[str, Any], key: str, allowed: Sequence[str], default: str) -> str:
    value = entry.get(key)
    return value if isinstance(value, str) and value in allowed else default


def _int(entry: Mapping[str, Any], key: str, default: int, lo: int, hi: int) -> int:
    value = entry.get(key, default)
    if isinstance(value, bool) or not isinstance(value, int):
        return default
    return max(lo, min(hi, value))


def card_embedded_fragments(card: Mapping[str, Any] | None) -> tuple[list[MoodFragmentRow], list[InteractiveFragmentRow]]:
    """Decode imported extensions.orb.fragments at the trust boundary.

    Validate nesting, ids and enums; skip malformed, disabled or duplicate entries
    (first wins). Global fragments win id collisions during merging.
    """
    ext = (card or {}).get("extensions")
    orb = ext.get("orb") if isinstance(ext, dict) else None
    frags = orb.get("fragments") if isinstance(orb, dict) else None
    if not isinstance(frags, dict):
        return [], []

    moods: list[MoodFragmentRow] = []
    for entry in _card_fragment_entries(frags.get("mood")):
        moods.append(
            cast(
                MoodFragmentRow,
                {
                    "id": entry["id"],
                    "label": entry["label"],
                    "description": _text(entry, "description"),
                    "prompt_text": _text(entry, "prompt_text"),
                    "negative_prompt": _text(entry, "negative_prompt"),
                    "cooldown_turns": _int(entry, "cooldown_turns", 0, 0, 50),
                    "enabled": 1,
                },
            )
        )

    interactive: list[InteractiveFragmentRow] = []
    for i, raw_entry in enumerate(_card_fragment_entries(upgrade_card_decision_order(frags.get("interactive")))):
        if raw_entry["id"] in RESERVED_FRAGMENT_IDS:
            continue
        # Shared card files keep the legacy progressive and direction-note types
        # indefinitely, so they are mapped to state fragments here, permanently.
        entry = upgrade_legacy_fragment(raw_entry)
        raw_type = _text(entry, "field_type", "string")
        if raw_type == AGENTIC_FIELD_TYPE:
            # Not run from a card, which can be somebody else's; the card keeps the entry, and the fragment list says so.
            continue
        is_state = raw_type == STATE_FIELD_TYPE
        condition = entry.get("gate_script", "") if raw_type in EDITOR_FIELD_TYPES else ""
        row = cast(
            InteractiveFragmentRow,
            {
                "id": entry["id"],
                "label": entry["label"],
                "description": _text(entry, "description"),
                "field_type": raw_type if raw_type in _INTERACTIVE_FIELD_TYPES else "string",
                "required": int(bool(entry.get("required"))),
                "enabled": 1,
                "injection_label": _text(entry, "injection_label") or entry["label"],
                "sort_order": 10_000 + i,
                "cooldown_turns": _int(entry, "cooldown_turns", 0, 0, 50),
                "state_mode": _enum(entry, "state_mode", STATE_MODES, DEFAULT_STATE_MODE) if is_state else None,
                "state_update": _enum(entry, "state_update", STATE_UPDATES, DEFAULT_STATE_UPDATE) if is_state else None,
                "state_inject": _enum(entry, "state_inject", STATE_INJECTS, DEFAULT_STATE_INJECT) if is_state else None,
                "state_max_entries": _int(entry, "state_max_entries", 0, 0, STATE_MAX_ENTRIES_CEILING) if is_state else None,
                **{column: None for column in DECISION_COLUMNS},
                # Unbounded here: the gate checks the Judge's byte limits when it runs.
                "gate_question": _text(entry, "gate_question") if raw_type in REPLY_EDIT_FIELD_TYPES else "",
                "gate_replies": (_int(entry, "gate_replies", 0, 0, 10) if raw_type in REPLY_EDIT_FIELD_TYPES else 0),
                "gate_script": condition if isinstance(condition, str) else None,
                **{
                    key: int(raw_type in REPLY_EDIT_FIELD_TYPES and entry.get(key) is True)
                    for key in ("gate_script_strict", "gate_question_strict")
                },
                "agentic": None,
            },
        )
        if raw_type == DECISION_FIELD_TYPE:
            row.update(cast(Any, _card_decision_columns(entry)))
        interactive.append(row)

    return moods, interactive


def upgrade_card_fragment_types(extensions: Any) -> Any:
    """Return card *extensions* with legacy state and post-processing fragment types written as their current types.

    Card export writes the new type with its settings spelled out, so the file means the same thing to every reader; an older
    Orb reads the unknown type as a plain string field. Everything else is returned untouched.
    """
    if not isinstance(extensions, dict):
        return extensions
    orb = extensions.get("orb")
    frags = orb.get("fragments") if isinstance(orb, dict) else None
    interactive = frags.get("interactive") if isinstance(frags, dict) else None
    if not isinstance(orb, dict) or not isinstance(frags, dict) or not isinstance(interactive, list):
        return extensions
    upgraded = [upgrade_legacy_fragment(entry) if isinstance(entry, dict) else entry for entry in interactive]
    return {**extensions, "orb": {**orb, "fragments": {**frags, "interactive": upgrade_card_decision_order(upgraded)}}}


# A card decision's legacy run setting; the list order says when a decision runs instead.
_LEGACY_PLACEMENT = "decision_placement"


def upgrade_card_decision_order(entries: Any) -> Any:
    """*entries* with each decision that names a legacy ``decision_placement`` moved to where its order means the same.

    A ``before_director`` decision after the card's first Director entry moves just ahead of it, an ``after_director`` one
    before the card's last Director entry moves just after it, and the key is dropped. Entries without the key keep their
    place, so an upgraded card reads the same on every load.
    """
    if not isinstance(entries, list) or not any(isinstance(e, dict) and _LEGACY_PLACEMENT in e for e in entries):
        return entries

    def placement(entry: Any) -> str:
        return str(entry.get(_LEGACY_PLACEMENT) or "") if isinstance(entry, dict) else ""

    directors = {
        id(entry)
        for entry in entries
        if isinstance(entry, dict) and is_director_fragment(_text(upgrade_legacy_fragment(entry), "field_type", "string"))
    }
    marks = [index for index, entry in enumerate(entries) if id(entry) in directors]
    early = [e for i, e in enumerate(entries) if marks and placement(e) == "before_director" and i > marks[0]]
    late = [e for i, e in enumerate(entries) if marks and placement(e) == "after_director" and i < marks[-1]]
    moved = {id(e) for e in (*early, *late)}
    order = [e for e in entries if id(e) not in moved]
    if early:
        first = next(i for i, e in enumerate(order) if id(e) in directors)
        order[first:first] = early
    if late:
        last = max(i for i, e in enumerate(order) if id(e) in directors)
        order[last + 1 : last + 1] = late
    return [{k: v for k, v in e.items() if k != _LEGACY_PLACEMENT} if isinstance(e, dict) else e for e in order]


def _card_decision_columns(entry: Mapping[str, Any]) -> dict[str, Any]:
    """Read decision fields with defaults, leaving invalid rows for the Judge to report."""
    columns = {column: entry.get(column) for column in DECISION_COLUMNS}
    defaults = {"decision_type": "noul", "decision_resolution": "threshold", "decision_inject": DEFAULT_DECISION_INJECT}
    columns.update({column: value for column, value in defaults.items() if not columns[column]})
    return columns


async def cast_embedded_fragments(
    card: Mapping[str, Any] | None, cast_: TurnCast | None = None
) -> tuple[list[MoodFragmentRow], list[InteractiveFragmentRow], dict[str, str]]:
    """Load solo-card or cast fragments in roster order, visiting each card once.

    Shared by turn assembly and context estimates for prefix parity. The third
    return value maps interactive-fragment ids to contributing card ids.
    """
    moods, interactive = card_embedded_fragments(card)
    sources: dict[str, str] = {}
    if card and card.get("id"):
        sources.update({row["id"]: str(card["id"]) for row in interactive})
    if cast_ is None or not cast_.grouped:
        return moods, interactive, sources
    seen: set[str] = set()
    for member in cast_.members:
        if not member.card_id or member.card_id in seen:
            continue
        seen.add(member.card_id)
        member_moods, member_interactive = card_embedded_fragments(await get_character_card(member.card_id))
        moods.extend(member_moods)
        interactive.extend(member_interactive)
        for row in member_interactive:
            sources.setdefault(row["id"], member.card_id)
    return moods, interactive, sources


def merge_fragments_by_id(base: list, extra: Sequence[Mapping[str, Any]]) -> list:
    """Append *extra* to *base*, skipping ids already present. Globals win.

    The rule ``card_embedded_fragments`` states and every caller has to apply: a card can never hijack a user-configured
    fragment, and two cards naming the same id contribute it once.
    """
    seen = {fragment["id"] for fragment in base}
    for fragment in extra:
        if fragment["id"] not in seen:
            base.append(fragment)
            seen.add(fragment["id"])
    return base


async def _insert_character_card(db: aiosqlite.Connection, data: Mapping[str, Any], now: str) -> None:
    try:
        await db.execute(
            """INSERT INTO character_cards
                   (id, name, description, personality, scenario, first_mes, mes_example,
                    creator_notes, system_prompt, post_history_instructions, tags, creator,
                    character_version, alternate_greetings, avatar_b64, avatar_mime,
                    source_format, world_id, extensions, created_at, updated_at)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (
                data["id"],
                data["name"],
                data.get("description", ""),
                data.get("personality", ""),
                data.get("scenario", ""),
                data.get("first_mes", ""),
                data.get("mes_example", ""),
                data.get("creator_notes", ""),
                data.get("system_prompt", ""),
                data.get("post_history_instructions", ""),
                json.dumps(data.get("tags", [])),
                data.get("creator", ""),
                data.get("character_version", ""),
                json.dumps(data.get("alternate_greetings", [])),
                data.get("avatar_b64"),
                data.get("avatar_mime"),
                data.get("source_format", "manual"),
                data.get("world_id"),
                json.dumps(data["extensions"]) if data.get("extensions") else None,
                now,
                now,
            ),
        )
    except aiosqlite.IntegrityError as exc:
        raise ValueError(f"Character card with id {data['id']} already exists") from exc


async def create_character_card(data: dict, *, embedded_world: Mapping[str, Any] | None = None) -> CharacterCardRow:
    """Create a card and any new embedded World as one committed write."""
    now = datetime.now(UTC).isoformat()
    if embedded_world is None:
        async with get_db() as db:
            await _insert_character_card(db, data, now)
            await db.commit()
    else:
        async with immediate_tx() as db:
            rows = list(await db.execute_fetchall("SELECT id FROM worlds WHERE name = ? LIMIT 1", (embedded_world["name"],)))
            if rows:
                world_id = str(rows[0]["id"])
            else:
                world_id = await insert_world(db, embedded_world, now)
                entries = embedded_world.get("entries") or []
                for entry in entries:
                    await insert_entry(db, world_id, entry, now)
                if entries:
                    await bump_revision(db, world_id)
            await _insert_character_card(db, {**data, "world_id": world_id}, now)
    result = await get_character_card(data["id"])
    assert result is not None
    return result


async def insert_alternate_greeting_swipes(cid: str, alternate_greetings: list[str]) -> int:
    """Insert alternate greetings as sibling roots; return the inserted count.

    Store resolved content and raw inline-macro templates for rerolling until the first user message.
    """
    if not alternate_greetings:
        return 0
    async with get_db() as db:
        now = datetime.now(UTC).isoformat()
        count = 0
        for greeting in alternate_greetings:
            if greeting and greeting.strip():
                count += 1
                raw = greeting.strip()
                workflow_state = json.dumps({"macros": {"template": raw}}) if has_inline_macros(raw) else None
                await db.execute(
                    "INSERT INTO messages "
                    "(conversation_id, role, content, turn_index, parent_id, created_at, workflow_state) "
                    "VALUES (?, ?, ?, 0, NULL, ?, ?)",
                    (cid, "assistant", resolve_inline(raw), now, workflow_state),
                )
        if count:
            await db.commit()
        return count


async def reroll_unfrozen_greetings(cid: str) -> None:
    """Reroll root greeting templates until the first user message freezes them.

    Store both resolved content and the raw macros template; the NOT EXISTS
    guard preserves the last displayed resolution once a user message exists.
    """
    async with get_db() as db:
        greetings = list(
            await db.execute_fetchall(
                "SELECT id, json_extract(workflow_state, '$.macros.template') AS template "
                "FROM messages "
                "WHERE conversation_id = ? AND parent_id IS NULL "
                "  AND json_extract(workflow_state, '$.macros.template') IS NOT NULL "
                "  AND NOT EXISTS (SELECT 1 FROM messages WHERE conversation_id = ? AND role = 'user')",
                (cid, cid),
            )
        )
        for row in greetings:
            await db.execute("UPDATE messages SET content = ? WHERE id = ?", (resolve_inline(row["template"]), row["id"]))
        if greetings:
            await db.commit()


async def get_character_import_preview(card_id: str, embedded_name: str | None) -> dict[str, Any] | None:
    """Capture the replacement target and warning counts in one SQLite read snapshot."""
    rows = await select_rows(
        "SELECT c.world_id, w.id, w.name, w.content_revision, w.dynamic_enabled, "
        "(SELECT COUNT(*) FROM lorebook_entries e WHERE e.world_id = w.id AND e.entry_layer = 'dynamic') AS dynamic_entries, "
        "(SELECT COUNT(*) FROM lorebook_entries e WHERE e.world_id = w.id AND e.entry_layer = 'dynamic' AND e.archived = 1) AS archived_entries, "
        "(SELECT COUNT(*) FROM character_cards o WHERE o.world_id = w.id AND o.id != c.id) AS other_characters "
        "FROM character_cards c LEFT JOIN worlds w ON w.id = c.world_id WHERE c.id = ?",
        (card_id,),
    )
    if not rows:
        return None
    row = rows[0]
    replacement = None
    if embedded_name and row["id"] and row["name"] == embedded_name:
        replacement = {key: row[key] for key in ("id", "name", "content_revision", "dynamic_enabled")}
        replacement["dynamic_enabled"] = bool(replacement["dynamic_enabled"])
    return {
        "expected": {"world_id": row["world_id"], "replacement": replacement},
        **{key: row[key] if replacement else 0 for key in ("dynamic_entries", "archived_entries", "other_characters")},
    }


async def update_character_card(
    card_id: str,
    data: dict,
    *,
    expected: Mapping[str, Any] | None = None,
    replace_world: bool = False,
    embedded_world: Mapping[str, Any] | None = None,
    import_preview: Mapping[str, Any] | None = None,
) -> CharacterCardRow | None:
    """Update the card's allowlisted fields; ``None`` when there is no such card.

    With *expected*, the fields it names are compared and the update written in one transaction, and
    :class:`~backend.database.connection.StaleWrite` is raised if any changed since the caller read them.
    With *replace_world*, require the reviewed *import_preview*. Check its link and replacement World state in the same
    write transaction. A preview with no replacement preserves the World, even if its name now matches the uploaded book.
    """
    async with get_db() as db:
        if replace_world and expected is None:
            await db.execute("BEGIN IMMEDIATE")
        if expected is not None and not await check_expected(db, "character_cards", card_id, expected):
            return None
        if replace_world:
            if import_preview is None:
                raise ValueError("Character import requires a preview")
            rows = list(
                await db.execute_fetchall(
                    "SELECT c.world_id, w.id, w.name, w.content_revision, w.dynamic_enabled "
                    "FROM character_cards c LEFT JOIN worlds w ON w.id = c.world_id WHERE c.id = ?",
                    (card_id,),
                )
            )
            if not rows:
                return None
            data = dict(data)
            world_id = rows[0]["world_id"]
            if world_id != import_preview["world_id"]:
                raise StaleWrite(["world_id"])
            replacement = import_preview["replacement"]
            if replacement is not None:
                if (
                    any(rows[0][key] != replacement[key] for key in ("id", "name", "content_revision", "dynamic_enabled"))
                    or not embedded_world
                    or embedded_world.get("name") != replacement["name"]
                ):
                    raise StaleWrite(["world"])
                now = datetime.now(UTC).isoformat()
                await db.execute(
                    "UPDATE worlds SET dynamic_enabled = ?, updated_at = ? WHERE id = ?",
                    (bool(embedded_world.get("dynamic_enabled")), now, world_id),
                )
                await db.execute("DELETE FROM lorebook_entries WHERE world_id = ?", (world_id,))
                for entry in embedded_world.get("entries") or []:
                    await insert_entry(db, world_id, entry, now)
                await bump_revision(db, world_id)
            data["world_id"] = world_id
        allowed = [
            "name",
            "description",
            "personality",
            "scenario",
            "first_mes",
            "mes_example",
            "creator_notes",
            "system_prompt",
            "post_history_instructions",
            "creator",
            "character_version",
            "source_format",
            "world_id",
            "persona_lock_id",
        ]
        sets, vals = build_set_clause(allowed, data)
        # JSON fields
        if "tags" in data:
            encoded_tags = json.dumps(data["tags"])
            # The edit form submits the current tag list even when only another field changed. SQLite evaluates every SET
            # expression against the pre-update row, so these CASEs revoke ownership only for a real tag change, not for that
            # routine round-trip.
            sets.extend(
                [
                    "auto_tag_vocab_hash = CASE WHEN tags = ? THEN auto_tag_vocab_hash ELSE '' END",
                    "auto_tag_card_updated_at = CASE WHEN tags = ? THEN auto_tag_card_updated_at ELSE '' END",
                ]
            )
            vals.extend([encoded_tags, encoded_tags])
            sets.append("tags = ?")
            vals.append(encoded_tags)
        if "alternate_greetings" in data:
            sets.append("alternate_greetings = ?")
            vals.append(json.dumps(data["alternate_greetings"]))
        if "extensions" in data:
            sets.append("extensions = ?")
            vals.append(json.dumps(data["extensions"]))
        # Avatar
        if "avatar_b64" in data:
            sets.append("avatar_b64 = ?")
            vals.append(data["avatar_b64"])
            sets.append("avatar_mime = ?")
            vals.append(data.get("avatar_mime"))
            await db.execute("DELETE FROM character_avatar_focus WHERE character_card_id = ?", (card_id,))

        if sets:
            sets.append("updated_at = ?")
            vals.append(datetime.now(UTC).isoformat())
            vals.append(card_id)
            await db.execute(
                f"UPDATE character_cards SET {', '.join(sets)} WHERE id = ?",  # nosec B608 -- cols from a hardcoded allowlist, values parameterised
                vals,
            )
            await db.commit()
    return await get_character_card(card_id)


# The stored profile's fields, in render order. One tuple so the writer below and every reader agree on the key set: a field
# added here without a matching writer key would render nothing, and a writer key missing here would be stored and never shown.
_PROFILE_FIELDS = (("Appearance", "appearance"), ("Role", "role"))


def render_public_profile(profile: Mapping[str, Any] | None) -> str:
    """Render a stored public profile as prompt lines."""
    if not isinstance(profile, Mapping):
        return ""
    lines = []
    for label, key in _PROFILE_FIELDS:
        value = profile.get(key)
        if isinstance(value, str) and value.strip():
            lines.append(f"{label}: {value.strip()}")
    return "\n".join(lines)


async def set_public_profile(card_id: str, appearance: str, role: str) -> CharacterCardRow | None:
    """Merge only ``extensions.orb.public_profile`` and preserve every sibling key."""
    card = await get_character_card(card_id)
    if not card:
        return None
    extensions = dict(card.get("extensions") or {})
    orb = dict(extensions.get("orb") or {}) if isinstance(extensions.get("orb"), dict) else {}
    orb["public_profile"] = {"appearance": appearance, "role": role}
    extensions["orb"] = orb
    return await update_character_card(card_id, {"extensions": extensions})


async def sync_conversations_for_card(card_id: str, card: Mapping[str, Any], old_name: str | None = None) -> None:
    """Propagate mutable card fields to all conversations linked to this card.

    Only syncs fields that are denormalised onto the conversation row and affect prompt-building at runtime. first_mes is
    excluded because it has already been materialised as a message in the conversation tree.

    If ``old_name`` is provided, conversation titles that still match the old name are updated to the new name so they don't
    become stale.
    """
    async with get_db() as db:
        await db.execute(
            """UPDATE conversations
               SET character_name = ?,
                   character_scenario = ?,
                   post_history_instructions = ?
               WHERE character_card_id = ?""",
            (card.get("name", ""), card.get("scenario", ""), card.get("post_history_instructions", ""), card_id),
        )
        if old_name is not None:
            await db.execute(
                """UPDATE conversations
                   SET title = ?
                   WHERE character_card_id = ? AND title = ?
                     AND (SELECT COUNT(*) FROM messages WHERE conversation_id = conversations.id) <= 1""",
                (card.get("name", ""), card_id, old_name),
            )
        await db.commit()


async def delete_character_card(card_id: str, delete_conversations: bool, *, idle_guard: Callable) -> bool:
    """Delete a card; *idle_guard* refuses its busy chats and fences them until commit."""
    chats = "FROM conversations WHERE character_card_id = ? OR id IN (SELECT conversation_id FROM group_members WHERE character_card_id = ?)"
    async with AsyncExitStack() as fence, immediate_tx() as db:
        rows = await db.execute_fetchall(f"SELECT id, title {chats}", (card_id, card_id))  # nosec B608 -- constant fragment
        fence.enter_context(idle_guard([dict(row) for row in rows]))
        if delete_conversations:
            await db.execute(f"DELETE {chats}", (card_id, card_id))  # nosec B608 -- constant fragment
        # When keeping conversations, character_card_id is intentionally left as-is. The dangling reference acts as a
        # pending-relink marker: re-importing the same card (which produces the same stable ID) restores the association
        # automatically. a missing card resolves to an empty character context.
        cur = await db.execute("DELETE FROM character_cards WHERE id = ?", (card_id,))
        await db.commit()
        return cur.rowcount > 0


async def get_character_usage(card_id: str) -> dict[str, int]:
    """Return solo and active/historical group conversation usage counts."""
    rows = await select_rows(
        """SELECT
                     (SELECT COUNT(*) FROM conversations WHERE character_card_id = ?) AS solo,
                     (SELECT COUNT(DISTINCT conversation_id) FROM group_members
                      WHERE character_card_id = ? AND active = 1) AS active_groups,
                     (SELECT COUNT(DISTINCT conversation_id) FROM group_members
                      WHERE character_card_id = ? AND active = 0) AS historical_groups""",
        (card_id, card_id, card_id),
    )
    row = rows[0]
    return {"solo": int(row[0]), "active_groups": int(row[1]), "historical_groups": int(row[2])}


async def get_card_activity(card_ids: Sequence[str]) -> dict[str, dict[str, int | str | None]]:
    """Return conversation counts and most-recent use for a set of cards.

    This is a general card query rather than duplicate-finder plumbing: the compare surface needs it today, and a future
    field-level merge will need the same keeper-selection evidence. Group participation includes historical slots because a card
    can matter to old conversation context even after it stopped being active in a group.
    """
    ids = list(dict.fromkeys(card_id for card_id in card_ids if card_id))
    if not ids:
        return {}
    placeholders = ", ".join("?" for _ in ids)
    rows = await select_rows(
        f"""SELECT c.id,
                           (SELECT COUNT(*) FROM conversations AS solo
                            WHERE solo.character_card_id = c.id) AS solo,
                           (SELECT COUNT(DISTINCT gm.conversation_id) FROM group_members AS gm
                            WHERE gm.character_card_id = c.id AND gm.active = 1) AS active_groups,
                           (SELECT COUNT(DISTINCT gm.conversation_id) FROM group_members AS gm
                            WHERE gm.character_card_id = c.id AND gm.active = 0) AS historical_groups,
                           (SELECT COUNT(DISTINCT gm.conversation_id) FROM group_members AS gm
                            WHERE gm.character_card_id = c.id) AS groups,
                           (SELECT MAX(used_at) FROM (
                                SELECT COALESCE(solo.last_accessed_at, solo.updated_at, solo.created_at) AS used_at
                                FROM conversations AS solo WHERE solo.character_card_id = c.id
                                UNION ALL
                                SELECT COALESCE(grouped.last_accessed_at, grouped.updated_at, grouped.created_at) AS used_at
                                FROM group_members AS gm
                                JOIN conversations AS grouped ON grouped.id = gm.conversation_id
                                WHERE gm.character_card_id = c.id
                            )) AS last_used_at
                    FROM character_cards AS c
                    WHERE c.id IN ({placeholders})""",  # nosec B608 -- placeholders arise only from a local id list
        ids,
    )
    result: dict[str, dict[str, int | str | None]] = {}
    for row in rows:
        solo = int(row["solo"])
        active_groups = int(row["active_groups"])
        historical_groups = int(row["historical_groups"])
        groups = int(row["groups"])
        result[str(row["id"])] = {
            "solo": solo,
            "active_groups": active_groups,
            "historical_groups": historical_groups,
            "total": solo + groups,
            "last_used_at": str(row["last_used_at"]) if row["last_used_at"] is not None else None,
        }
    return result


async def get_character_avatar(card_id: str) -> tuple[bytes, str] | None:
    """Returns (image_bytes, mime_type) or None."""
    rows = await select_rows("SELECT avatar_b64, avatar_mime FROM character_cards WHERE id = ?", (card_id,))
    if not rows or not rows[0]["avatar_b64"]:
        return None
    return base64.b64decode(rows[0]["avatar_b64"]), rows[0]["avatar_mime"]


async def get_workflow_character_state(character_id: str, workflow_id: str) -> dict | None:
    """Return the workflow's slot on this character, or None if card missing or slot empty."""
    return await get_workflow_slot("character_cards", "id", character_id, workflow_id)


async def set_workflow_character_state(character_id: str, workflow_id: str, payload: dict | None) -> None:
    """Atomic per-slot write via SQLite JSON1. payload=None removes the slot;
    empty dict stores {}. No-op if card missing (UPDATE matches zero rows).

    Caller must hold backend.core.locks.workflow_character_state_lock(character_id,
    workflow_id) across the read-then-write the payload was computed from.
    """
    await set_workflow_slot("character_cards", "id", character_id, workflow_id, payload)
