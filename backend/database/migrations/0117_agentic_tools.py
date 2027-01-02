"""Agentic fragments name their tools, in place of one of three presets that could only look things up."""

from __future__ import annotations

import hashlib
import json
import sqlite3

from ..seeds import CANON_LOOKUP_INSTRUCTIONS, LONG_MEMORY_INSTRUCTIONS

_CHAT = ["search_messages", "read_messages"]
_PRESETS = {
    "this_chat": {"tools": _CHAT, "chats": "this_chat", "search_first": True},
    "character_chats": {"tools": _CHAT, "chats": "character_chats", "search_first": True},
    "web": {"tools": ["search_web", "read_web_page"], "chats": "this_chat", "search_first": False},
}
# The seeded tasks named an argument that is gone: each by its hash, with the text that takes its place. One the user rewrote is kept.
_SEEDED = {
    "a416f091fd5f1f3b9e3d38fce2af33505c1d65cab40bbdc88893288aaf829673": LONG_MEMORY_INSTRUCTIONS,
    "6cc0480c034265f00ee3a3c8e9aaab5056266308cbe0114e833dd536406a5c6a": CANON_LOOKUP_INSTRUCTIONS,
}


def migrate(conn: sqlite3.Connection) -> None:
    if "agentic" not in {row[1] for row in conn.execute("PRAGMA table_info(interactive_fragments)")}:
        return
    rows = conn.execute("SELECT rowid, description, agentic FROM interactive_fragments WHERE agentic IS NOT NULL").fetchall()
    for rowid, description, raw in rows:
        try:
            settings = json.loads(raw)
        except ValueError:
            continue
        preset = _PRESETS.get(settings.pop("toolset", None)) if isinstance(settings, dict) else None
        if preset is None:
            continue
        description = _SEEDED.get(hashlib.sha256(description.encode()).hexdigest(), description)
        conn.execute(
            "UPDATE interactive_fragments SET agentic = ?, description = ? WHERE rowid = ?",
            (json.dumps({**settings, **preset}, ensure_ascii=False), description, rowid),
        )
