"""Strict normalization for the image generation workflow configuration."""

from __future__ import annotations

import copy
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from functools import partial
from typing import Any, NamedTuple
from urllib.parse import SplitResult, urlsplit

from .pov import DEFAULT_MODE as DEFAULT_POV_MODE
from .pov import normalize_mode as normalize_pov_mode

WORKFLOW_ID = "image_gen"
SOURCES = ("external_comfy", "cloud")
DEFAULT_SOURCE = "external_comfy"
# The reserved connection id for the ComfyUI server -- the one connection that always exists and cannot be removed. Every other
# id in that namespace is a cloud provider id, so nothing may ship a provider preset called "comfy".
COMFY_CONNECTION = "comfy"
MAX_STYLES = 32
_MAX_SCENE_SKILLS = 32
_MAX_USER_GRAPHS = 32
# Switching provider must not destroy the previous key, so the credential map is
# retained rather than replaced -- and, like everything here, bounded.
_MAX_CLOUD_PROVIDERS = 16
CLOUD_QUALITIES = ("low", "medium", "high")
# Canonical pixel bounds, shared by both backends. Stored as width/height even for providers that speak aspect ratios: one
# representation, converted at the wire. A ComfyUI graph reads the same pair, through whichever node its `width`/`height` slots
# map -- and ignores it entirely when it maps none.
MIN_CLOUD_EDGE = 64
MAX_CLOUD_EDGE = 4096
DEFAULT_CLOUD_EDGE = 1024
MAX_GRAPH_BYTES = 512_000
# The most images one render will ever carry: the ceiling on a cloud provider's
# reference array, and the most image inputs Orb tracks on an imported graph.
MAX_REFERENCE_SLOTS = 4
# A character's reference images. Several, each captioned, because many edit models read one character sheet holding every
# view poorly: separate front, back and detail images do better, and the prompter picks the one a shot needs by its caption.
MAX_REFERENCE_IMAGES = 6
# The picker's 10 MB raw cap plus base64's 4/3, for one image; and for all of a character's images together. Bounded because
# the profile lives on `character_cards.workflow_state` and is read on every generate.
MAX_REFERENCE_IMAGE_B64 = 13_400_000
MAX_REFERENCE_IMAGES_B64 = 40_000_000
REFERENCE_CAPTION_CHARS = 200
_IMAGE_ID_RE = re.compile(r"^[A-Za-z0-9_-]{1,32}$")
MAX_SEED = 2**64 - 1
# How many times the prompter may review a render and revise its prompt. Each turn
# is one vision call plus, unless the model accepts the image, one more render.
MAX_REFINE_TURNS = 5
PROMPT_FORMATS = ("tags", "hybrid", "prose")
DEFAULT_PROMPT_FORMAT = "hybrid"
# The three formats Orb carries end to end, each mapped to the extension it is named by. One table rather than three, because "a
# mime Orb accepts" and "a mime Orb can name as a file" are the same set: ComfyUI's multipart upload takes the extension from
# here, and so does a stored attachment's filename.
MIME_EXTENSIONS = {"image/png": "png", "image/jpeg": "jpg", "image/webp": "webp"}
REFERENCE_MIMES = tuple(MIME_EXTENSIONS)

