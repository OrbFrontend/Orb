"""Add Long Memory and Canon Lookup, switched off, to every profile that has no fragment of that id. They come without a grant."""

from __future__ import annotations

import json
import sqlite3

from ..seeds import SEED_INTERACTIVE_FRAGMENTS

_COLUMNS = ("id", "label", "description", "field_type", "required", "enabled", "injection_label", "sort_order")
_COLUMNS += ("state_inject", "agentic")


def migrate(conn: sqlite3.Connection) -> None:
    columns = {row[1] for row in conn.execute("PRAGMA table_info(interactive_fragments)")}
    if not {"profile_id", "agentic"} <= columns:
        return
    for seed in SEED_INTERACTIVE_FRAGMENTS:
        if seed["id"] not in ("long_memory", "canon_lookup"):
            continue
        values = [json.dumps(seed[key], ensure_ascii=False) if key == "agentic" else seed[key] for key in _COLUMNS]
        added = conn.execute(
            f"INSERT INTO interactive_fragments (profile_id, {', '.join(_COLUMNS)}) "  # nosec B608 -- module literals
            f"SELECT p.id, {', '.join('?' * len(_COLUMNS))} FROM profiles p WHERE NOT EXISTS "
            "(SELECT 1 FROM interactive_fragments f WHERE f.profile_id = p.id AND f.id = ?)",
            (*values, seed["id"]),
        ).rowcount
        print(f"[migrations] 0116: added {seed['label']} to {added} profile(s)")
