"""Download character cards from external sources."""

from __future__ import annotations

import base64
import hashlib
import logging
import os
import random
import tempfile
import time
import uuid
from collections import OrderedDict
from collections.abc import Awaitable, Callable
from contextlib import asynccontextmanager
from http.cookiejar import Cookie, CookieJar, DefaultCookiePolicy
from typing import Any
from urllib.request import Request

import httpx
from fastapi import HTTPException

from ...database.models import CardSourceAuth
from . import parsing

logger = logging.getLogger(__name__)

_http_client: httpx.AsyncClient | None = None
_PAGE_COUNT_TTL = 300
_PAGE_COUNT_LIMIT = 256
_page_counts: OrderedDict[tuple[str, str, str], tuple[int, float]] = OrderedDict()


class _NoCookies(DefaultCookiePolicy):
    """Card-site accounts use explicit bearer headers, never shared cookie sessions."""

    def set_ok(self, cookie: Cookie, request: Request) -> bool:
        return False


@asynccontextmanager
async def http_session():
    """Reuse card-site connections for the app lifespan, closing them at shutdown."""
    global _http_client
    async with httpx.AsyncClient(
        follow_redirects=True,
        cookies=CookieJar(policy=_NoCookies()),
        limits=httpx.Limits(max_connections=20, max_keepalive_connections=10, keepalive_expiry=60),
    ) as client:
        _http_client = client
        try:
            yield
        finally:
            _http_client = None
            _page_counts.clear()


@asynccontextmanager
async def _client():
    """Standalone imports/tests also work without an application lifespan."""
    if _http_client is not None:
        yield _http_client
    else:
        async with httpx.AsyncClient(follow_redirects=True) as client:
            yield client


def _page_key(source: str, q: str, token: str | None) -> tuple[str, str, str]:
    # A signed-in catalog can be much larger than a guest's; never share its bounds.
    return source, q, hashlib.sha256(token.encode()).hexdigest() if token else ""


def _remember_pages(source: str, q: str, pages: object, token: str | None = None) -> None:
    if not isinstance(pages, int) or isinstance(pages, bool) or pages < 0:
        return
    key = _page_key(source, q, token)
    _page_counts[key] = (max(1, pages), time.monotonic() + _PAGE_COUNT_TTL)
    _page_counts.move_to_end(key)
    while len(_page_counts) > _PAGE_COUNT_LIMIT:
        _page_counts.popitem(last=False)


def _known_pages(source: str, q: str, token: str | None = None) -> int | None:
    key = _page_key(source, q, token)
    cached = _page_counts.get(key)
    if cached is None:
        return None
    if cached[1] <= time.monotonic():
        del _page_counts[key]
        return None
    _page_counts.move_to_end(key)
    return cached[0]


_CHUB_PAGE_SIZE = 24
_CHUB_AVATARS_BASE = "https://avatars.charhub.io/avatars"
# The search API serves at most 100k results and returns empty pages past them,
# whatever the sort or query -- the ceiling for a random page.
_CHUB_MAX_RESULTS = 100_000
# The detail API 403s a bare "Mozilla/5.0"; a full browser UA passes.
_CHUB_SITE_HEADERS = {
    "User-Agent": ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/120 Safari/537.36")
}

SOURCES: dict[str, dict] = {}


def register_source(
    name: str,
    browse_fn: Callable[..., Awaitable[dict]],
    download_fn: Callable[[str], Awaitable[Any]],
    randomize_fn: Callable[..., Awaitable[dict]],
    *,
    login_fn: Callable[[str, str], Awaitable[CardSourceAuth]] | None = None,
    account_fn: Callable[[str], Awaitable[str | None]] | None = None,
) -> None:
    """Register an external source for character-card browsing and downloading.

    A source with an account hands ``login_fn(username, password) -> CardSourceAuth`` and ``account_fn(token) -> username |
    None``, and its browse and randomize functions take a ``token`` keyword (None browses as a guest).
    """
    SOURCES[name] = {
        "browse": browse_fn,
        "download": download_fn,
        "randomize": randomize_fn,
        "login": login_fn,
        "account": account_fn,
    }


def _get_source(source: str) -> dict:
    src = SOURCES.get(source)
    if not src:
        raise HTTPException(status_code=400, detail=f"Unknown source: {source}")
    return src


def supports_login(source: str) -> bool:
    """Whether a source has accounts that change what it lists."""
    return _get_source(source)["login"] is not None


def _account_source(source: str) -> dict:
    src = _get_source(source)
    if src["login"] is None:
        raise HTTPException(status_code=400, detail=f"{source} has no account to sign in to")
    return src


async def browse(source: str, q: str = "", page: int = 1, *, token: str | None = None) -> dict:
    """Proxy external character-card search providers (avoids browser CORS)."""
    src = _get_source(source)
    if src["login"] is not None:
        return await src["browse"](q, page, token=token)
    return await src["browse"](q, page)


async def randomize(source: str, q: str = "", *, token: str | None = None) -> dict:
    """Return a randomized selection from a source."""
    src = _get_source(source)
    if src["login"] is not None:
        return await src["randomize"](q, token=token)
    return await src["randomize"](q)


async def login(source: str, username: str, password: str) -> CardSourceAuth:
    """Sign in to a source's account and return the session to save; a refused login is a 400 naming the site's reason."""
    return await _account_source(source)["login"](username, password)


