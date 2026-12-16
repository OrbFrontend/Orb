"""Resolve and replay image-generation reference slots."""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, replace
from typing import Any, NamedTuple

from ..toolkit import (
    EVICTED_MARKER,
    get_character_avatar,
    get_user_attachments_for_message,
    get_workflow_attachment_by_id,
    get_workflow_character_state,
)
from .config import REFERENCE_MIMES, REFERENCE_SOURCES, WORKFLOW_ID, SourcePolicy, normalize_profile
from .engine import ImageGenerationError
from .engine.contracts import RenderTarget, ResolvedReference, reference_slot_key
from .engine.display_encode import normalize_reference
from .prompts import ReferenceChoice
from .subjects import Subject

# Bytes, mime and the origin they can be re-fetched by -- what every fetch here answers.
Fetched = tuple[bytes, str, str]
# A fetch plus the caption of the saved character image it is, "" for any other image.
Captioned = tuple[bytes, str, str, str]


class Draw(NamedTuple):
    """One candidate image for a slot: the chat's previous image, or one of a subject's images.

    `subject` indexes the render's subjects; `view` names one of that subject's saved images, "" for their default.
    """

    kind: str
    subject: int = 0
    view: str = ""


_PREVIOUS = Draw("previous")

# How each source reads in an error message. The names the import picker uses.
SOURCE_LABELS = {"previous": "the previous image in the chat", "character": "the character reference image"}

# How far back a `previous` slot looks, in messages on this branch. Unbounded, the first render in a conversation permanently
# retires the character reference: `previous_or_character` would find *something* forever after, and an image from two hundred
# messages ago would outrank a likeness the user set on purpose.
_PREVIOUS_LOOKBACK_MESSAGES = 30


def _bytes_from_row(row: Mapping[str, Any] | None) -> tuple[bytes, str] | None:
    """Decoded image bytes off an attachment row, or None when unusable.

    An evicted row holds the sentinel rather than base64; that, a row that does not decode, and a mime outside `REFERENCE_MIMES`
    all fall through to the next candidate rather than raising, so one bad row cannot block a walk-back. The mime check is not
    merely ``image/*``: a HEIC, AVIF or SVG upload would reach the backend as undecodable bytes inside a body labelled as
    something else.
    """
    payload = (row or {}).get("data_b64")
    mime = (row or {}).get("mime_type")
    if not isinstance(payload, str) or not payload or payload == EVICTED_MARKER:
        return None
    if not isinstance(mime, str) or mime.lower() not in REFERENCE_MIMES:
        return None
    try:
        data = base64.b64decode(payload, validate=True)
    except (ValueError, TypeError):
        return None
    return (data, mime.lower()) if data else None


def _rows(message: Mapping[str, Any], key: str) -> list[Mapping[str, Any]]:
    rows = message.get(key)
    return [row for row in (rows if isinstance(rows, (list, tuple)) else []) if isinstance(row, Mapping)]