# The composition-skill library Orb ships. Seeded only when a stored config has never carried the field -- removing one keeps it
# removed, per `normalize_config`. These IDs are stable and referenced by saved renders; user-authored rows get label-derived
# IDs minted at the persistence boundary instead. The selector reads only `label` and `description`, so those carry the "when to
# use"; `instructions` reach the composer only for the skills it picks.
DEFAULT_SCENE_SKILLS = [
    {
        "id": "first_person_hug",
        "label": "First-person front hug",
        "description": "A frontal embrace in first-person mode.",
        "instructions": "First-person POV, POV hug, camera inside embrace, extremely close-up, camera at chest height, subject directly in front of camera, subject looking up at camera, arms extending around camera, arms framing both sides of foreground, strong foreshortening, upper body filling lower half of frame, only face and shoulders are visible near center.\nThen describe floor if subject is short, or describe ceiling if subject is tall.",
        "enabled": True,
    },
    {
        "id": "first_person_kiss",
        "label": "First-person kiss",
        "description": "A kiss in first-person mode.",
        "instructions": "Example: A close-up shot of character's face, <face and hair detail here>, only face and shoulders are visible. Character's eyes are closed, lips pursed.",
        "enabled": True,
    },
    {
        "id": "first_person_user_back_hug",
        "label": "First-person user back hug",
        "description": "User embraces char from the back in first-person mode.",
        "instructions": "An over-the-shoulder shot of the subject, back view. The subject is facing away from the camera, only back, shoulders and nape visible. Strong foreshortening.",
        "enabled": True,
    },
    {
        "id": "first_person_char_back_hug",
        "label": "First-person char back hug",
        "description": "Char embraces user from the back in first-person mode.",
        "instructions": "First-person POV of the subject, the camera points down to the subject's torso with two arms wrapped around his/her stomach, <outfit here>, his/her feet are visible and unfocused. Describe the ground.",
        "enabled": True,
    },
    {
        "id": "close_up",
        "label": "Close-up",
        "description": "A close-up shot focused on subject(s) of interest.",
        "instructions": "Describe only the things of interest, and explicitly state that only they are visible. Skip all occluded or far-away or irrelevant details.",
        "enabled": True,
    },
]


class SourcePolicy(NamedTuple):
    """What kinds of image a style asks for, and how the kinds combine.

    `kinds` is ordered. `all_of` says whether every kind contributes (`character` then `previous`) or whether the first kind
    that resolves wins and the rest are its fallbacks -- which is what `previous_or_character` has always meant.
    """

    kinds: tuple[str, ...]
    all_of: bool = False


# Where a style's reference images come from; a style without one sends prompts only. The combined `previous_or_character`
# is listed first because it has no cold-start cliff: a style pinned to `previous` alone hard-fails on a new conversation's
# first Visualize.
#
# **One reference image per character.** `character` means the people this render is an image *of*, one image each and never
# the same person twice -- in a solo chat that is one image, in a group it is one per member in frame, in `subjects.py`'s order.
# What a style no longer does is say *which* image goes in *which* slot: position is the subject order, so there is nothing
# positional left to configure and no `cast` ordinal to count. How many actually travel is the render target's to cap.
REFERENCE_SOURCES: dict[str, SourcePolicy] = {
    "previous": SourcePolicy(("previous",)),
    "character": SourcePolicy(("character",)),
    "previous_or_character": SourcePolicy(("previous", "character")),
    "character_and_previous": SourcePolicy(("character", "previous"), all_of=True),
}
# The names this field used to carry, and what a stored one now means. Both asked for a
# likeness of somebody in the scene, which `character` now sends for everyone in frame.
RETIRED_REFERENCE_SOURCES = {"cast": "character", "cast_or_character": "character"}

CONFIG_DEFAULTS: dict[str, Any] = {
    "source": DEFAULT_SOURCE,
    "default_style": "realistic",
    # Default styles leave connection unlinked so source selects the backend until first save. Omit render settings to let
    # _style inherit legacy cloud model/size/quality instead of overwriting them with defaults.
    "styles": [
        {
            "id": "realistic",
            "label": "Realistic",
            "prompt_format": DEFAULT_PROMPT_FORMAT,
            "prompt": "RAW photo, realistic illumination, realistic shadows, photography, photorealistic, cinematic lighting, detailed skin, high contrast",
            "negative_prompt": "cartoon, anime, drawing, paint, flat, illustration, painting, low detail, low quality, worst quality, bad quality, bad perspective",
            "extra_instructions": "",
            "connection": "",
            "checkpoint": "",
            "workflow": "",
        },
        {
            "id": "anime",
            "label": "Anime",
            "prompt_format": DEFAULT_PROMPT_FORMAT,
            "prompt": "masterpiece, best quality, anime illustration, very aesthetic, very detailed, high contrast, good perspective",
            "negative_prompt": "photorealistic, pixelated, 3d render, muddy colors, low quality, worst quality, bad quality, score_1, score_2, bad fingers, missing fingers, fused fingers, bad anatomy, bad hair, bad perspective, bad face",
            "extra_instructions": "",
            "connection": "",
            "checkpoint": "",
            "workflow": "",
        },
    ],
    "pov_mode": DEFAULT_POV_MODE,
    "scene_skills_enabled": False,
    "scene_skills": DEFAULT_SCENE_SKILLS,
    "prompter_reasoning": False,
    "prompter_reference": False,
    "refine_turns": 0,
    "timeout_seconds": 180.0,
    "external_comfy": {
        "api_url": "http://127.0.0.1:8188",
        "api_key": "",
        # A ComfyUI graph is meaningless to any other backend, so this one stays put.
        "user_graphs": [],
        "gpu_swap": False,
        "gpu_swap_restore": False,
    },
    # Connectivity only: an address and a credential, exactly as wide as
    # `external_comfy`'s. What an image looks like belongs to the style.
    "cloud": {
        "provider": "xai",
        # One entry per cloud connection, keyed by provider id. One representative entry ships so the preset-schema coverage
        # walker can see the `api_key` leaf under the map level; it is inert and the panel does not list it until it holds
        # something.
        "providers": {"xai": {"api_key": "", "base_url": ""}},
    },
}