async def account(source: str, token: str) -> str | None:
    """The account name a saved session still belongs to, or None when the site rejects it.

    A site that cannot be reached is not a rejection: that raises a 502, so a brief outage never discards the login.
    """
    return await _account_source(source)["account"](token)


async def download_card(source: str, full_path: str) -> dict:
    """Download and parse a character card from an external source.

    Returns the same dict shape as the file-import endpoint so the frontend
    can feed it straight into the character editor modal.
    """
    card_dict, avatar_b64, avatar_mime, card_id = await _get_source(source)["download"](full_path)
    card_dict["id"] = card_id
    if avatar_b64:
        card_dict["avatar_b64"] = avatar_b64
        card_dict["avatar_mime"] = avatar_mime
    return card_dict


async def _fetch(
    url: str,
    *,
    what: str,
    params: dict | None = None,
    timeout: float = 30,
    headers: dict | None = None,
    missing_ok: bool = False,
) -> httpx.Response:
    """GET url, mapping transport/status failures to HTTP 502 with *what* as the detail; *missing_ok* hands a 404 back."""
    try:
        async with _client() as client:
            resp = await client.get(url, params=params, headers=headers, timeout=timeout)
            if not (missing_ok and resp.status_code == 404):
                resp.raise_for_status()
            return resp
    except httpx.HTTPError as e:
        logger.exception("%s", what)
        raise HTTPException(status_code=502, detail=f"{what}: {e}") from e


async def _fetch_json(
    url: str, *, what: str, params: dict | None = None, timeout: float = 30, headers: dict | None = None
) -> dict:
    """GET a JSON object; a body that is not one (an HTML error page, a bare list) is a 502 like a failed request."""
    resp = await _fetch(url, what=what, params=params, timeout=timeout, headers=headers)
    try:
        payload = resp.json()
    except ValueError:
        payload = None
    if not isinstance(payload, dict):
        logger.error("%s: %s answered %s without a JSON object", what, url, resp.status_code)
        raise HTTPException(status_code=502, detail=f"{what}: the site sent an unexpected response")
    return payload


