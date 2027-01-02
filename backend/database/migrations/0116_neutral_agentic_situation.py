"""The default Situation of an agentic fragment no longer says the message is unanswered: a fragment may run after the reply."""

from __future__ import annotations

import json
import sqlite3

_OLD = "Recent messages:\n{{recent_history}}\n\nThe user's new message, not answered yet:\n{{last_message}}"
_NEW = "Recent messages:\n{{recent_history}}\n\nThe user's new message:\n{{last_message}}"


def migrate(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(interactive_fragments)")}
    if "agentic" not in columns:
        return
    rows = conn.execute("SELECT rowid, agentic FROM interactive_fragments WHERE agentic IS NOT NULL").fetchall()
    for rowid, raw in rows:
        try:
            settings = json.loads(raw)
        except ValueError:
            continue
        if isinstance(settings, dict) and settings.get("situation") == _OLD:
            text = json.dumps({**settings, "situation": _NEW}, ensure_ascii=False)
            conn.execute("UPDATE interactive_fragments SET agentic = ? WHERE rowid = ?", (text, rowid))