_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9_.-]{0,63}$")


def _text(value: Any, limit: int, default: str = "") -> str:
    return value.strip()[:limit] if isinstance(value, str) else default


def _edge(value: Any, default: int) -> int:
    try:
        pixels = int(float(value))
    except (TypeError, ValueError):
        return default
    return min(MAX_CLOUD_EDGE, max(MIN_CLOUD_EDGE, pixels))


def _enabled(value: Any) -> bool:
    """An opt-out setting that keeps existing configurations enabled."""
    return value if isinstance(value, bool) else True


def _refine_turns(value: Any) -> int:
    """The review budget, 0 (off) through `MAX_REFINE_TURNS`."""
    if isinstance(value, bool):
        return 0
    try:
        turns = int(value)
    except (TypeError, ValueError):
        return 0
    return min(MAX_REFINE_TURNS, max(0, turns))


def _seed_max(value: Any) -> str:
    """An optional inclusive ceiling, stored as decimal text for JS precision."""
    if value is None or value == "" or isinstance(value, bool):
        return ""
    try:
        ceiling = int(value)
    except (TypeError, ValueError):
        return ""
    return str(min(MAX_SEED, max(0, ceiling)))


def _source_name(value: Any) -> str:
    """One stored source name, or "" when it names nothing this build resolves."""
    name = _text(value, 32)
    name = RETIRED_REFERENCE_SOURCES.get(name, name)
    return name if name in REFERENCE_SOURCES else ""


def _first_source(values: Any) -> str:
    """The first live source in a stored *list* of them.

    A style could once point each of its target's slots somewhere of its own, and the entry that fed slot 0 is the one that
    survives: it is the slot every target has, and the one a solo render was always about.
    """
    if not isinstance(values, (list, tuple)):
        return ""
    return next((name for value in values for name in (_source_name(value),) if name), "")


def _reference_source(raw: Mapping[str, Any], legacy_slots: Sequence[Any], legacy_scalar: Any) -> str:
    """Resolve one reference source for all target image inputs.

    Use membership checks: empty means send no reference. Migrate legacy
    positional lists, cloud scalars and graph-pinned sources when raw is absent.
    """
    if "reference_source" in raw:
        return _source_name(raw["reference_source"])
    if "reference_sources" in raw:
        return _first_source(raw["reference_sources"])
    if legacy_slots:
        return _first_source(legacy_slots)
    return _source_name(legacy_scalar)


def _render_target(
    raw: Mapping[str, Any], cloud: Mapping[str, Any], connection: str, workflow: str, legacy_slots: Sequence[str]
) -> dict:
    """Resolve the fields that control one render."""
    # An unlinked style renders on `cloud.provider`, so that is the entry it inherits from -- which is what makes the migration
    # a no-op for what it next produces. Guarded on a non-empty id: `""` is not a connection, and `_cloud` drops an entry keyed
    # by it, so inheriting from one would seed a style off a row that is about to cease to exist.
    entries = cloud.get("providers")
    source_id = connection or _text(cloud.get("provider"), 64)
    entry = entries.get(source_id) if source_id and isinstance(entries, Mapping) else None
    sources = (raw, entry if isinstance(entry, Mapping) else {}, cloud)

    def inherited(name: str) -> Any:
        return next((s[name] for s in sources if isinstance(s, Mapping) and name in s), None)

    quality = _text(inherited("quality"), 16).lower()
    # A graph-bound style deliberately does **not** inherit the lone cloud-block `reference_source`: it reaches every style
    # through the raw cloud block whatever the connection, so honouring it here would silently start uploading conversation
    # images to a ComfyUI server that never asked.
    return {
        # "" means "the provider's own default", resolved at the adapter where the preset table lives -- not substituted here,
        # so relinking to a provider with a different default does not need the stored value rewritten.
        "model": _text(inherited("model"), 256),
        "width": _edge(inherited("width"), DEFAULT_CLOUD_EDGE),
        "height": _edge(inherited("height"), DEFAULT_CLOUD_EDGE),
        "quality": quality if quality in CLOUD_QUALITIES else "",
        # Compatibility is user-owned. Provider refusals are never parsed to mutate these fields behind the user's back.
        "send_seed": _enabled(raw.get("send_seed")),
        "seed_max": _seed_max(raw.get("seed_max")),
        "send_negative_prompt": _enabled(raw.get("send_negative_prompt")),
        "reference_source": _reference_source(raw, legacy_slots, None if workflow else inherited("reference_source")),
    }