def _count(value: object) -> int | None:
    """A site's tally as an int, or None when it sent none or something that is not a number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _card_stats(
    *,
    creator: object = None,
    rating: object = None,
    rating_count: object = None,
    downloads: object = None,
    favorites: object = None,
    chats: object = None,
    tokens: object = None,
) -> dict:
    """The browse-result fields a result tile shows under its name. A source passes what its site reports; the rest are None.

    A rating with no ratings behind it is the site's placeholder, not a score, so it is dropped.
    """
    rated = _count(rating_count)
    score = rating if rated and isinstance(rating, (int, float)) and not isinstance(rating, bool) else None
    return {
        "creator": (creator.strip() or None) if isinstance(creator, str) else None,
        "rating": float(score) if score is not None else None,
        "rating_count": rated if score is not None else None,
        "downloads": _count(downloads),
        "favorites": _count(favorites),
        "chats": _count(chats),
        "tokens": _count(tokens),
    }


def _parse_png_card(content: bytes, source_label: str) -> tuple[dict, str, str, str]:
    """Parse downloaded PNG card bytes through the same tavern_cards pipeline as file import.

    Returns ``(card_dict, avatar_b64, avatar_mime, card_id)`` -- the PNG itself doubles as the avatar, and ``card_id`` is the
    embedded orb id when present, else a stable hash of the bytes so re-importing the same card relinks history.
    """
    if not content[:8].startswith(b"\x89PNG"):
        raise HTTPException(status_code=400, detail="Downloaded file does not appear to be a PNG card")

    with tempfile.NamedTemporaryFile(suffix=".png", delete=False) as tmp:
        tmp.write(content)
        tmp_path = tmp.name

    try:
        orb_id = parsing.read_orb_id(tmp_path)
        card = parsing.parse(tmp_path)
        card_dict = parsing.card_to_dict(card)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to parse tavern card from %s", source_label)
        raise HTTPException(status_code=400, detail=f"Failed to parse character card: {e}") from e
    finally:
        os.unlink(tmp_path)

    card_id = orb_id or _stable_card_id(content)
    avatar_b64 = base64.b64encode(content).decode("ascii")
    return card_dict, avatar_b64, "image/png", card_id


def _stable_card_id(seed: bytes) -> str:
    """A card id derived from its bytes, so re-importing the same card relinks history."""
    return str(uuid.UUID(bytes=hashlib.sha256(seed).digest()[:16], version=5))


async def _fetch_avatar(avatar_url: object, source_label: str) -> tuple[str | None, str | None, bytes]:
    """Best-effort fetch of a card's avatar image from a CDN URL.

    Returns ``(avatar_b64, avatar_mime, avatar_bytes)``. A missing or broken avatar degrades to ``(None, None, b"")`` -- it must
    not block importing the card text.
    """
    if not (isinstance(avatar_url, str) and avatar_url.startswith(("http://", "https://"))):
        return None, None, b""
    try:
        async with _client() as client:
            a = await client.get(avatar_url, timeout=30)
            a.raise_for_status()
            mime = (a.headers.get("content-type") or "image/png").split(";")[0] or "image/png"
            return base64.b64encode(a.content).decode("ascii"), mime, a.content
    except httpx.HTTPError:
        logger.warning("Failed to fetch %s avatar from %s", source_label, avatar_url)
        return None, None, b""


async def _chub_page(q: str, page: int) -> tuple[dict, int]:
    """Fetch one CharacterHub search page as ``(payload, total_count)``.

    The count sizes the whole (query-filtered) result set, which the randomizer
    needs to know how deep it may jump; browse callers only want the payload.
    """
    params = {
        "search": q,
        "page": max(1, int(page)),
        "sort": "download_count",
        "first": _CHUB_PAGE_SIZE,
        "nsfw": "true",
        "nsfl": "true",
        "asc": "false",
        "venus": "true",
    }
    url = "https://api.chub.ai/search"
    payload = await _fetch_json(url, what="Chub search failed", params=params, timeout=15)

    # Results come wrapped in a `data` envelope; tolerate a flat response too.
    body = payload if isinstance(payload.get("nodes"), list) else (payload.get("data") or {})
    nodes = body.get("nodes") or []
    results = []
    for n in nodes:
        full_path = n.get("fullPath") or n.get("full_path") or ""
        avatar_url = n.get("avatar_url") or n.get("max_res_url")
        if not avatar_url and full_path:
            avatar_url = _chub_thumbnail_url(full_path)
        topics = n.get("topics") or n.get("tags") or []
        if not isinstance(topics, list):
            topics = []
        date_updated = n.get("lastActivityAt") or n.get("last_activity_at") or n.get("createdAt") or n.get("created_at") or ""
        results.append(
            {
                "name": n.get("name", ""),
                "tagline": n.get("tagline") or (n.get("description") or "")[:140],
                "avatar_url": avatar_url,
                "full_path": full_path,
                "topics": topics,
                "date_updated": date_updated,
                # `starCount` is Chub's download count: it is what sort=download_count orders by.
                **_card_stats(
                    creator=full_path.split("/", 1)[0] if "/" in full_path else None,
                    rating=None if n.get("ratings_disabled") else n.get("rating"),
                    rating_count=n.get("ratingCount"),
                    downloads=n.get("starCount"),
                    favorites=n.get("n_favorites"),
                    chats=n.get("nChats"),
                    tokens=n.get("nTokens"),
                ),
            }
        )
    has_more = len(nodes) >= _CHUB_PAGE_SIZE
    count = int(body.get("count") or 0)
    if "count" in body:
        _remember_pages("characterhub", q, _chub_max_page(count))
    return {"results": results, "has_more": has_more}, count


async def _chub_search(q: str, page: int) -> dict:
    """Run a CharacterHub search and normalize the response shape."""
    data, _ = await _chub_page(q, page)
    return data


def _chub_max_page(count: int) -> int:
    """Deepest fully-populated search page for a result set of *count* items."""
    return max(1, min(count, _CHUB_MAX_RESULTS) // _CHUB_PAGE_SIZE)


async def _randomize_characterhub(q: str) -> dict:
    """Fetch a random CharacterHub page; sort=random repeats within its reseed window.

    If a filtered query overshoots, use the response count to retry within range.
    """
    pages = _known_pages("characterhub", q) or _chub_max_page(_CHUB_MAX_RESULTS)
    data, count = await _chub_page(q, random.randint(1, pages))
    if not data["results"] and count:
        data, _ = await _chub_page(q, random.randint(1, _chub_max_page(count)))
    # Randomized results are a one-shot batch; paging "Load More" would silently
    # switch back to ranked order, so don't advertise more.
    data["has_more"] = False
    return data


async def _chub_expression_pack(full_path: str) -> dict | None:
    """Best-effort fetch of a CharacterHub card's expression pack.

    The pack (``{compressed, expressions}``) lives only in the detail API -- the CDN card PNG carries ``expressions: null`` -- so
    we fetch it separately and let the caller merge it into the card's extensions. Never raises: expressions are a nice-to-have
    and must not block importing the card.
    """
    url = f"https://api.chub.ai/api/characters/{full_path}?full=true"
    try:
        async with _client() as client:
            resp = await client.get(url, timeout=15, headers=_CHUB_SITE_HEADERS)
            resp.raise_for_status()
            node = resp.json().get("node") or {}
        ext = (node.get("definition") or {}).get("extensions") or {}
        pack = (ext.get("chub") or {}).get("expressions")
        return pack if isinstance(pack, dict) else None
    except (httpx.HTTPError, ValueError, AttributeError) as e:  # AttributeError: a level that is not an object
        logger.warning("Failed to fetch Chub expression pack for %s: %s", full_path, e)
        return None


async def _download_characterhub_card(full_path: str):
    """Download the PNG character card from CharacterHub's CDN and parse it
    through the same tavern_cards pipeline as file import.

    Returns (card_dict, avatar_b64, avatar_mime, card_id).
    """
    if not full_path:
        raise HTTPException(status_code=400, detail="Missing full_path")
    if "/" not in full_path:
        raise HTTPException(status_code=400, detail=f"Invalid Chub full_path (expected creator/name): {full_path}")
    url = f"{_CHUB_AVATARS_BASE}/{full_path}/chara_card_v2.png"
    resp = await _fetch(url, what="Failed to download card", missing_ok=True)
    if resp.status_code == 404:
        return await _download_chub_definition(full_path)

    card_dict, avatar_b64, avatar_mime, card_id = _parse_png_card(resp.content, "Chub")
    # The embedded card's expression pack is null; the detail API has it. Merge
    # it into extensions so the shared create-time auto-import can pick it up.
    pack = await _chub_expression_pack(full_path)
    if pack:
        ext = card_dict.setdefault("extensions", {})
        ext.setdefault("chub", {})["expressions"] = pack
    return card_dict, avatar_b64, avatar_mime, card_id


def _text(value: object) -> str:
    return value if isinstance(value, str) else ""


def _strings(value: object) -> list[str]:
    return [v for v in value if isinstance(v, str)] if isinstance(value, list) else []


def _chub_definition_card(node: dict, full_path: str) -> dict:
    """A card dict from the chub detail API's ``definition``.

    Chub names fields its own way: its ``personality`` is the spec's description, ``tavern_personality`` the spec's
    personality, and ``description`` the creator notes.
    """
    definition = node.get("definition")
    if not isinstance(definition, dict):
        raise HTTPException(status_code=502, detail="Failed to download card: the site sent no card definition")
    book = definition.get("embedded_lorebook")
    if isinstance(book, dict):
        try:
            book = parsing.CharacterBook.model_validate(book).model_dump(exclude_none=True)
        except ValueError as e:
            logger.warning("Dropping unreadable Chub lorebook for %s: %s", full_path, e)
            book = None
    else:
        book = None
    extensions = definition.get("extensions")
    data = {
        "name": _text(definition.get("name")) or _text(node.get("name")),
        "description": _text(definition.get("personality")),
        "personality": _text(definition.get("tavern_personality")),
        "scenario": _text(definition.get("scenario")),
        "first_mes": _text(definition.get("first_message")),
        "mes_example": _text(definition.get("example_dialogs")),
        "creator_notes": _text(definition.get("description")),
        "system_prompt": _text(definition.get("system_prompt")),
        "post_history_instructions": _text(definition.get("post_history_instructions")),
        "alternate_greetings": _strings(definition.get("alternate_greetings")),
        "character_book": book,
        "tags": _strings(node.get("topics")),
        "creator": full_path.split("/", 1)[0],
        "extensions": extensions if isinstance(extensions, dict) else {},
    }
    return parsing.card_to_dict(parsing.from_json_obj({"spec": "chara_card_v2", "spec_version": "2.0", "data": data}))


async def _download_chub_definition(full_path: str):
    """Build a card whose CDN PNG chub no longer hosts from the definition its detail API still serves."""
    url = f"https://api.chub.ai/api/characters/{full_path}?full=true"
    payload = await _fetch_json(url, what="Failed to download card", timeout=15, headers=_CHUB_SITE_HEADERS)
    node = payload.get("node")
    if not isinstance(node, dict):
        raise HTTPException(status_code=502, detail="Failed to download card: the site sent no card definition")
    card_dict = _chub_definition_card(node, full_path)
    avatar_url = node.get("avatar_url") or _chub_thumbnail_url(full_path)
    avatar_b64, avatar_mime, avatar_bytes = await _fetch_avatar(avatar_url, "Chub")
    return card_dict, avatar_b64, avatar_mime, _stable_card_id(avatar_bytes or full_path.encode("utf-8"))


register_source("characterhub", _chub_search, _download_characterhub_card, _randomize_characterhub)


#
# Character Archive mirrors cards from upstream sites (chub, etc.) behind a FastAPI JSON API. Browse hits the meilisearch-backed
# search endpoint; the per-card definition is served as chara_card_v2 JSON (not embedded in a PNG), so download parses it via
# parsing.from_json_obj and fetches the avatar image separately.

_CHARARC_BASE = "https://chararc.bernkastel.pictures"
_CHARARC_API = f"{_CHARARC_BASE}/api/archive"
# Search caps page size at 20.
_CHARARC_PAGE_SIZE = 20
# Empty-query search exposes ~10k results (500 pages of 20) before the upstream
# offset cap returns empty; stay well within so a random page reliably has hits.
_CHARARC_RANDOM_MAX_PAGE = 250


def _chararc_full_path_str(src_obj: dict) -> str | None:
    """Extract a `creator/slug` path from a source-specific object."""
    fp = src_obj.get("fullPath") or src_obj.get("full_path")
    if isinstance(fp, list):
        return "/".join(str(p) for p in fp if p)
    if isinstance(fp, str):
        return fp.strip("/")
    return None


def _chararc_card_token(item: dict) -> str | None:
    """Build the `source/def/type/path` token used to fetch a card definition.

    chub cards carry their creator/slug under `chub.fullPath`; other upstreams expose it under `sourceSpecific`.
    """
    source = item.get("source")
    if not source:
        return None
    ctype = item.get("type") or "character"
    src_obj = item.get(source)
    if not isinstance(src_obj, dict):
        src_obj = item.get("sourceSpecific")
    if not isinstance(src_obj, dict):
        return None
    path = _chararc_full_path_str(src_obj)
    if not path:
        return None
    return f"{source}/def/{ctype}/{path}"


def _chub_thumbnail_url(path: str) -> str:
    return f"{_CHUB_AVATARS_BASE}/{path}/avatar.webp"


def _chararc_avatar_url(item: dict) -> str | None:
    """Best-effort thumbnail URL for a browse result (chub CDN for chub cards)."""
    src_obj = item.get("chub")
    if isinstance(src_obj, dict):
        path = _chararc_full_path_str(src_obj)
        if path:
            return _chub_thumbnail_url(path)
    return None


def _chararc_to_result(item: dict) -> dict | None:
    """Normalize a search/random API item into the browse-result shape."""
    token = _chararc_card_token(item)
    if not token:
        return None
    tags = item.get("tags")
    if not isinstance(tags, list):
        tags = []
    return {
        "name": item.get("name", ""),
        "tagline": item.get("tagline", "") or "",
        "avatar_url": _chararc_avatar_url(item),
        "full_path": token,
        "topics": tags,
        "date_updated": item.get("updated") or item.get("created") or item.get("added") or "",
        **_card_stats(creator=item.get("author")),
    }


async def _browse_chararc(q: str, page: int) -> dict:
    page = max(1, int(page))
    params = {"query": q or "", "page": page, "count": _CHARARC_PAGE_SIZE}
    url = f"{_CHARARC_API}/v3/search/query"
    data = await _fetch_json(url, what="Bernkastel search failed", params=params, timeout=20)

    items = data.get("result") or []
    results = [r for r in (_chararc_to_result(i) for i in items if isinstance(i, dict)) if r]
    total_pages = data.get("totalPages") or 0
    _remember_pages("chararc", q, data.get("totalPages"))
    return {"results": results, "has_more": page < total_pages}


async def _randomize_chararc(q: str) -> dict:
    """Fetch a random Character Archive search page to avoid the slow random feed."""
    pages = min(_known_pages("chararc", q) or _CHARARC_RANDOM_MAX_PAGE, _CHARARC_RANDOM_MAX_PAGE)
    page = random.randint(1, pages)
    data = await _browse_chararc(q, page)
    # A deep random page can land past the end of a (query-filtered) result set;
    # fall back to the first page so the user still sees something.
    if not data["results"] and page > 1:
        data = await _browse_chararc(q, 1)
    # Randomized results are a one-shot batch; paging "Load More" would silently
    # switch back to ranked order, so don't advertise more.
    data["has_more"] = False
    return data


async def _download_chararc_card(token: str):
    """Download a Character Archive card definition (JSON) and its avatar.

    Returns (card_dict, avatar_b64, avatar_mime, card_id).
    """
    if not token:
        raise HTTPException(status_code=400, detail="Missing card path")
    # `token` is the `source/def/type/path` value produced by browse. Guard
    # against path traversal and accidental absolute URLs before interpolating.
    token = token.strip().strip("/")
    if not token or ".." in token or "://" in token:
        raise HTTPException(status_code=400, detail=f"Invalid card path: {token}")

    url = f"{_CHARARC_API}/v1/{token}"
    definition = await _fetch_json(url, what="Failed to download card")
    try:
        card = parsing.from_json_obj(definition)
        card_dict = parsing.card_to_dict(card)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to parse Bernkastel card definition")
        raise HTTPException(status_code=400, detail=f"Failed to parse character card: {e}") from e

    data = definition.get("data")
    if not isinstance(data, dict):
        data = {}
    # chub definitions expose example dialogue under a non-spec key; the V2
    # parser drops it, so carry it over to mes_example when that's empty.
    if not card_dict.get("mes_example") and data.get("example_dialogue"):
        card_dict["mes_example"] = data["example_dialogue"]

    # The definition's avatar URL can be dead on the chub CDN while the thumbnail browse showed still serves.
    avatar_b64, avatar_mime, avatar_bytes = await _fetch_avatar(data.get("avatar"), "Bernkastel")
    chub_prefix = "chub/def/character/"
    if not avatar_bytes and token.startswith(chub_prefix):
        avatar_b64, avatar_mime, avatar_bytes = await _fetch_avatar(
            _chub_thumbnail_url(token.removeprefix(chub_prefix)), "Bernkastel"
        )

    return card_dict, avatar_b64, avatar_mime, _stable_card_id(avatar_bytes or token.encode("utf-8"))


register_source("chararc", _browse_chararc, _download_chararc_card, _randomize_chararc)


#
# Botbooru serves standard tavern PNG cards (tEXt chara chunk) and exposes a JSON browse API whose `q` matches both tags and
# character names. Unlike the other two sources it has a native random sort, so the randomizer is a single query-filtered
# request rather than a random-page hack.
#
# Guests see only the SFW slice of the catalog (about a tenth of it); a signed-in account sees every card. Only the listing is
# gated: previews and PNG downloads answer anyone. The site ignores a token it does not accept and answers as if to a guest, so
# only /auth/me can tell a stale login from a live one.

_BOTBOORU_BASE = "https://botbooru.com"
_BOTBOORU_PAGE_SIZE = 24


def _bearer(token: str | None) -> dict | None:
    return {"Authorization": f"Bearer {token}"} if token else None


async def _account_call(method: str, url: str, *, what: str, **kwargs: Any) -> tuple[int, dict]:
    """Send one account request and return ``(status, JSON object or {})``; refusals are the caller's to read, not raised."""
    try:
        async with _client() as client:
            resp = await client.request(method, url, timeout=20, follow_redirects=False, **kwargs)
    except httpx.HTTPError as e:
        logger.exception("%s", what)
        raise HTTPException(status_code=502, detail=f"{what}: {e}") from e
    try:
        body = resp.json()
    except ValueError:
        body = None
    return resp.status_code, body if isinstance(body, dict) else {}


