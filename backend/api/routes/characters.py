"""Character-card CRUD, import/export, and external-source proxy routes."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import logging
import uuid
import zipfile
from typing import Annotated, Any, Literal

from fastapi import APIRouter, File, Form, HTTPException, Request, UploadFile
from fastapi.responses import Response

from ...core import scrub_log
from ...database import (
    AVATAR_FOCUS_MANUAL,
    StaleWrite,
    apply_detected_avatar_focus,
    clear_avatar_focus,
    create_character_card,
    delete_character_card,
    delete_character_expressions,
    get_avatar_version,
    get_card_source_auth,
    get_character_avatar,
    get_character_card,
    get_character_expression,
    get_character_import_preview,
    get_character_usage,
    get_lorebook_entries,
    get_settings,
    get_user_persona,
    get_world,
    list_avatar_versions,
    list_character_cards,
    list_expression_labels,
    set_card_source_auth,
    set_character_expressions,
    set_manual_avatar_focus,
    set_public_profile,
    sync_conversations_for_card,
    update_character_card,
    upgrade_card_fragment_types,
)
from ...database.models import AvatarVersionRow
from ...features.cards import (
    AUTO_FOCUS_STAMP,
    FOCUS_FEATURE,
    THUMB_EDGE,
    avatar_thumbnail,
    detect_focus,
    draft_card_profile,
    focus_ready,
)
from ...features.cards import downloader as card_downloader
from ...features.cards import expressions as card_expressions
from ...features.cards import parsing as tavern_cards
from ...features.lorebook import lorebook_to_book, normalise_lorebook_entry, project_lorebook_view
from ...inference import agent_lane_from_settings, client_from_settings
from ...pipeline import card_macros
from ...prompting import pass_reasoning
from ..deps import cached_image_response, idle_chats_guard, image_not_modified, profile_draft_failures, rows_response
from ..schemas import (
    AvatarFocusUpdate,
    CardSourceLoginRequest,
    CharacterCardCreate,
    CharacterCardImport,
    CharacterCardUpdate,
    ImportUrlRequest,
    PublicProfilePayload,
)

logger = logging.getLogger(__name__)

router = APIRouter()

_MAX_EXPRESSION_UPLOAD = 50 * 1024 * 1024
_MAX_CARD_UPLOAD = 50 * 1024 * 1024


@router.get("/api/characters")
async def api_list_characters():
    """The cards without bodies; ``avatar_thumb`` names the thumbnail's current version for its ``?v=``."""
    cards, versions = await asyncio.gather(list_character_cards(), list_avatar_versions(FOCUS_FEATURE))
    ready = await asyncio.to_thread(focus_ready) if versions else False
    for card in cards:
        card_id = card.get("id", "")
        current = versions.get(card_id)
        if current is not None:
            card["avatar_thumb"] = _thumb_version(card_id, current, _focus_source(current, ready)[0])
    return rows_response(cards)


@router.post("/api/characters")
async def api_create_character(data: CharacterCardCreate):
    card_data = data.model_dump()
    card_data["id"] = card_data.get("id") or str(uuid.uuid4())
    card_data["source_format"] = card_data.get("source_format") or "manual"

    character_book = card_data.pop("character_book", None)
    embedded_world = None
    if character_book and not card_data.get("world_id"):
        entries = character_book.get("entries") or []
        if isinstance(entries, dict):
            entries = list(entries.values())
        book_ext = character_book.get("extensions")
        orb_ext = book_ext.get("orb") if isinstance(book_ext, dict) else None
        # An `orb` block marks a book Orb exported, so materialize it even with no entries: an empty Dynamic World is a real
        # link whose lore the Agent writes during play. A foreign card's vestigial `entries: []` still imports nothing.
        if entries or isinstance(orb_ext, dict):
            book_name = character_book.get("name") or card_data["name"]
            embedded_world = {
                "name": book_name,
                "dynamic_enabled": bool(orb_ext.get("dynamic_enabled")) if isinstance(orb_ext, dict) else False,
                "entries": [normalise_lorebook_entry(item) for item in entries if isinstance(item, dict)],
            }

    try:
        created = await create_character_card(card_data, embedded_world=embedded_world)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e

    # Auto-import an embedded expression pack (chub extension) so cards imported from the internet -- or from a PNG that carries
    # one -- arrive with their sprites, no manual zip upload. Best-effort: a no-op for cards without a pack.
    imgs = await card_expressions.fetch_embedded_expressions(card_data)
    if imgs:
        await set_character_expressions(card_data["id"], imgs)

    return created