def _style(raw: Any, cloud: Mapping[str, Any], legacy_references: Mapping[str, Sequence[str]]) -> dict | None:
    """Resolve one image style entry."""
    if not isinstance(raw, Mapping):
        return None
    sid = _text(raw.get("id"), 64)
    if not _ID_RE.fullmatch(sid):
        return None
    connection = _text(raw.get("connection"), 64)
    if connection and not _ID_RE.fullmatch(connection):
        connection = ""
    prompt_format = _text(raw.get("prompt_format"), 16, DEFAULT_PROMPT_FORMAT).lower()
    if prompt_format not in PROMPT_FORMATS:
        prompt_format = DEFAULT_PROMPT_FORMAT
    # "external_core" was the shipped default graph and no longer exists; a config
    # still naming it must read as "assign a workflow", not as a dangling reference.
    workflow = _text(raw.get("workflow"), 64)
    if workflow == "external_core":
        workflow = ""
    return {
        "id": sid,
        "label": _text(raw.get("label"), 80, sid) or sid,
        "prompt_format": prompt_format,
        "prompt": _text(raw.get("prompt"), 2_000),
        "negative_prompt": _text(raw.get("negative_prompt"), 2_000),
        "extra_instructions": _text(raw.get("extra_instructions"), 2_000),
        "connection": connection,
        "checkpoint": _text(raw.get("checkpoint"), 512),
        "workflow": workflow,
        **_render_target(raw, cloud, connection, workflow, legacy_references.get(workflow) or ()),
    }


def _scene_skill(raw: Any, skill_id: str = "") -> dict | None:
    """Normalize one editable composition skill."""
    if not isinstance(raw, Mapping):
        return None
    skill_id = skill_id or _text(raw.get("id"), 64)
    if not _ID_RE.fullmatch(skill_id):
        return None
    label = _text(raw.get("label"), 80, skill_id).rstrip() or skill_id
    return {
        "id": skill_id,
        "label": label,
        "description": _text(raw.get("description"), 500).rstrip(),
        "instructions": _text(raw.get("instructions"), 4_000).rstrip(),
        "enabled": _enabled(raw.get("enabled")),
    }


def _scene_skill_id_base(raw: Mapping[str, Any]) -> str:
    """Make a readable identifier base from a custom skill's label."""
    label = _text(raw.get("label"), 80).lower()
    base = re.sub(r"[^a-z0-9]+", "_", label).strip("_")[:64]
    return base or "scene_skill"


def _next_scene_skill_id(base: str, unavailable: set[str]) -> str:
    """Return the first bounded ID based on ``base`` that is not in use."""
    candidate = base
    suffix = 2
    while candidate in unavailable:
        tail = f"-{suffix}"
        candidate = base[: 64 - len(tail)] + tail
        suffix += 1
    return candidate