async def _login_botbooru(username: str, password: str) -> CardSourceAuth:
    """Exchange a Botbooru username and password for its session token (OAuth2 password form, no captcha on sign-in)."""
    what = "Botbooru sign-in failed"
    status, body = await _account_call(
        "POST", f"{_BOTBOORU_BASE}/auth/token", what=what, data={"username": username, "password": password}
    )
    if status in (400, 401, 403):
        # 401 is a wrong password; 403 is a right password on a timed-out or banned account. Both carry the site's own words.
        raise HTTPException(status_code=400, detail=str(body.get("detail") or "Botbooru refused the sign-in"))
    token = body.get("access_token")
    if status != 200 or not isinstance(token, str) or not token:
        raise HTTPException(status_code=502, detail=f"{what}: the site sent an unexpected response ({status})")
    return {"username": username, "token": token}


async def _botbooru_account(token: str) -> str | None:
    """Ask Botbooru whose session this is; None when it rejects the token, expired ones included."""
    what = "Botbooru could not confirm the sign-in"
    status, me = await _account_call("GET", f"{_BOTBOORU_BASE}/auth/me", what=what, headers=_bearer(token))
    if status in (401, 403):
        return None
    if status != 200 or not me:
        raise HTTPException(status_code=502, detail=f"{what} ({status})")
    return str(me.get("username") or "")