async def _parse_character_upload(file: UploadFile, source_id: str | None = None) -> dict:
    """Validate and parse the shared PNG/JSON upload format without persistence."""
    if not file.filename or not file.filename.lower().endswith((".png", ".json")):
        raise HTTPException(status_code=400, detail="Only .png and .json character card files are supported")

    content = await file.read(_MAX_CARD_UPLOAD + 1)
    if len(content) > _MAX_CARD_UPLOAD:
        raise HTTPException(status_code=413, detail="Character card exceeds 50 MB")

    try:
        return tavern_cards.parse_upload(content, file.filename, source_id=source_id)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to parse tavern card")
        raise HTTPException(status_code=400, detail=f"Failed to parse character card: {e}") from e


@router.post("/api/characters/import")
async def api_import_character(
    file: Annotated[UploadFile, File(...)], source_id: Annotated[str | None, Form(max_length=300)] = None
):
    """Parse a V1–V3 character card from a PNG or JSON upload for a new import.

    *source_id* names the card on the site a browser fetched it from, for a site that builds its PNG on each download.
    """
    return await _parse_character_upload(file, source_id)


async def _source_token(source: str) -> str | None:
    """The saved session for a source. A stale one is harmless: the site answers it as it would a guest."""
    auth = await get_card_source_auth(source)
    return auth["token"] if auth else None


def _account_state(username: str | None = None, *, expired: bool = False, supported: bool = True) -> dict:
    return {"supported": supported, "username": username, "expired": expired}


@router.get("/api/characters/browse")
async def api_browse_characters(source: str = "characterhub", q: str = "", page: int = 1):
    """Proxy external character-card search providers (avoids browser CORS)."""
    return await card_downloader.browse(source, q, page, token=await _source_token(source))


@router.get("/api/characters/randomize")
async def api_randomize_characters(source: str = "characterhub", q: str = ""):
    """Return a randomized selection from a source that supports randomize."""
    return await card_downloader.randomize(source, q, token=await _source_token(source))


@router.get("/api/characters/sources/{source}/account")
async def api_card_source_account(source: str):
    """Who this machine is signed in to a card site as. ``expired`` means a saved login the site no longer accepts; it is
    dropped, so the next browse is a guest's. A site that cannot be reached keeps the login and reports it as signed in.
    """
    if not card_downloader.supports_login(source):
        return _account_state(supported=False)
    auth = await get_card_source_auth(source)
    if auth is None:
        return _account_state()
    try:
        username = await card_downloader.account(source, auth["token"])
    except HTTPException:
        return _account_state(auth["username"])
    if username is None:
        await set_card_source_auth(source, None)
        return _account_state(expired=True)
    return _account_state(username or auth["username"])


@router.post("/api/characters/sources/{source}/login")
async def api_card_source_login(source: str, req: CardSourceLoginRequest):
    """Sign in to a card site and save its session token; the password is not kept."""
    auth = await card_downloader.login(source, req.username.strip(), req.password)
    await set_card_source_auth(source, auth)
    return _account_state(auth["username"])


@router.post("/api/characters/import-url")
async def api_import_character_url(req: ImportUrlRequest):
    """Download a character card from an external source and run it through the
    same parse pipeline as /api/characters/import."""
    return await card_downloader.download_card(req.source, req.full_path, req.detail)