def _scene_skills(candidates: Any) -> list[dict]:
    """Normalize the editable library, allocating IDs for user-authored rows.

    Built-in skills arrive with stable IDs, while custom rows from forms, preset imports, and older saved state may have only a
    label. The selector can only return an ID, so mint one here at the persistence boundary. Label-derived IDs are readable in
    the compact selector catalog and remain stable after this normalized shape is saved.
    """
    entries = candidates if isinstance(candidates, list) else []
    reserved = {
        skill_id
        for raw in entries
        if isinstance(raw, Mapping)
        for skill_id in (_text(raw.get("id"), 64),)
        if _ID_RE.fullmatch(skill_id)
    }
    skills: list[dict] = []
    seen: set[str] = set()
    for raw in entries:
        if not isinstance(raw, Mapping):
            continue
        raw_id = raw.get("id")
        missing_id = raw_id is None or (isinstance(raw_id, str) and not raw_id.strip())
        generated_id = _next_scene_skill_id(_scene_skill_id_base(raw), reserved | seen) if missing_id else ""
        skill = _scene_skill(raw, generated_id)
        if skill and skill["id"] not in seen:
            skills.append(skill)
            seen.add(skill["id"])
        if len(skills) >= _MAX_SCENE_SKILLS:
            break
    return skills


def _slot(value: Any) -> list[str] | None:
    if not isinstance(value, (list, tuple)) or len(value) != 2:
        return None
    node, field = value
    if not isinstance(node, (str, int)) or not isinstance(field, str):
        return None
    node_s, field_s = str(node), field.strip()
    if not node_s or len(node_s) > 64 or not field_s or len(field_s) > 128:
        return None
    return [node_s, field_s]


def _declared_references(raw: Any) -> list[tuple[dict, str]]:
    """This graph's image slots, each paired with the source a legacy config pinned to it.

    The slot is **structural** -- which node inputs load an image is a fact about the graph, discovered at import against
    ComfyUI's `/object_info` -- so it is stored here, for every image widget the importer found rather than only the ones
    pointed somewhere. Where the bytes come from is not a fact about the graph: that is the style's to say, so two styles on one
    workflow can differ and either can send no reference at all. The second element is only what an older config recorded, for
    `_style` to migrate onto the styles using this graph.
    """
    entries: list[tuple[dict, str]] = []
    seen: set[tuple[str, str]] = set()
    for item in raw if isinstance(raw, list) else []:
        if not isinstance(item, Mapping):
            continue
        slot = _slot(item.get("slot"))
        if slot is None:
            continue
        # One entry per widget: two rows on one slot would both resolve and both be recorded, but only the second survives
        # patching, so the record would claim a reference the render never used.
        if (slot[0], slot[1]) in seen:
            continue
        seen.add((slot[0], slot[1]))
        entries.append(
            (
                {"slot": slot, "label": _text(item.get("label"), 120) or f"{slot[0]} — {slot[1]}"},
                _source_name(item.get("source")),
            )
        )
        if len(entries) >= MAX_REFERENCE_SLOTS:
            break
    return entries


def _strip_machine_local_state(graph: dict) -> dict:
    """A deep copy of `graph` with each node's top-level `is_changed` removed.

    ComfyUI's API export embeds `is_changed` -- for a `LoadImage`, a hash of the file on the *exporter's* disk.
    `IsChangedCache.get` returns the client-supplied value verbatim as part of the node's cache signature, so a pinned hash
    masks a change of file contents at an unchanged path and the render returns the previously decoded image. Stripped before
    the size cap is measured.
    """
    stripped = copy.deepcopy(graph)
    for node in stripped.values():
        if isinstance(node, dict):
            node.pop("is_changed", None)
    return stripped


def _user_graph(raw: Any, legacy_sources: dict[str, list[str]] | None = None) -> dict | None:
    """One imported graph, optionally recording what an older config pinned per slot.

    `legacy_sources` is filled in only for a graph that actually parses, and only for the first entry claiming an id -- exactly
    the ones `_unique_by_id` keeps, so the style inheriting from a graph id never inherits from a row that was discarded.
    """
    if not isinstance(raw, Mapping):
        return None
    gid = _text(raw.get("id"), 64)
    graph = raw.get("graph")
    slots_raw = raw.get("slots")
    if not _ID_RE.fullmatch(gid) or not isinstance(graph, dict) or not isinstance(slots_raw, Mapping):
        return None
    graph = _strip_machine_local_state(graph)
    if len(json.dumps(graph, separators=(",", ":"), ensure_ascii=False).encode("utf-8")) > MAX_GRAPH_BYTES:
        return None
    slots: dict[str, Any] = {}
    for name in ("positive", "negative", "seed", "output", "checkpoint", "width", "height"):
        parsed = _slot(slots_raw.get(name))
        if parsed is not None:
            slots[name] = parsed
    # `negative`, `checkpoint` and the two size slots stay optional: a one-encoder prose graph has nothing to map negative to, a
    # self-contained graph keeps its own model, and a graph whose output size comes from a reference image or an aspect-ratio
    # node has no width/height pair to patch. Absent is how "unmapped" is encoded, which is also why no migration is needed for
    # either.
    if not all(name in slots for name in ("positive", "seed", "output")):
        return None
    # Also optional, so a t2i graph normalizes unchanged: a graph that loads no image has no `references` key at all, which is
    # how "not an edit workflow" is encoded. "Off" is not encoded here any more -- it is a style saying `""` for this slot.
    declared = _declared_references(slots_raw.get("references"))
    references = [entry for entry, _ in declared]
    if references:
        slots["references"] = references
    if legacy_sources is not None:
        legacy_sources.setdefault(gid, [source for _, source in declared])
    return {"id": gid, "label": _text(raw.get("label"), 100, gid) or gid, "graph": graph, "slots": slots}