def _active_generated_image(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The image_gen attachment this message is actually *showing*.

    Reroll siblings share a group root whose `active_sibling_id` names the one on screen (NULL means the newest), and the latest
    group wins. Same rule the chat renderer uses, so a reference is the image the user is looking at.
    """
    ours = [a for a in _rows(message, "workflow_attachments") if a.get("workflow_id") == WORKFLOW_ID]
    if not ours:
        return None
    by_id = {a.get("id"): a for a in ours}

    def root(attachment: Mapping[str, Any]) -> Any:
        parent = attachment.get("parent_attachment_id")
        return parent if parent is not None and parent in by_id else attachment.get("id")

    newest = max((root(a) for a in ours), key=lambda key: (key is not None, key))
    siblings = sorted((a for a in ours if root(a) == newest), key=lambda a: a.get("id") or 0)
    active_id = (by_id.get(newest) or {}).get("active_sibling_id")
    return next((s for s in siblings if s.get("id") == active_id), siblings[-1])


def _uploaded_image(message: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """The newest upload on this message that Orb accepts as a reference.

    Filtered on the mime alone: `_bytes_from_row` would decode a multi-megabyte payload here and again at the point of use.
    """
    uploads = [a for a in _rows(message, "user_attachments") if str(a.get("mime_type") or "").lower() in REFERENCE_MIMES]
    return uploads[-1] if uploads else None


def _previous_image(history: Sequence[Mapping[str, Any]], anchor_id: int) -> tuple[bytes, str, str] | None:
    """The newest usable image on this branch before the anchor.

    The anchor is excluded, or a regenerate would feed the image already on the message back in as its own reference and edit
    the previous render instead of the scene. A user's own upload counts, and its origin carries the message id too since user
    attachments are only readable per-message.
    """
    scanned = 0
    for message in reversed(list(history)):
        if message.get("id") == anchor_id:
            continue
        scanned += 1
        if scanned > _PREVIOUS_LOOKBACK_MESSAGES:
            return None
        for row, prefix in (
            (_active_generated_image(message), "attachment"),
            (_uploaded_image(message), f"upload:{message.get('id')}"),
        ):
            resolved = _bytes_from_row(row)
            if resolved is not None:
                return resolved[0], resolved[1], f"{prefix}:{(row or {}).get('id')}"
    return None


def saved_views(subject: Subject | None) -> list[Mapping[str, Any]]:
    """The subject's saved reference images, default first, as `normalize_profile` keeps them."""
    images = (subject.profile or {}).get("reference_images") if subject is not None else None
    return [image for image in images if isinstance(image, Mapping)] if isinstance(images, (list, tuple)) else []


def _character_origin(origin: str) -> tuple[str, str]:
    """The card and saved image a `character:<card id>[#<view>]` origin names; ("", "") for any other origin.

    The view is "" for the card image, or for a record made before a character could have several images.
    """
    kind, _, ident = origin.partition(":")
    if kind != "character":
        return "", ""
    card, mark, view = ident.rpartition("#")
    return (card, view) if mark else (ident, "")


def origin_card(origin: str) -> str:
    """The card a `character:` origin draws from, or "" for any other origin."""
    return _character_origin(origin)[0]


async def _subject_image(subject: Subject | None, view: str = "") -> Captioned | None:
    """The subject's likeness: the saved image *view* names, else their default one, falling back to the card image -- a
    genuine likeness, always present, so this source works before anything is uploaded.

    The origin is keyed by card id and view, which is what lets a replay re-fetch it years later with no conversation in hand
    -- `_origin_bytes` reads `character:<card id>#<view>` back. A view since deleted reads as the default, like any other
    change to this setting.

    A subject with no card -- a narrator, or a render whose primary card was deleted -- is a missing source, and the caller
    falls through to the next name in the list.
    """
    character_id = subject.card_id if subject is not None else None
    if not character_id:
        return None
    images = saved_views(subject)
    image = next((image for image in images if view and image.get("id") == view), images[0] if images else None)
    if image is not None:
        try:
            data = base64.b64decode(str(image.get("image_b64") or ""), validate=True)
        except (ValueError, TypeError):
            data = b""
        if data:
            origin = f"character:{character_id}#{image.get('id')}"
            return data, str(image.get("mime") or "image/png"), origin, str(image.get("caption") or "")
    try:
        avatar = await get_character_avatar(character_id)
    except (ValueError, TypeError):
        # A card whose stored avatar is not decodable base64 is a missing source,
        # not a failed render: the walk-back has other candidates to try.
        return None
    if avatar and avatar[0]:
        return avatar[0], avatar[1] or "image/png", f"character:{character_id}", ""
    return None


def _constraints(entry: Mapping[str, Any]) -> dict:
    """Per-slot mime/size policy, as the slot's own record states it.

    Data-driven rather than threaded down from the hook: each adapter states what its slots accept, so nothing above here knows
    which backend is active. A slot that states nothing gets the shared defaults.
    """
    limits: dict[str, Any] = {}
    mimes = entry.get("mimes")
    if isinstance(mimes, (list, tuple)) and mimes:
        limits["allowed"] = tuple(str(m) for m in mimes)
    max_bytes = entry.get("max_bytes")
    if isinstance(max_bytes, int) and not isinstance(max_bytes, bool) and max_bytes > 0:
        limits["max_bytes"] = max_bytes
    return limits


def _required(entry: Mapping[str, Any]) -> bool:
    """Whether this slot's render is impossible without an image.

    A ComfyUI graph built around a `LoadImage` is -- rendering it unfilled submits the exporter's stale filename. A cloud
    provider's synthetic slot is not, since the same model has a plain generations endpoint one field away, so it degrades with
    a note. Declared by the adapter, because it is a fact about the backend.
    """
    return entry.get("required") is not False


async def _resolved(
    slot: Any, source: str, data: bytes, mime: str, origin: str, label: str = "", **limits: Any
) -> ResolvedReference:
    # Bounding is PIL work, so it goes off-thread like the display re-encode does.
    source_digest = hashlib.sha256(data).hexdigest()
    data, mime = await asyncio.to_thread(normalize_reference, data, mime, **limits)
    return ResolvedReference(
        slot=(str(slot[0]), str(slot[1])),
        source=source,
        data=data,
        mime=mime,
        origin=origin,
        digest=hashlib.sha256(data).hexdigest(),
        source_digest=source_digest,
        label=label,
    )


def _unresolved(label: str, draw: Sequence[Draw]) -> ImageGenerationError:
    tried = " or ".join(SOURCE_LABELS.get(element.kind, element.kind) for element in draw) or "any configured source"
    return ImageGenerationError(
        f"This workflow needs a reference image for {label}, but {tried} is not available. "
        "Generate or upload an image in this chat first, or set a character reference image in settings."
    )


NO_REFERENCE_INPUTS = "This image style has no reference image inputs. Choose a style or backend that accepts references."


def unsupported_reference(mime: str) -> ImageGenerationError:
    accepted = ", ".join(kind.removeprefix("image/").upper() for kind in REFERENCE_MIMES)
    return ImageGenerationError(f"That image is {mime or 'of an unknown type'}; a reference image must be {accepted}.")


def explicit_source(style_source: str, *, likeness: bool) -> str:
    """The reference source of a render given one image to work from, whatever the style's own setting.

    The image fills the `previous` role. A style that always draws a likeness keeps it when the render has a character to
    draw it from; `plan_slots` gives the image a slot first.
    """
    keeps = likeness and style_source in ("character", "character_and_previous")
    return "character_and_previous" if keeps else "previous"


async def _chat_row(origin: str) -> tuple[Mapping[str, Any], int] | None:
    """The row an `attachment:` or `upload:` origin names, bytes included, and its message id; None when there is none."""
    kind, _, ident = origin.partition(":")
    if kind == "attachment" and ident.isdigit():
        row = await get_workflow_attachment_by_id(int(ident))
        return (row, int(row["message_id"])) if row is not None else None
    if kind == "upload":
        # "upload:<message id>:<attachment id>" -- user attachments are only readable per-message, so the origin carries both.
        message_id, _, attachment_id = ident.partition(":")
        if message_id.isdigit() and attachment_id.isdigit():
            for row in await get_user_attachments_for_message(int(message_id)):
                if row.get("id") == int(attachment_id):
                    return row, int(message_id)
    return None


async def origin_row(origin: str) -> tuple[Mapping[str, Any], int]:
    """The row an `attachment:` or `upload:` origin names, bytes included, and its message id; raises naming why not."""
    if origin.partition(":")[0] not in ("attachment", "upload"):
        raise ImageGenerationError(
            "A reference names a chat image as attachment:<id> or an upload as upload:<message id>:<id>."
        )
    found = await _chat_row(origin)
    if found is None:
        raise ImageGenerationError("That chat image no longer exists.")
    return found


def _rendered_from(row: Mapping[str, Any]) -> str:
    """The prompt one of this workflow's whole-scene renders was drawn from; empty for an upload, an edit, or another workflow."""
    if row.get("workflow_id") != WORKFLOW_ID:
        return ""
    try:
        recorded = json.loads(row.get("generation_metadata") or "{}")
    except ValueError:
        return ""
    if not isinstance(recorded, dict) or recorded.get("reference"):
        return ""
    prompt = recorded.get("prompt")
    return prompt.strip() if isinstance(prompt, str) else ""


async def explicit_reference(origin: str) -> tuple[Fetched, str]:
    """The image a render was explicitly given, by origin, and the prompt it was rendered from when that describes it (empty
    otherwise); raises naming why it cannot be used."""
    row, _ = await origin_row(origin)
    mime = str(row.get("mime_type") or "").lower()
    if row.get("data_b64") == EVICTED_MARKER:
        raise ImageGenerationError(
            "That chat image's bytes were cleared from storage; restore the image on its message first, or choose another one."
        )
    if mime not in REFERENCE_MIMES:
        raise unsupported_reference(mime)
    found = _bytes_from_row(row)
    if found is None:
        raise ImageGenerationError("That chat image's stored bytes could not be read.")
    return (found[0], found[1], origin), _rendered_from(row)


def previous_image(history: Sequence[Mapping[str, Any]], anchor_id: int) -> Fetched | None:
    """The chat image a `previous` source would draw, found once for the whole render.

    Hoisted out of the resolver because the *plan* depends on it: `previous_or_character` sends one image when the chat has one
    and one per character when it does not, so how many slots the render even asks for cannot be known until this is answered.
    """
    return _previous_image(history, anchor_id)


def last_reply_image(history: Sequence[Mapping[str, Any]], anchor_id: int) -> Fetched | None:
    """The generated image on the reply just before the anchor, or on the turns since.

    Narrower than `previous_image` on purpose: this is what the prompter is shown, and an image from several replies back shows
    a scene the story has left. The walk stops at the first earlier assistant message, image or not. Uploads never count, since
    the prompter already sees them in the conversation.
    """
    for message in reversed(list(history)):
        if message.get("id") == anchor_id:
            continue
        row = _active_generated_image(message)
        resolved = _bytes_from_row(row)
        if resolved is not None:
            return resolved[0], resolved[1], f"attachment:{(row or {}).get('id')}"
        if message.get("role") == "assistant":
            return None
    return None


def plan_slots(
    target: RenderTarget,
    subjects: Sequence[Subject],
    *,
    previous: Fetched | None,
    chosen: bool = False,
    views: Mapping[int, Sequence[str]] | None = None,
) -> tuple[dict, ...]:
    """Plan the reference slots for a render.

    *chosen* says `previous` is an image picked for this render: it keeps a slot when likenesses would fill them all. *views*
    maps a subject's index to the saved images the prompter picked for it, first one first: the first fills the subject's slot
    in place of its default, and the rest fill slots that are left over.
    """
    views = views or {}
    source = target.reference_source
    policy = REFERENCE_SOURCES.get(source)
    if policy is None:
        return ()
    if target.reference_slots:
        # Structural: the graph owns the inputs, while the round owns whose likeness each input carries. `_derived_draw` puts
        # the reply speaker first and then assigns one distinct in-frame character per remaining slot. A graph may still declare
        # more required inputs than a solo round can fill, so surplus slots deliberately reuse the first image instead of
        # submitting the stale filenames exported with the workflow.
        draws = _derived_draw(policy, subjects, len(target.reference_slots), previous is not None, chosen, views)
        return tuple(
            {**dict(entry), "draw": draws[index]} if index < len(draws) else {**dict(entry), "draw": draws[0], "surplus": True}
            for index, entry in enumerate(target.reference_slots)
        )
    template = target.reference_template
    capacity = max(0, int(target.reference_capacity))
    if not capacity or not template:
        return ()
    node = str(template.get("slot_prefix") or "reference")
    return tuple(
        {
            **{key: value for key, value in template.items() if key != "slot_prefix"},
            "slot": [node, f"image_{index}"],
            "source": source,
            "label": "Reference image" if index == 0 else f"Reference image {index + 1}",
            "draw": draw,
        }
        for index, draw in enumerate(_derived_draw(policy, subjects, capacity, previous is not None, chosen, views))
    )


def _derived_draw(
    policy: SourcePolicy,
    subjects: Sequence[Subject],
    capacity: int,
    has_previous: bool,
    chosen: bool,
    views: Mapping[int, Sequence[str]],
) -> list[tuple[Draw, ...]]:
    """Return distinct images for a homogeneous reference array.

    Every in-frame subject gets one image before any gets a second, so a picked extra view only ever takes a slot that would
    otherwise be empty or repeat the first image.
    """
    drawable = [index for index, subject in enumerate(subjects) if subject.card_id]
    planned: list[tuple[Draw, ...]] = []
    for kind in policy.kinds:
        if kind == "previous":
            if has_previous:
                planned.append((_PREVIOUS,))
        else:
            planned.extend((Draw("character", index, (views.get(index) or ("",))[0]),) for index in drawable)
        if not policy.all_of and planned:
            break
    if not planned:
        return [tuple(Draw(kind) for kind in policy.kinds)]
    picked = (_PREVIOUS,)
    if chosen and picked in planned:
        # The render edits this image, and an edit model edits its first image: the image leads, likenesses follow, and
        # a short array cuts a likeness rather than the image.
        planned = [picked, *(draw for draw in planned if draw != picked)]
    planned = planned[:capacity]
    pictured = [draw[0].subject for draw in planned if draw[0].kind == "character"]
    extras = [(Draw("character", index, view),) for index in pictured for view in views.get(index, ())[1:]]
    return [*planned, *extras][:capacity]


def _reference_choices(slots: Sequence[Mapping[str, Any]], subjects: Sequence[Subject]) -> tuple[ReferenceChoice, ...]:
    """The saved images the prompter may pick from: every image of each person a slot pictures, when they have several.

    A person with one image has nothing to choose, so is left out, and a render with no such person offers nothing.
    """
    pictured: list[int] = []
    for entry in slots:
        draw = entry.get("draw")
        first = draw[0] if draw else None
        if first is not None and first.kind == "character" and first.subject < len(subjects) and first.subject not in pictured:
            pictured.append(first.subject)
    choices: list[ReferenceChoice] = []
    for index in pictured:
        images = saved_views(subjects[index])
        if len(images) < 2:
            continue
        for rank, image in enumerate(images):
            key = f"ref{len(choices) + 1}"
            choices.append(
                ReferenceChoice(key, index, subjects[index].name, str(image["id"]), str(image.get("caption") or ""), rank == 0)
            )
    return tuple(choices)


def _reference_room(target: RenderTarget, slots: Sequence[Mapping[str, Any]]) -> int:
    """How many slots a second view of a person could take: a graph's surplus inputs, or a provider's unused capacity."""
    if target.reference_slots:
        return sum(1 for entry in slots if entry.get("surplus"))
    return max(0, int(target.reference_capacity) - len(slots))


# A pick is the id at the start of what the prompter wrote: a small model often copies the whole catalog row.
_PICK_RE = re.compile(r"\s*(ref\d+)\b", re.IGNORECASE)


def _picked_views(choices: Sequence[ReferenceChoice], picks: Sequence[str], room: int) -> dict[int, list[str]]:
    """The prompter's picks, as each subject's chosen views in order; unknown ids, repeats and extras past *room* drop."""
    by_key = {choice.key: choice for choice in choices}
    views: dict[int, list[str]] = {}
    extras = 0
    for pick in picks:
        matched = _PICK_RE.match(pick) if isinstance(pick, str) else None
        choice = by_key.get(matched.group(1).lower()) if matched else None
        if choice is None:
            continue
        subject_views = views.setdefault(choice.subject, [])
        if choice.view in subject_views:
            continue
        if subject_views:
            if extras >= room:
                continue
            extras += 1
        subject_views.append(choice.view)
    return views


@dataclass
class ReferencePlan:
    """A fresh render's references, before and after the prompter picks among the saved views it is offered.

    The prompter picks while it composes: it is deciding the framing there anyway, so the pick costs no call of its own. Until
    it answers, each person's default image stands in, which is what the prompt is written around. `memo` keeps every image
    as bounded, so a re-plan bounds only the images it adds.
    """

    target: RenderTarget
    subjects: Sequence[Subject]
    previous: Fetched | None
    chosen: bool
    slots: tuple[dict, ...]
    references: tuple[ResolvedReference, ...]
    choices: tuple[ReferenceChoice, ...]
    room: int
    memo: dict

    @property
    def referenced_subjects(self) -> list[tuple[int, str]]:
        """Map each character's first resolved image to its name for the composer.

        A spare input can repeat the first image until the composer picks an extra view. Only the primary positions
        are fixed when we write the prompt.
        """
        names = {subject.card_id: subject.name for subject in self.subjects if subject.card_id and subject.name}
        primary = []
        for position, reference in enumerate(self.references, 1):
            if name := names.pop(origin_card(reference.origin), None):
                primary.append((position, name))
        return primary

    async def repick(self, picks: Sequence[str]) -> dict[int, list[str]]:
        """Re-plan around the prompter's picks and answer them by subject; nothing changes when it picked nothing usable."""
        views = _picked_views(self.choices, picks, self.room)
        if views:
            self.slots = plan_slots(self.target, self.subjects, previous=self.previous, chosen=self.chosen, views=views)
            self.references = await resolve_references(
                self.slots, subjects=self.subjects, previous=self.previous, memo=self.memo
            )
        return views


async def plan_references(
    target: RenderTarget, subjects: Sequence[Subject], *, previous: Fetched | None, chosen: bool
) -> ReferencePlan:
    """Plan and resolve a fresh render's references, each person's default image first.

    *chosen* says `previous` is an image picked for this render, which a target with no image inputs cannot take.
    """
    slots = plan_slots(target, subjects, previous=previous, chosen=chosen)
    if chosen and not slots:
        raise ImageGenerationError(NO_REFERENCE_INPUTS)
    memo: dict = {}
    references = await resolve_references(slots, subjects=subjects, previous=previous, memo=memo)
    return ReferencePlan(
        target,
        subjects,
        previous,
        chosen,
        slots,
        references,
        _reference_choices(slots, subjects),
        _reference_room(target, slots),
        memo,
    )


async def resolve_references(
    entries: Sequence[Mapping[str, Any]],
    *,
    subjects: Sequence[Subject] = (),
    previous: Fetched | None = None,
    memo: dict | None = None,
) -> tuple[ResolvedReference, ...]:
    """Resolve bytes for a fresh render.

    *memo* keeps each image as bounded for a slot's limits, keyed by origin: bounding a large image takes most of a second, and
    neither a graph input that repeats an image nor a re-plan after the prompter's picks should pay for it again.
    """
    if not entries:
        return ()
    memo = {} if memo is None else memo
    cache: dict[Draw, Captioned | None] = {}
    resolved: list[ResolvedReference] = []
    for entry in entries:
        slot = entry.get("slot")
        draw: Sequence[Draw] = entry.get("draw") or ()
        found: Captioned | None = None
        for element in draw:
            if element not in cache:
                if element.kind == "previous":
                    cache[element] = (*previous, "") if previous is not None else None
                else:
                    subject = subjects[element.subject] if element.subject < len(subjects) else None
                    cache[element] = await _subject_image(subject, element.view)
            found = cache[element]
            if found is not None:
                break
        if found is None:
            if _required(entry):
                raise _unresolved(str(entry.get("label") or (slot[0] if slot else "this workflow")), draw)
            continue
        pair = (str(slot[0]), str(slot[1])) if slot else ("", "")
        limits = _constraints(entry)
        key = (found[2], tuple(sorted(limits.items())))
        if key not in memo:
            memo[key] = await _resolved(pair, "", *found, **limits)
        resolved.append(replace(memo[key], slot=pair, source=str(entry.get("source") or "")))
    return tuple(resolved)


def replay_slots(target: RenderTarget, recorded: Sequence[Mapping[str, Any]]) -> tuple[dict, ...]:
    """The slots a *replay's* recorded references land in.

    A replay is about a render that already happened, so its slot count comes from the record rather than from today's cast:
    rehydrating a two-hander must ask for two images however many people are on screen now. A structural backend answers with
    its declared inputs as always; a derived one is handed as many slots as the record has, bounded by what it can still carry.
    """
    if target.reference_slots:
        return tuple(dict(entry) for entry in target.reference_slots)
    template = target.reference_template
    # A style with its reference switched off has nowhere to put a recorded one, even on a provider with the room: "off" is an
    # answer about this render, not about the backend, and the caller discloses the drop rather than quietly re-sending.
    if not template or target.reference_source not in REFERENCE_SOURCES:
        return ()
    node = str(template.get("slot_prefix") or "reference")
    wanted = min(len(recorded), max(0, int(target.reference_capacity)))
    return tuple(
        {
            **{key: value for key, value in template.items() if key != "slot_prefix"},
            "slot": [node, f"image_{index}"],
            "source": target.reference_source,
            "label": "Reference image" if index == 0 else f"Reference image {index + 1}",
        }
        for index in range(wanted)
    )


async def _origin_bytes(origin: str) -> tuple[bytes, str, str] | None:
    """The bytes an origin names now, their mime, and the caption of the saved view it names, if any."""
    kind = origin.partition(":")[0]
    if kind in ("attachment", "upload"):
        found = await _chat_row(origin)
        data = _bytes_from_row(found[0]) if found is not None else None
        return (*data, "") if data is not None else None
    card, view = _character_origin(origin)
    if card:
        # The card's *current* image, not a snapshot: this origin addresses a
        # setting rather than a chat message, so changing it and rerolling applies.
        profile = await get_workflow_character_state(card, WORKFLOW_ID)
        subject = Subject(member_id="", card_id=card, name="", profile=normalize_profile(profile))
        current = await _subject_image(subject, view)
        return (current[0], current[1], current[3]) if current else None
    return None


def _pair_with_slots(
    recorded: Sequence[Mapping[str, Any]], slots: Sequence[Mapping[str, Any]]
) -> list[tuple[Mapping[str, Any], Mapping[str, Any] | None]]:
    """Which of *this* render's slots carries each recorded reference.

    Matched by slot id first, so an unchanged target replays byte-identically. What is left over is matched **positionally**,
    which is what makes replay work across backends: a cloud reference is recorded against the synthetic ``("cloud",
    "image_0")`` and a ComfyUI one against a node id, so the two never match by key. A recorded reference with no slot left
    pairs with ``None``; the caller drops it and discloses that rather than submitting it nowhere.
    """
    # Tracked by index, never by value: two slots on one target can be equal dicts,
    # and removing "the equal one" would consume the wrong slot.
    by_key: dict[tuple[str, str], int] = {}
    for index, slot in enumerate(slots):
        key = reference_slot_key(slot.get("slot"))
        if key is not None and key not in by_key:
            by_key[key] = index
    taken: set[int] = set()
    matched: list[int | None] = []
    for entry in recorded:
        key = reference_slot_key(entry.get("slot"))
        index = by_key.get(key) if key is not None else None
        if index is not None and index not in taken:
            taken.add(index)
            matched.append(index)
        else:
            matched.append(None)
    free = (index for index in range(len(slots)) if index not in taken)
    pairs: list[tuple[Mapping[str, Any], Mapping[str, Any] | None]] = []
    for entry, index in zip(recorded, matched, strict=True):
        if index is None:
            index = next(free, None)
        pairs.append((entry, slots[index] if index is not None else None))
    return pairs


async def refetch_references(recorded: Any, *, slots: Sequence[Mapping[str, Any]] = ()) -> tuple[ResolvedReference, ...]:
    """Reload references strictly from recorded origins; never re-resolve on reroll.

    Fail on missing, evicted or changed origins. Target slots supply current MIME/
    size policy; omitting slots echoes unbounded records for non-rendering callers.
    """
    entries = [entry for entry in recorded if isinstance(entry, Mapping)] if isinstance(recorded, (list, tuple)) else []
    if not entries:
        _require_all_filled(slots, ())
        return ()
    resolved: list[ResolvedReference] = []
    for entry, target in _pair_with_slots(entries, slots):
        slot = target.get("slot") if target is not None else entry.get("slot")
        origin = str(entry.get("origin") or "")
        if reference_slot_key(entry.get("slot")) is None or not origin:
            raise ImageGenerationError("This image's reference is no longer recorded; regenerate it instead of rerolling")
        if slots and target is None:
            # Nowhere to put it on this render. The caller discloses the drop.
            continue
        found = await _origin_bytes(origin)
        if found is None:
            raise ImageGenerationError(
                "The reference image this render used is gone, so it cannot be reproduced exactly. "
                "Regenerate the image instead of rerolling it."
            )
        limits = _constraints(target) if target is not None else {}
        reference = await _resolved(slot, str(entry.get("source") or ""), found[0], found[1], origin, label=found[2], **limits)
        _verify_unchanged(entry, reference)
        resolved.append(reference)
    _require_all_filled(slots, resolved)
    return tuple(resolved)


def _require_all_filled(slots: Sequence[Mapping[str, Any]], resolved: Sequence[ResolvedReference]) -> None:
    """Refuse a replay that leaves a slot the render cannot run without.

    The only thing a style change on reroll is refused for: a target needing more images than the record holds. Recorded slots
    naming another graph's node ids is not one -- the origins never did, and `_pair_with_slots` re-keys them.
    """
    filled = {reference_slot_key(reference.slot) for reference in resolved}
    missing = [slot for slot in slots if _required(slot) and reference_slot_key(slot.get("slot")) not in filled]
    if not missing:
        return
    labels = ", ".join(str(slot.get("label") or "reference image") for slot in missing)
    raise ImageGenerationError(
        f"This style needs a reference image the stored image did not record ({labels}), so it cannot be "
        "reproduced by a reroll. Regenerate the image under this style instead."
    )


def _verify_unchanged(entry: Mapping[str, Any], reference: ResolvedReference) -> None:
    """Refuse a replay whose origin now holds different bytes than it recorded.

    Compared on `source_digest`, taken before the destination's policy touches the bytes, so a reference re-keyed onto another
    backend's slot is not accused of changing merely because it converted differently. A `character:` origin is exempt -- it
    addresses a *setting*, and "change the reference, then reroll" is documented to apply -- and a record predating the field
    carries no digest.
    """
    if reference.origin.startswith("character:"):
        return
    recorded = entry.get("source_digest")
    if not isinstance(recorded, str) or not recorded or recorded == reference.source_digest:
        return
    raise ImageGenerationError(
        "The reference image this render used has been replaced since, so the image cannot be reproduced "
        "exactly. Regenerate the image instead of rerolling it."
    )
