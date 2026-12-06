"""Restore the Length Guard's rewrite guidance on seeded fragments that still have the stock 0105 description."""

from __future__ import annotations

import re
import sqlite3

_OLD_DESCRIPTION = re.compile(
    r"The reply fails a length check: \{\{condition\}\}\. Rewrite it so the check passes, in at most (-?[0-9]+) "
    r"paragraphs, keeping its story beats, the meaning of every line of dialogue, its voice and markup\. Do not cut it off\."
)
_DESCRIPTION = (
    "The draft is too long. Shorten it to the word limit shown below and use at most {paragraphs} paragraphs.\n{{{{condition}}}}\n\n"
    "Preserve the author's voice, vocabulary, creative word choices and all key story beats. Vary sentence starters. "
    "Cut repetition and condense comma-separated adjectives into stronger, more precise words "
    "(for example, “old, ruined building” becomes “decrepit building”). "
    "Keep the meaning of each line of dialogue and preserve its markup. Maintain coherence and narrative flow."
)


def migrate(conn: sqlite3.Connection) -> None:
    if not conn.execute("PRAGMA table_info(interactive_fragments)").fetchone():
        return
    rows = conn.execute(
        "SELECT profile_id, id, description FROM interactive_fragments WHERE field_type = 'rewrite' "
        "AND (id = 'length_guard' OR id GLOB 'length_guard_[0-9]*')"
    ).fetchall()
    for profile_id, fid, description in rows:
        if match := _OLD_DESCRIPTION.fullmatch(description):
            conn.execute(
                "UPDATE interactive_fragments SET description = ? WHERE profile_id = ? AND id = ?",
                (_DESCRIPTION.format(paragraphs=match[1]), profile_id, fid),
            )
    conn.commit()