def _is_loopback(hostname: str) -> bool:
    host = hostname.lower()
    return host in ("localhost", "::1", "0:0:0:0:0:0:0:1") or host == "127.0.0.1" or host.startswith("127.")


def _safe_urlsplit(value: str) -> SplitResult | None:
    """Parse a user-entered URL without letting parser errors escape normalization."""
    try:
        return urlsplit(value)
    except ValueError:
        return None


def _is_addressable(parsed: SplitResult | None) -> bool:
    """Whether Orb will talk to this URL at all -- the rule both endpoint fields
    share. Embedded credentials are refused rather than carried: they would ride
    every request URL into logs and back out to the settings form."""
    return bool(
        parsed and parsed.scheme in ("http", "https") and parsed.hostname and not parsed.username and not parsed.password
    )


def _cloud_base_url(value: Any) -> str:
    """A user-supplied cloud endpoint override, or "" to use the preset's own.

    The ComfyUI URL's rules plus one more: a cloud request carries a bearer key on
    every call, so plaintext is tolerable only when the "network" is this machine.
    """
    url = _text(value, 2_048)
    if not url:
        return ""
    parsed = _safe_urlsplit(url)
    if parsed is None or not _is_addressable(parsed):
        return ""
    if parsed.scheme != "https" and not _is_loopback(parsed.hostname or ""):
        return ""
    return url.rstrip("/")


def _cloud_provider_entry(raw: Any) -> dict:
    """Normalize a cloud connection to api_url/api_key.

    Model, size, quality and references belong to styles; _style migrates those
    legacy fields before this discards them on the next write.
    """
    raw = raw if isinstance(raw, Mapping) else {}
    return {"api_key": _text(raw.get("api_key"), 2_048), "base_url": _cloud_base_url(raw.get("base_url"))}


def _cloud(raw: Any, provider_override: str = "") -> dict:
    """Resolve cloud image provider settings."""
    raw = raw if isinstance(raw, Mapping) else {}
    defaults = CONFIG_DEFAULTS["cloud"]
    provider = _text(provider_override or raw.get("provider"), 64, defaults["provider"])
    if not _ID_RE.fullmatch(provider):
        provider = defaults["provider"]

    raw_map = raw.get("providers")
    raw_map = raw_map if isinstance(raw_map, Mapping) else {}
    providers: dict[str, dict] = {}
    # The selected provider goes in first, so the cap can never be the reason the
    # credentials the user is actively using are the ones that go missing.
    ordered = [(provider, raw_map.get(provider))] + [(key, value) for key, value in raw_map.items() if key != provider]
    for candidate, entry in ordered:
        pid = _text(candidate, 64)
        if not _ID_RE.fullmatch(pid) or pid in providers:
            continue
        providers[pid] = _cloud_provider_entry(entry)
        if len(providers) >= _MAX_CLOUD_PROVIDERS:
            break

    return {"provider": provider, "providers": providers}


def _unique_by_id(candidates: Any, parse: Any, limit: int) -> list[dict]:
    """Parse each candidate, dropping what does not normalize or repeats an id."""
    items: list[dict] = []
    seen: set[str] = set()
    for candidate in candidates if isinstance(candidates, list) else []:
        item = parse(candidate)
        if item and item["id"] not in seen:
            items.append(item)
            seen.add(item["id"])
        if len(items) >= limit:
            break
    return items


