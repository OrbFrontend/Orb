#!/usr/bin/env python3
"""Build docs/assets/curated-fragments.db, the backup file that docs/features/curated-fragments.md offers for download.

Run it after changing a fragment below, and change the page to match. The file is exported from a new database, so it holds
nothing of this machine's. An Orb older than the newest migration refuses it, so leave it alone when no fragment changed.
"""

from __future__ import annotations

import asyncio
import shutil
import sys
import tempfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT))

from backend.core import AGENTIC_DEFAULTS, agentic_definition_errors  # noqa: E402
from backend.core.prompt_layout import DEFAULT_LAYOUT_ID  # noqa: E402
from backend.database import connection, create_interactive_fragment, init_db  # noqa: E402
from backend.features import backups  # noqa: E402

OUTPUT = ROOT / "docs" / "assets" / "curated-fragments.db"
NAME = "Curated fragments"

# All arrive switched off, so the user picks. The ids are the keys an import matches on: keep them.
FRAGMENTS = [
    {
        "id": "long_memory",
        "label": "Long Memory",
        "description": (
            "Find what the user's new message touches that was settled earlier: in other chats with {{char}}, or in parts of "
            "this chat not shown here. It may name a person, place or object that has a history, or start something that an "
            "earlier promise, secret, fear, injury or habit would change.\n\n"
            "Hand over a fact only if {{char}} would react differently to this very message for knowing it. Say who, what and "
            "where in one or two sentences, with the detail that matters now, and name the messages it comes from. Use only "
            "what they state: never guess, and never fill a gap yourself.\n\n"
            "Most messages touch nothing: small talk, a gesture, a joke, arriving, sitting down, the weather. Then hand over "
            "nothing. Do the same when a fact is merely interesting, describes {{char}} in general, or might only matter later, "
            "and when two searches with different words found nothing that fits."
        ),
        "field_type": "agentic",
        "injection_label": "From earlier chats",
        "sort_order": -90,
        "state_inject": "writer",
        "agentic": {**AGENTIC_DEFAULTS, "tools": ["chats"]},
    },
    {
        "id": "canon_lookup",
        "label": "Canon Lookup",
        "description": (
            "Check the facts of a name, place, object or event from a published work, from history or from the real world that "
            "the user's new message turns on, so that the reply gets them right. Search for the name and the work it is from, "
            "never for what happens in this chat.\n\n"
            "Hand over the two or three facts the reply needs, in plain words, and name the pages they come from. Use only what "
            "the pages state. Where they disagree, say which version it is.\n\n"
            "Hand over nothing when nothing in the message comes from outside this chat, when it is common knowledge, or when "
            "the pages do not settle it."
        ),
        "field_type": "agentic",
        "injection_label": "Looked up on the web",
        "sort_order": -80,
        "state_inject": "writer",
        "agentic": {**AGENTIC_DEFAULTS, "tools": ["web"]},
    },
    {
        "id": "considerations",
        "label": "Considerations",
        "description": (
            "Other subtle, tangential details and considerations about the setting and lore that will make the next scene more "
            "faithful and realistic. Recall from your training data rather than the existing context."
        ),
        "field_type": "string",
        "required": True,
        "injection_label": "Other considerations",
        # Ahead of the built-in Next Event, which can then build on it.
        "sort_order": 2,
    },
    {
        "id": "fun_addition",
        "label": "Fun",
        "description": (
            "A little extra detail to spice things up and make the next reply more fun and charming. E.g. "
            '"This is an opportunity to sneak cat-related puns into the narration"'
        ),
        "field_type": "string",
        "injection_label": "To spice things up",
        "sort_order": 18,
    },
]


async def _fill() -> None:
    await init_db()
    async with connection.get_db() as db:
        await db.execute("DELETE FROM interactive_fragments")
        await db.execute("DELETE FROM mood_fragments")
        # The file's profile keeps the built-in one's id, which Apply preselects wherever that profile still exists.
        await db.execute("UPDATE profiles SET name = ? WHERE id = ?", (NAME, DEFAULT_LAYOUT_ID))
        await db.commit()
    for fragment in FRAGMENTS:
        if fragment["field_type"] == "agentic" and (errors := agentic_definition_errors(fragment)):
            raise SystemExit(f"{fragment['id']}: {'; '.join(errors)}")
        await create_interactive_fragment({**fragment, "enabled": False}, DEFAULT_LAYOUT_ID)


def main() -> None:
    with tempfile.TemporaryDirectory() as folder:
        connection.DB_PATH = str(Path(folder) / "app.db")
        asyncio.run(_fill())
        name = backups.build_preset([], True, NAME, profiles={DEFAULT_LAYOUT_ID: ["fragments"]})
        shutil.copyfile(backups.library_path(name), OUTPUT)
    print(f"{OUTPUT.relative_to(ROOT)}: {len(FRAGMENTS)} fragments, {OUTPUT.stat().st_size // 1024} KB")


if __name__ == "__main__":
    main()