def _botbooru_to_result(post: dict) -> dict:
    """Normalize a Botbooru post into the standard browse-result shape."""
    tagline = post.get("tagline") or post.get("creator_notes_excerpt") or ""
    if len(tagline) > 140:
        tagline = tagline[:140]
    filename = post.get("filename")
    avatar_url = None
    if filename:
        avatar_url = f"{_BOTBOORU_BASE}/images/preview/480/{filename}?v={post.get('card_image_revision', '')}"
    tags = post.get("tags")
    if not isinstance(tags, list):
        tags = []
    topics = [t["name"] for t in tags if isinstance(t, dict) and t.get("name")]
    return {
        "name": post.get("character_name", ""),
        "tagline": tagline,
        "avatar_url": avatar_url,
        "full_path": str(post.get("id", "")),
        "topics": topics,
        "date_updated": post.get("created_at", ""),
        **_card_stats(downloads=post.get("downloads"), favorites=post.get("favorite_count"), tokens=post.get("token_count")),
    }


async def _botbooru_posts(params: dict, q: str, *, what: str, token: str | None) -> tuple[list[dict], int, int]:
    """Run one Botbooru ``/posts/`` query. Returns ``(results, fetched, total)``.

    ``fetched`` counts the raw posts, not the normalized results, so a
    malformed entry still advances the caller's paging arithmetic.
    """
    if q:
        params["q"] = q
    data = await _fetch_json(f"{_BOTBOORU_BASE}/posts/", what=what, params=params, timeout=20, headers=_bearer(token))
    posts = data.get("posts") or []
    return [_botbooru_to_result(p) for p in posts if isinstance(p, dict)], len(posts), int(data.get("total") or 0)