def normalize_config(raw: Mapping[str, Any] | None) -> dict:
    raw = raw if isinstance(raw, Mapping) else {}
    external_value = raw.get("external_comfy")
    external_raw: Mapping[str, Any] = external_value if isinstance(external_value, Mapping) else {}
    url = _text(external_raw.get("api_url"), 2_048, CONFIG_DEFAULTS["external_comfy"]["api_url"])
    if not _is_addressable(_safe_urlsplit(url)):
        url = CONFIG_DEFAULTS["external_comfy"]["api_url"]
    url = url.rstrip("/")

    # Styles were nested inside `external_comfy` before they were shared. The normalizer runs on every read and every write, so
    # a legacy config hoists on first read and persists hoisted on first write -- no DB migration.
    raw_styles = raw.get("styles")
    if not isinstance(raw_styles, list):
        raw_styles = external_raw.get("styles")
    if not isinstance(raw_styles, list):
        raw_styles = CONFIG_DEFAULTS["styles"]
    cloud_value = raw.get("cloud")
    cloud_raw: Mapping[str, Any] = cloud_value if isinstance(cloud_value, Mapping) else {}
    # Graphs parse first because a style inherits from the one it names: the sources now on the style were stored per slot on
    # the graph, and `_user_graph` drops them on the way past, so it hands them out here on its way past instead.
    legacy_references: dict[str, list[str]] = {}
    graphs = _unique_by_id(
        external_raw.get("user_graphs"), partial(_user_graph, legacy_sources=legacy_references), _MAX_USER_GRAPHS
    )
    # The raw cloud block and the legacy map are bound at the call site rather than by
    # widening `_unique_by_id`, which `_user_graph` shares and has neither to pass.
    parse_style = partial(_style, cloud=cloud_raw, legacy_references=legacy_references)
    # The shipped defaults go through the same parse rather than being copied in whole, so every path out of here produces one
    # shape -- and so a config that never stored a style still inherits the cloud block it was configured with.
    styles = _unique_by_id(raw_styles, parse_style, MAX_STYLES) or _unique_by_id(
        CONFIG_DEFAULTS["styles"], parse_style, MAX_STYLES
    )
    # Empty is a deliberate library state. Seed the editable starter only when the field has never existed; a present malformed
    # value normalizes to an empty list rather than resurrecting a skill the user removed.
    raw_scene_skills = raw.get("scene_skills") if "scene_skills" in raw else CONFIG_DEFAULTS["scene_skills"]
    scene_skills = _scene_skills(raw_scene_skills)

    default_style = _text(raw.get("default_style"), 64, styles[0]["id"])
    if default_style not in {s["id"] for s in styles}:
        default_style = styles[0]["id"]
    try:
        timeout = float(raw.get("timeout_seconds", 180.0))
    except (TypeError, ValueError):
        timeout = 180.0

    source = _text(raw.get("source"), 32, DEFAULT_SOURCE)
    if source not in SOURCES:
        source = DEFAULT_SOURCE
    # `source` is derived, not chosen: the form has a connection per style, so which backend routes is a property of the style,
    # not of the config. Kept here only so `_status` and a stored attachment's record still have a global answer -- the render
    # path routes per style through `style_source`, which is this same call with whichever style is actually about to render.
    source, provider_override = style_source(
        {"source": source, "cloud": cloud_raw}, active_style({"styles": styles, "default_style": default_style})
    )

    return {
        "source": source,
        "default_style": default_style,
        "styles": styles,
        "pov_mode": normalize_pov_mode(raw.get("pov_mode")),
        # The current field wins even when explicitly false. The retired field is
        # read only for migration and never appears in normalized output.
        "scene_skills_enabled": (
            raw.get("scene_skills_enabled") is True if "scene_skills_enabled" in raw else raw.get("scene_analysis") is True
        ),
        "scene_skills": scene_skills,
        "prompter_reasoning": raw.get("prompter_reasoning") is True,
        "prompter_reference": raw.get("prompter_reference") is True,
        "refine_turns": _refine_turns(raw.get("refine_turns")),
        "timeout_seconds": min(900.0, max(10.0, timeout)),
        "external_comfy": {
            "api_url": url,
            "api_key": _text(external_raw.get("api_key"), 2_048),
            "user_graphs": graphs,
            "gpu_swap": external_raw.get("gpu_swap") is True,
            "gpu_swap_restore": external_raw.get("gpu_swap_restore") is True,
        },
        "cloud": _cloud(raw.get("cloud"), provider_override),
    }