@router.get("/api/characters/{card_id}")
async def api_get_character(card_id: str):
    card = await get_character_card(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Character card not found")
    return card


@router.post("/api/characters/{card_id}/public-profile/generate")
async def api_generate_public_profile(card_id: str):
    """Return an editable draft; generation never overwrites the card.

    Raises rather than degrading: a plausible-looking profile built from the card's description under a "Draft ready" toast is
    worse than an error, because it is indistinguishable from a real answer.
    """
    card = await get_character_card(card_id)
    if not card:
        raise HTTPException(status_code=404, detail="Character card not found")
    settings = await get_settings()
    client = client_from_settings(settings)
    agent_client, model = agent_lane_from_settings(settings, writer_client=client)
    with profile_draft_failures(f"Public-profile generation for card {scrub_log(card_id)!r}"):
        reasoning = pass_reasoning(settings, "director", await card_macros(card, settings))
        return await draft_card_profile(agent_client, model or "", card, settings=settings, reasoning=reasoning)


@router.put("/api/characters/{card_id}/public-profile")
async def api_save_public_profile(card_id: str, data: PublicProfilePayload):
    card = await set_public_profile(card_id, data.appearance, data.role)
    if not card:
        raise HTTPException(status_code=404, detail="Character card not found")
    return (card.get("extensions") or {}).get("orb", {}).get("public_profile", {})


@router.put("/api/characters/{card_id}")
async def api_update_character(card_id: str, data: CharacterCardUpdate):
    old_card = await get_character_card(card_id)
    update_data = data.model_dump(exclude_none=True)
    # world_id can be explicitly set to None to unlink; preserve it via model_fields_set
    if "world_id" in data.model_fields_set:
        update_data["world_id"] = data.world_id
    # persona_lock_id likewise: an explicit null clears the character lock
    if "persona_lock_id" in data.model_fields_set:
        # Migrated DBs carry no FK on the ALTER-added persona_lock_id column,
        # so the API is the only guard against locking to a missing persona.
        if data.persona_lock_id is not None and not await get_user_persona(data.persona_lock_id):
            raise HTTPException(status_code=400, detail="Persona not found")
        update_data["persona_lock_id"] = data.persona_lock_id
    result = await update_character_card(card_id, update_data)
    if not result:
        raise HTTPException(status_code=404, detail="Character card not found")
    old_name = old_card.get("name") if old_card and "name" in update_data else None
    await sync_conversations_for_card(card_id, result, old_name=old_name)
    return result


@router.post("/api/characters/{card_id}/import")
async def api_upload_character_replacement(card_id: str, file: Annotated[UploadFile, File(...)]):
    """Parse a replacement and capture its linked World snapshot and warning counts, without writing anything."""
    card = await _parse_character_upload(file)
    preview = await get_character_import_preview(card_id, (card.get("character_book") or {}).get("name"))
    if preview is None:
        raise HTTPException(status_code=404, detail="Character card not found")
    card["import_preview"] = preview
    return card


@router.put("/api/characters/{card_id}/import")
async def api_replace_character(card_id: str, data: CharacterCardImport):
    """Save only against the linked World and replacement state reviewed in the preview."""
    old_card = await get_character_card(card_id)
    if not old_card:
        raise HTTPException(status_code=404, detail="Character card not found")
    card_data = data.model_dump(exclude={"id", "world_id", "character_book", "preview"})
    # JSON cards have no avatar; keep the existing image unless the upload supplies a replacement.
    if data.avatar_b64 is None:
        card_data.pop("avatar_b64")
        card_data.pop("avatar_mime")
    card_data["source_format"] = data.source_format or "manual"
    card_data["extensions"] = data.extensions or {}
    embedded_world = None
    if data.character_book is not None:
        book = data.character_book
        entries = book.get("entries") or []
        if isinstance(entries, dict):
            entries = list(entries.values())
        extensions = book.get("extensions") or {}
        orb = extensions.get("orb") or {}
        embedded_world = {
            "name": book.get("name"),
            "dynamic_enabled": bool(orb.get("dynamic_enabled")),
            "entries": [normalise_lorebook_entry(item) for item in entries if isinstance(item, dict)],
        }
    try:
        result = await update_character_card(
            card_id, card_data, replace_world=True, embedded_world=embedded_world, import_preview=data.preview.model_dump()
        )
    except StaleWrite as e:
        raise HTTPException(
            status_code=409,
            detail="The linked lorebook changed since preview. Your draft has been kept. Choose Update again to review the current lorebook before saving.",
        ) from e
    if not result:
        raise HTTPException(status_code=404, detail="Character card not found")
    await sync_conversations_for_card(card_id, result, old_name=old_card.get("name"))
    return result


@router.delete("/api/characters/{card_id}")
async def api_delete_character(card_id: str, delete_conversations: bool = False):
    if not await delete_character_card(card_id, delete_conversations, idle_guard=idle_chats_guard):
        raise HTTPException(status_code=404, detail="Character card not found")
    return {"ok": True}


@router.get("/api/characters/{card_id}/usage")
async def api_character_usage(card_id: str):
    if not await get_character_card(card_id):
        raise HTTPException(status_code=404, detail="Character card not found")
    return await get_character_usage(card_id)


@router.get("/api/characters/{card_id}/avatar")
async def api_get_avatar(card_id: str, request: Request):
    result = await get_character_avatar(card_id)
    if not result:
        raise HTTPException(status_code=404, detail="No avatar found")
    image_bytes, mime_type = result
    return cached_image_response(image_bytes, mime_type, request)


FocusSource = Literal["manual", "auto", ""]


def _focus_source(current: AvatarVersionRow, detector_ready: bool) -> tuple[FocusSource, bool]:
    """Who picks the thumbnail's square (the user, the head detector, or "" for the center) and whether the stored focus is it."""
    if current["focus_stamp"] == AVATAR_FOCUS_MANUAL:
        return "manual", True
    if not current["detector_enabled"] or not detector_ready:
        return "", False
    return "auto", current["focus_stamp"] == AUTO_FOCUS_STAMP


async def _current_focus_source(current: AvatarVersionRow) -> tuple[FocusSource, bool]:
    """``_focus_source``, checking the detector only when the answer depends on it."""
    needs_detector = current["focus_stamp"] != AVATAR_FOCUS_MANUAL and current["detector_enabled"]
    return _focus_source(current, bool(needs_detector) and await asyncio.to_thread(focus_ready))


def _thumb_version(card_id: str, current: AvatarVersionRow, source: FocusSource) -> str:
    """A name for the thumbnail's bytes: its edge, the avatar's version, and who picks its square."""
    focus_tag = f"manual:{current['focus']}" if source == "manual" else AUTO_FOCUS_STAMP if source else ""
    version = f"{THUMB_EDGE}:{card_id}:{current['updated_at']}:{focus_tag}".encode()
    return hashlib.md5(version, usedforsecurity=False).hexdigest()


@router.get("/api/characters/{card_id}/avatar/thumb")
async def api_get_avatar_thumb(card_id: str, request: Request):
    """The avatar as a small square for list surfaces; the full image stays at ``/avatar``.

    The square is the user's focus, else the detected head when the head detector is on, else the center. The ETag comes from
    the avatar's version and focus rather than its bytes, so a revalidation answers 304 without loading the avatar or
    rebuilding the thumbnail. A ``?v=`` equal to that version (the list's ``avatar_thumb``) marks a URL whose bytes never change,
    so it is cached as immutable; any other ``v`` gets the short cache.
    """
    current = await get_avatar_version(card_id, FOCUS_FEATURE)
    if current is None:
        raise HTTPException(status_code=404, detail="No avatar found")
    source, stored = await _current_focus_source(current)
    version = _thumb_version(card_id, current, source)
    etag = '"t' + version + '"'
    immutable = request.query_params.get("v") == version
    not_modified = image_not_modified(etag, request, immutable=immutable)
    if not_modified is not None:
        return not_modified
    result = await get_character_avatar(card_id)
    if not result:
        raise HTTPException(status_code=404, detail="No avatar found")
    image_bytes, mime_type = result
    focus = current["focus"] if stored else None
    if source == "auto" and not stored:
        try:
            focus = await asyncio.to_thread(detect_focus, image_bytes)
        except Exception:
            logger.exception("Head detection failed for card %s", scrub_log(card_id))
        else:
            await apply_detected_avatar_focus(card_id, focus, AUTO_FOCUS_STAMP, current["updated_at"])
    thumb = await asyncio.to_thread(avatar_thumbnail, image_bytes, focus)
    if thumb is not None:
        image_bytes, mime_type = thumb, "image/webp"
    return cached_image_response(image_bytes, mime_type, request, etag=etag, immutable=immutable)


@router.get("/api/characters/{card_id}/avatar/focus")
async def api_get_avatar_focus(card_id: str):
    """The square the thumbnail crops to, and whether the user set it; a null focus crops the center."""
    current = await get_avatar_version(card_id, FOCUS_FEATURE)
    if current is None:
        raise HTTPException(status_code=404, detail="No avatar found")
    source, stored = await _current_focus_source(current)
    return {"focus": current["focus"] if stored else None, "manual": source == "manual"}


@router.put("/api/characters/{card_id}/avatar/focus")
async def api_set_avatar_focus(card_id: str, data: AvatarFocusUpdate):
    if not await set_manual_avatar_focus(card_id, data.focus):
        raise HTTPException(status_code=404, detail="No avatar found")
    return {"focus": data.focus, "manual": True}


@router.delete("/api/characters/{card_id}/avatar/focus")
async def api_clear_avatar_focus(card_id: str):
    await clear_avatar_focus(card_id)
    return {"ok": True}


@router.get("/api/characters/{card_id}/export")
async def api_export_character(card_id: str, world_view: Literal["authored", "effective"] = "authored"):
    """Export a character card as a V2-compatible card PNG.

    The embedded ``character_book`` is the *authored* lorebook by default, so a card shared with someone else carries the lore
    its author wrote rather than whatever a particular playthrough's Agent proposed and its owner accepted.
    ``world_view=effective`` opts into exporting the projection instead.
    """
    card = await get_character_card(card_id, include_avatar=True)
    if not card:
        raise HTTPException(status_code=404, detail="Character not found")

    # Materialize a mutable working copy: the export augments the row with fields that are not card columns (a forced ``id`` and
    # an embedded ``character_book``), so it is a free-form dict here rather than a CharacterCardRow.
    export_card: dict[str, Any] = dict(card)

    avatar_bytes: bytes | None = None
    avatar_b64 = export_card.get("avatar_b64")
    if avatar_b64:
        try:
            avatar_bytes = base64.b64decode(avatar_b64)
        except Exception:
            logger.warning("Avatar data for card %s is corrupt; exporting without avatar", scrub_log(card_id))
            avatar_bytes = None

    export_card["id"] = card_id
    # Legacy progressive/direction-note fragments leave as explicit state fragments.
    export_card["extensions"] = upgrade_card_fragment_types(export_card.get("extensions"))

    # If the character is linked to a lorebook, embed it as character_book
    world_id = export_card.get("world_id")
    if world_id and not export_card.get("character_book"):
        world = await get_world(world_id)
        entries = project_lorebook_view(await get_lorebook_entries(world_id), world_view)
        export_card["character_book"] = lorebook_to_book(
            world["name"] if world else "", entries, dynamic_enabled=bool(world and world["dynamic_enabled"])
        )

    png_bytes = tavern_cards.to_png(export_card, avatar_bytes)

    safe_name = "".join(c for c in export_card.get("name", "character") if c.isalnum() or c in " _-").strip() or "character"
    return Response(
        content=png_bytes, media_type="image/png", headers={"Content-Disposition": f'attachment; filename="{safe_name}.png"'}
    )


@router.post("/api/characters/{card_id}/expressions")
async def api_upload_expressions(card_id: str, file: Annotated[UploadFile, File(...)]):
    """Upload a .zip of expression images; replaces the card's whole set."""
    if not await get_character_card(card_id):
        raise HTTPException(status_code=404, detail="Character card not found")
    content = await file.read(_MAX_EXPRESSION_UPLOAD + 1)
    if len(content) > _MAX_EXPRESSION_UPLOAD:
        raise HTTPException(status_code=400, detail="Upload exceeds 50 MB")
    try:
        images = card_expressions.extract_expressions_zip(content)
    except (zipfile.BadZipFile, ValueError) as e:
        raise HTTPException(status_code=400, detail=f"Bad zip: {e}") from e
    if not images:
        raise HTTPException(status_code=400, detail="No files matched a go-emotions expression label")
    await set_character_expressions(card_id, images)
    return {"labels": sorted(images)}


@router.get("/api/characters/{card_id}/expressions")
async def api_list_expressions(card_id: str):
    return {"labels": await list_expression_labels(card_id)}


@router.get("/api/characters/{card_id}/expressions/{label}")
async def api_get_expression(card_id: str, label: str, request: Request):
    result = await get_character_expression(card_id, label)
    if not result:
        raise HTTPException(status_code=404, detail="No expression found")
    image_bytes, mime = result
    return cached_image_response(image_bytes, mime, request)


@router.delete("/api/characters/{card_id}/expressions")
async def api_delete_expressions(card_id: str):
    await delete_character_expressions(card_id)
    return {"ok": True}
