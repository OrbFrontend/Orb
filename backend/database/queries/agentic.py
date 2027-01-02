"""What the user allowed agentic fragments to do on this machine. A profile's rows; a grant names one definition by its digest."""

from __future__ import annotations

from datetime import UTC, datetime

import aiosqlite

from ...core import definition_digest, parse_agentic_fragment
from ..connection import immediate_tx, select_rows
from .active_profile import get_active_profile_id
from .interactive_fragments import decoded_fragment


async def get_agentic_grants(profile_id: str | None = None) -> dict[str, str]:
    """The digest each of the profile's fragments was allowed to run as, by fragment id."""
    profile_id = profile_id or await get_active_profile_id()
    rows = await select_rows(
        "SELECT fragment_id, definition_digest FROM agentic_grants WHERE owner_kind = 'profile' AND owner_id = ?",
        (profile_id,),
    )
    return {row["fragment_id"]: row["definition_digest"] for row in rows}


async def grant_agentic_fragment(fid: str, digest: str, profile_id: str | None = None) -> bool:
    """Record the user's permission for fragment *fid* to run as the definition they were shown, named by its *digest*.

    ``False``, with nothing recorded, when that is not its definition now. No other write grants: a saved, imported or switched on
    fragment waits for this.
    """
    profile_id = profile_id or await get_active_profile_id()
    async with immediate_tx() as db:
        rows = list(
            await db.execute_fetchall("SELECT * FROM interactive_fragments WHERE profile_id = ? AND id = ?", (profile_id, fid))
        )
        fragment = parse_agentic_fragment(decoded_fragment(rows[0])) if rows else None
        if fragment is None or definition_digest(fragment) != digest:
            return False
        await db.execute(
            "INSERT INTO agentic_grants (owner_kind, owner_id, fragment_id, definition_digest, granted_at) "
            "VALUES ('profile', ?, ?, ?, ?) ON CONFLICT(owner_kind, owner_id, fragment_id) "
            "DO UPDATE SET definition_digest = excluded.definition_digest, granted_at = excluded.granted_at",
            (profile_id, fid, digest, datetime.now(UTC).isoformat()),
        )
        return True


async def drop_agentic_grants(db: aiosqlite.Connection, profile_id: str) -> None:
    """Forget every grant of a profile whose fragments are going, inside the caller's transaction."""
    await db.execute("DELETE FROM agentic_grants WHERE owner_kind = 'profile' AND owner_id = ?", (profile_id,))