def style_source(config: Mapping[str, Any], style: Mapping[str, Any]) -> tuple[str, str]:
    """Return the provider source for one style."""
    connection = _text(style.get("connection"), 64) if isinstance(style, Mapping) else ""
    if connection == COMFY_CONNECTION:
        return "external_comfy", ""
    if connection:
        return "cloud", connection
    cloud = config.get("cloud")
    source = _text(config.get("source"), 32, DEFAULT_SOURCE) or DEFAULT_SOURCE
    provider = _text(cloud.get("provider"), 64) if isinstance(cloud, Mapping) else ""
    return source, (provider if source == "cloud" else "")


def active_style(config: Mapping[str, Any]) -> dict:
    """The style the next render will use, unless a trigger names another.

    The one place "which style is in play" is decided when nothing names one: the
    tools-panel card's status line, and any adapter built without a bound style.
    """
    styles = config["styles"]
    return next((s for s in styles if s["id"] == config["default_style"]), styles[0])


def resolve_style(config: Mapping[str, Any], style_id: str) -> dict:
    style = next((s for s in config["styles"] if s["id"] == style_id), None)
    if style is None:
        raise ValueError(f"unknown image style {style_id!r}")
    # An empty workflow stays empty: external mode has no default graph, so the render path turns "no workflow" into an "assign
    # one" error rather than silently substituting.
    return dict(style)


def style_reference_source(style: Mapping[str, Any]) -> str:
    """Where this style draws its one reference image from, or "" for none.

    A bare read rather than `normalize_config`'s guarantee, because `validate_connection`
    walks every style in the config and one hand-edited row must not turn Test connection
    into a 500. Shared by both adapters so neither invents its own read of the field.
    """
    return _text(style.get("reference_source"), 32)


def _reference_images(raw: Mapping[str, Any]) -> list[dict]:
    """The character's reference images, default first, for slots resolving to `character`.

    An image is dropped rather than truncated when oversized (half a base64 payload is not a smaller image), and bytes and mime
    ride together: bytes with no mime cannot be read. A profile saved before there could be several carries its one image as
    `reference_image_b64`, which reads as the first, uncaptioned. An id is kept when valid and unique, since a render's record
    names the image by it; otherwise it derives from the bytes, so it stays put however the list is reordered.
    """
    entries = raw.get("reference_images")
    if not isinstance(entries, (list, tuple)):
        entries = [{"image_b64": raw.get("reference_image_b64"), "mime": raw.get("reference_mime")}]
    images: list[dict] = []
    taken: set[str] = set()
    budget = MAX_REFERENCE_IMAGES_B64
    for entry in entries:
        if len(images) >= MAX_REFERENCE_IMAGES:
            break
        if not isinstance(entry, Mapping):
            continue
        data_raw = entry.get("image_b64")
        data = data_raw.strip() if isinstance(data_raw, str) else ""
        mime = _text(entry.get("mime"), 64).lower()
        if not data or len(data) > min(MAX_REFERENCE_IMAGE_B64, budget) or mime not in REFERENCE_MIMES:
            continue
        budget -= len(data)
        image_id = _text(entry.get("id"), 32)
        if not _IMAGE_ID_RE.match(image_id) or image_id in taken:
            stem = hashlib.sha256(data.encode("ascii", "replace")).hexdigest()[:12]
            image_id, copy_number = stem, 1
            while image_id in taken:
                copy_number += 1
                image_id = f"{stem}-{copy_number}"
        taken.add(image_id)
        images.append(
            {"id": image_id, "caption": _text(entry.get("caption"), REFERENCE_CAPTION_CHARS), "image_b64": data, "mime": mime}
        )
    return images


def normalize_profile(raw: Mapping[str, Any] | None) -> dict:
    raw = raw if isinstance(raw, Mapping) else {}
    return {
        "appearance_prompt": _text(raw.get("appearance_prompt"), 2_000),
        "negative_prompt": _text(raw.get("negative_prompt"), 2_000),
        "reference_images": _reference_images(raw),
    }