async def _browse_botbooru(q: str, page: int, *, token: str | None = None) -> dict:
    """Run a Botbooru browse query and normalize the response shape."""
    offset = (max(1, int(page)) - 1) * _BOTBOORU_PAGE_SIZE
    results, fetched, total = await _botbooru_posts(
        {"sort": "downloads", "limit": _BOTBOORU_PAGE_SIZE, "offset": offset}, q, what="Botbooru search failed", token=token
    )
    return {"results": results, "has_more": offset + fetched < total}


async def _randomize_botbooru(q: str, *, token: str | None = None) -> dict:
    """Surface a random batch of cards from Botbooru.

    Botbooru has a native server-side random sort, so a single query-filtered request gives a fresh selection each call.
    Randomized results are a one-shot batch; paging "Load More" would silently switch back to ranked order, so don't advertise
    more.
    """
    results, _, _ = await _botbooru_posts(
        {"sort": "random", "limit": _BOTBOORU_PAGE_SIZE}, q, what="Botbooru randomize failed", token=token
    )
    return {"results": results, "has_more": False}


async def _download_botbooru_card(full_path: str):
    """Download the PNG character card from Botbooru and parse it through the same tavern_cards pipeline as file import.

    Returns (card_dict, avatar_b64, avatar_mime, card_id).
    """
    if not full_path:
        raise HTTPException(status_code=400, detail="Missing full_path")
    # `full_path` is a numeric post id; guard against path injection into the URL.
    if not full_path.isdigit():
        raise HTTPException(status_code=400, detail=f"Invalid Botbooru post id: {full_path}")

    url = f"{_BOTBOORU_BASE}/download/png/{full_path}"
    content = (await _fetch(url, what="Failed to download card")).content

    return _parse_png_card(content, "Botbooru")


register_source(
    "botbooru",
    _browse_botbooru,
    _download_botbooru_card,
    _randomize_botbooru,
    login_fn=_login_botbooru,
    account_fn=_botbooru_account,
)


# Wyvern search returns card definitions but only lorebook ids; download the character detail to embed V2 lorebook entries.
# Avatars use Cloudflare Images. Random selection reads the page count first to handle narrow queries.
#
# Guests see only unrated cards (about a sixth of the catalog); a signed-in account sees every rating. Only the listing is gated:
# any card downloads in full for anyone. Accounts live in Firebase Auth: sign-in yields a long-lived refresh token, which is the
# session Orb saves, and each browse sends an hour-long ID token minted from it. Like Botbooru, the API answers a bearer it does
# not accept as if to a guest.

_WYVERN_BASE = "https://api.wyvern.chat"
_WYVERN_PAGE_SIZE = 24
# Wyvern's public web-app key from its page bundle; it names the Firebase project, it is not a secret.
_WYVERN_FIREBASE_KEY = "AIzaSyCqumrbjUy-EoMpfN4Ev0ppnqjkdpnOTTw"
# Refresh token -> (ID token, monotonic deadline). ID tokens live an hour; renew five minutes early.
_wyvern_id_tokens: dict[str, tuple[str, float]] = {}


def _keep_id_token(refresh_token: str, id_token: object) -> str:
    if not isinstance(id_token, str) or not id_token:
        raise HTTPException(status_code=502, detail="Wyvern sign-in: the site sent an unexpected response")
    _wyvern_id_tokens[refresh_token] = (id_token, time.monotonic() + 3300)
    return id_token


async def _login_wyvern(email: str, password: str) -> CardSourceAuth:
    """Sign in to Wyvern's Firebase project with an email and password (no captcha) and keep its refresh token."""
    status, body = await _account_call(
        "POST",
        "https://identitytoolkit.googleapis.com/v1/accounts:signInWithPassword",
        what="Wyvern sign-in failed",
        params={"key": _WYVERN_FIREBASE_KEY},
        json={"email": email, "password": password, "returnSecureToken": True},
    )
    refresh_token = body.get("refreshToken")
    if status != 200 or not isinstance(refresh_token, str) or not refresh_token:
        # Firebase refuses with a code such as `INVALID_LOGIN_CREDENTIALS` or `TOO_MANY_ATTEMPTS_TRY_LATER : <detail>`.
        error = body.get("error")
        code = str(error.get("message") or "").split(" : ")[0] if isinstance(error, dict) else ""
        raise HTTPException(
            status_code=400 if status == 400 else 502,
            detail=code.replace("_", " ").capitalize() or f"Wyvern sign-in failed ({status})",
        )
    _keep_id_token(refresh_token, body.get("idToken"))
    return {"username": str(body.get("displayName") or email), "token": refresh_token}


async def _wyvern_id_token(token: str | None, *, renew: bool = False) -> str | None:
    """The bearer for a saved session: the cached ID token while it is fresh, else a renewed one. None browses as a guest, and
    is also the answer when Firebase rejects the refresh token (password changed, account gone)."""
    if not token:
        return None
    cached = _wyvern_id_tokens.get(token)
    if cached and cached[1] > time.monotonic() and not renew:
        return cached[0]
    status, body = await _account_call(
        "POST",
        "https://securetoken.googleapis.com/v1/token",
        what="Wyvern could not renew the sign-in",
        params={"key": _WYVERN_FIREBASE_KEY},
        data={"grant_type": "refresh_token", "refresh_token": token},
    )
    if status == 400:
        _wyvern_id_tokens.pop(token, None)
        return None
    if status != 200:
        raise HTTPException(status_code=502, detail=f"Wyvern could not renew the sign-in ({status})")
    return _keep_id_token(token, body.get("id_token"))


async def _wyvern_account(token: str) -> str | None:
    """Renew the session to prove Firebase still honours it; "" keeps the name saved at sign-in."""
    return "" if await _wyvern_id_token(token, renew=True) else None


def _wyvern_to_result(item: dict) -> dict:
    """Normalize a Wyvern character object into the standard browse-result shape."""
    tagline = item.get("tagline") or item.get("creator_notes") or ""
    if len(tagline) > 140:
        tagline = tagline[:140]
    tags = item.get("tags")
    if not isinstance(tags, list):
        tags = []
    topics = [t for t in tags if isinstance(t, str)]
    creator = item.get("creator")
    stats = item.get("entity_statistics")
    return {
        "name": item.get("name", "") or "",
        "tagline": tagline,
        "avatar_url": item.get("avatar") or None,
        "full_path": str(item.get("id") or item.get("_id") or ""),
        "topics": topics,
        "date_updated": item.get("updated_at") or item.get("created_at") or "",
        **_card_stats(
            creator=creator.get("displayName") if isinstance(creator, dict) else None,
            favorites=item.get("likes"),
            chats=stats.get("total_chats") if isinstance(stats, dict) else None,
            tokens=item.get("token_count"),
        ),
    }


async def _wyvern_search(q: str, page: int, bearer: str | None) -> dict:
    """Run a Wyvern explore search and return the raw (parsed) JSON response.

    No ``rating`` filter: a signed-in search then spans every rating, while a guest's is held to unrated cards whatever it asks.
    """
    page = max(1, int(page))
    params = {"page": page, "limit": _WYVERN_PAGE_SIZE, "sort": "created_at", "order": "DESC"}
    if q:
        params["q"] = q
    url = f"{_WYVERN_BASE}/exploreSearch/characters"
    data = await _fetch_json(url, what="Wyvern search failed", params=params, timeout=20, headers=_bearer(bearer))
    _remember_pages("wyvern", q, data.get("totalPages"), bearer)
    return data


async def _browse_wyvern(q: str, page: int, *, token: str | None = None) -> dict:
    data = await _wyvern_search(q, page, await _wyvern_id_token(token))
    items = data.get("results") or []
    results = [_wyvern_to_result(i) for i in items if isinstance(i, dict)]
    return {"results": results, "has_more": bool(data.get("hasMore"))}


async def _randomize_wyvern(q: str, *, token: str | None = None) -> dict:
    """Surface a random batch of cards from Wyvern.

    Wyvern has no native random sort, so -- like the CharacterHub randomizer -- we jump to a random page of the (optionally
    query-filtered) catalog. A recent browse supplies ``totalPages``; only an unknown or expired count needs a first-page lookup.
    """
    bearer = await _wyvern_id_token(token)
    total_pages = _known_pages("wyvern", q, bearer)
    first = None
    if total_pages is None:
        first = await _wyvern_search(q, 1, bearer)
        total_pages = int(first.get("totalPages") or 1)
    page = random.randint(1, max(1, total_pages))
    data = first if page == 1 and first is not None else await _wyvern_search(q, page, bearer)
    # A catalog can shrink while its count is cached. Recover rather than leaving
    # Randomize empty until the count expires.
    if not data.get("results") and page > 1:
        data = await _wyvern_search(q, 1, bearer)
    items = data.get("results") or []
    results = [_wyvern_to_result(i) for i in items if isinstance(i, dict)]
    # Randomized results are a one-shot batch; paging "Load More" would silently
    # switch back to ranked order, so don't advertise more.
    return {"results": results, "has_more": False}


def _wyvern_character_book(obj: dict) -> dict | None:
    """Convert Wyvern's embedded lorebooks into a single V2 character_book.

    A card may reference several lorebooks; the V2 spec allows only one, so we merge all of their entries. Only the spec-defined
    entry fields are carried over (Wyvern-specific keys like ``key_logic``/``sticky`` and the ambiguous numeric ``position`` are
    dropped so the V2 parser doesn't choke).
    """
    lorebooks = obj.get("lorebooks")
    if not isinstance(lorebooks, list):
        return None
    entries: list[dict] = []
    name = None
    description = None
    scan_depth = None
    token_budget = None
    recursive_scanning = None
    for lb in lorebooks:
        if not isinstance(lb, dict):
            continue
        if name is None:
            name = lb.get("name")
            description = lb.get("description")
            scan_depth = lb.get("scan_depth")
            token_budget = lb.get("token_budget")
            recursive_scanning = lb.get("recursive_scanning")
        for e in lb.get("entries") or []:
            if not isinstance(e, dict):
                continue
            keys = e.get("keys")
            entry = {
                "keys": keys if isinstance(keys, list) else [],
                "content": e.get("content", "") or "",
                "extensions": e.get("extensions") if isinstance(e.get("extensions"), dict) else {},
                "enabled": e.get("enabled", True),
                "insertion_order": e.get("insertion_order", 0) or 0,
            }
            for src_key in ("case_sensitive", "name", "priority", "comment", "secondary_keys", "constant"):
                if e.get(src_key) is not None:
                    entry[src_key] = e[src_key]
            entries.append(entry)
    if not entries:
        return None
    book: dict = {"entries": entries}
    if name is not None:
        book["name"] = name
    if description is not None:
        book["description"] = description
    if scan_depth is not None:
        book["scan_depth"] = scan_depth
    if token_budget is not None:
        book["token_budget"] = token_budget
    if recursive_scanning is not None:
        book["recursive_scanning"] = recursive_scanning
    return book


def _wyvern_to_v2_jobj(obj: dict) -> dict:
    """Build a chara_card_v2 JSON object from a Wyvern character object."""
    creator = obj.get("creator")
    creator_name = ""
    if isinstance(creator, dict):
        creator_name = creator.get("displayName") or creator.get("username") or ""
    tags = obj.get("tags")
    alt = obj.get("alternate_greetings")
    data: dict = {
        "name": obj.get("name", "") or "",
        "description": obj.get("description", "") or "",
        "personality": obj.get("personality", "") or "",
        "scenario": obj.get("scenario", "") or "",
        "first_mes": obj.get("first_mes", "") or "",
        "mes_example": obj.get("mes_example", "") or "",
        "creator_notes": obj.get("creator_notes", "") or "",
        # Wyvern splits the system prompt into pre/post-history instructions,
        # matching the card spec's system_prompt / post_history_instructions.
        "system_prompt": obj.get("pre_history_instructions", "") or "",
        "post_history_instructions": obj.get("post_history_instructions", "") or "",
        "alternate_greetings": alt if isinstance(alt, list) else [],
        "tags": [t for t in tags if isinstance(t, str)] if isinstance(tags, list) else [],
        "creator": creator_name,
    }
    book = _wyvern_character_book(obj)
    if book:
        data["character_book"] = book
    return {"spec": "chara_card_v2", "spec_version": "2.0", "data": data}


async def _download_wyvern_card(full_path: str):
    """Fetch a Wyvern character (full definition + embedded lorebooks) and its
    avatar, then parse it through the same tavern_cards pipeline as file import.

    Returns (card_dict, avatar_b64, avatar_mime, card_id).
    """
    if not full_path:
        raise HTTPException(status_code=400, detail="Missing character id")
    # `full_path` is the Wyvern character id; guard against path injection.
    char_id = full_path.strip().strip("/")
    if not char_id or "/" in char_id or ".." in char_id or "://" in char_id:
        raise HTTPException(status_code=400, detail=f"Invalid Wyvern character id: {full_path}")

    url = f"{_WYVERN_BASE}/characters/{char_id}"
    obj = await _fetch_json(url, what="Failed to download card")
    try:
        card = parsing.from_json_obj(_wyvern_to_v2_jobj(obj))
        card_dict = parsing.card_to_dict(card)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e)) from e
    except Exception as e:
        logger.exception("Failed to parse Wyvern character")
        raise HTTPException(status_code=400, detail=f"Failed to parse character card: {e}") from e

    # Pull the avatar image (Cloudflare Images CDN URL).
    avatar_b64, avatar_mime, avatar_bytes = await _fetch_avatar(obj.get("avatar"), "Wyvern")

    return card_dict, avatar_b64, avatar_mime, _stable_card_id(avatar_bytes or char_id.encode("utf-8"))


register_source(
    "wyvern",
    _browse_wyvern,
    _download_wyvern_card,
    _randomize_wyvern,
    login_fn=_login_wyvern,
    account_fn=_wyvern_account,
)
