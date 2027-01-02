"""The assistant's proposal store: Apply, Undo, the user's own revision of a proposed text, and what earlier requests left pending.

A proposal is server-owned: it holds the canonical target, the one field it changes (or that it deletes the target), and the
text the preview showed before and after. Apply and Undo name proposals and nothing else, so a client cannot substitute a
target, and the database compares and writes each in one transaction. The one text a client may send is the user's own
revision of a pending edit, which replaces what Apply writes and is shown again before it is applied. The panel's proposals live
in this process only; Orb runs one server process, and a restart leaves every one of them expired. What an agentic fragment
proposes is saved with its run, and decided on through ``saved``.
"""

from __future__ import annotations

import asyncio
import os
import secrets
import time
from collections import OrderedDict
from collections.abc import Awaitable, Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Literal

from ....core import OUTCOME_COLUMNS, outcome_text, with_outcome_text
from ....core.macros import resolve_inline
from ....database import (
    DocumentConflict,
    StaleWrite,
    delete_phrase_group,
    delete_prompt_block,
    delete_world,
    get_character_card,
    get_conversation,
    get_document,
    get_interactive_fragment,
    get_lorebook_entry,
    get_message_by_id,
    get_prompt_block,
    get_world,
    save_message_edit,
    sync_conversations_for_card,
    update_character_card,
    update_document,
    update_interactive_fragment,
    update_lorebook_entry,
    update_mood_fragment,
    update_prompt_block,
    update_user_persona,
)
from ..loop import settled
from .fragments import INTERACTIVE_TEXT_COLUMNS, OUTCOME_PARTS, REQUIRED_TEXT, TEXT_CAPS, fragment_text_problem
from .host import AppReads, AssistantHost, ChatGuards, ChatUnavailable, HostRefusal
from .layout import block_text_problem
from .targets import clip

MAX_PROPOSALS = 32
# As long as the editor's own rename allows.
DOCUMENT_TITLE_CHARS = 200
PROPOSAL_TTL_SECS = 15 * 60
# How much of each pending text a later request is shown, and of all of them together.
_PENDING_TEXT_CHARS = 1500
_PENDING_NOTE_CHARS = 6000

ProposalKind = Literal[
    "character",
    "lorebook_entry",
    "persona",
    "message",
    "world",
    "conversation",
    "phrase_group",
    "mood_fragment",
    "interactive_fragment",
    "document",
    "prompt_block",
]
ProposalAction = Literal["edit", "delete"]
FIELD_LABELS = {
    "description": "Description",
    "personality": "Personality",
    "scenario": "Scenario",
    "first_mes": "First message",
    "mes_example": "Example messages",
    "creator_notes": "Creator notes",
    "name": "Name",
    "title": "Title",
    "content": "Content",
    "tags": "Tags",
    "alternate_greetings": "Alternate greetings",
    "label": "Label",
    "prompt_text": "Prompt text",
    "negative_prompt": "Negative prompt",
    "injection_label": "Injection label",
    "gate_question": "Gate question",
    "condition": "Condition",
    "question": "Question",
    "situation": "Situation",
    "outcome_meaning": "Outcome meaning",
    "outcome_guidance": "Outcome guidance",
    "delete": "Delete",
}


@dataclass(eq=False)
class Proposal:
    id: str
    kind: ProposalKind
    # The canonical target as a committed resource: ``{"kind": ..., <ids>}``.
    target: Mapping[str, Any]
    label: str
    name: str
    # The stored text the preview compares against, and the text Apply writes; a list field's whole list. A delete holds what
    # it removes, as the user reads it, before, and nothing after.
    before: str | list[str]
    after: str | list[str]
    # When the store forgets it: its last change plus the expiry, and once applied, that Apply plus the expiry.
    expires: float
    action: ProposalAction = "edit"
    # A delete's extra word, such as whether a character's chats go with it.
    options: Mapping[str, Any] = field(default_factory=dict)
    # The proposal of an earlier request this one replaced; the store forgot that one when this one was made.
    replaces: str = ""
    lock: asyncio.Lock = field(default_factory=asyncio.Lock)
    # Set the moment the guarded write returns, and returned again to a repeated Apply; cleared by an Undo.
    result: dict[str, Any] | None = None


_clock: Callable[[], float] = time.monotonic


class ProposalStore:
    """Proposals by id, oldest first: the panel's, or those one agentic run goes on from and makes."""

    def __init__(self, held: Sequence[Proposal] = ()) -> None:
        self._held: OrderedDict[str, Proposal] = OrderedDict((proposal.id, proposal) for proposal in held)

    def __iter__(self) -> Iterator[Proposal]:
        return iter(self._held.values())

    def _clean(self) -> None:
        """Forget expired proposals, except one an Apply is still working on."""
        now = _clock()
        for proposal_id in [key for key, item in self._held.items() if item.expires < now and not item.lock.locked()]:
            del self._held[proposal_id]

    def _evict(self) -> bool:
        """Forget the oldest proposal not yet applied, else the oldest applied one; never one an Apply is working on."""
        idle = [item for item in self._held.values() if not item.lock.locked()]
        victim = next((item for item in idle if item.result is None), idle[0] if idle else None)
        if victim is None:
            return False
        del self._held[victim.id]
        return True

    def get(self, proposal_id: str) -> Proposal | None:
        self._clean()
        return self._held.get(proposal_id)

    def add(
        self,
        kind: ProposalKind,
        target: Mapping[str, Any],
        label: str,
        name: str,
        before: str | list[str],
        after: str | list[str],
        *,
        action: ProposalAction = "edit",
        options: Mapping[str, Any] | None = None,
        replaces: Proposal | None = None,
    ) -> Proposal:
        """Hold a new proposal to change field *name* of *target* from *before* to *after*, forgetting the oldest if full.

        *replaces* is an earlier request's proposal for the same change, which the store forgets now: its preview is superseded.
        """
        self._clean()
        if replaces is not None and self._held.get(replaces.id) is replaces and not replaces.lock.locked():
            del self._held[replaces.id]
        while len(self._held) >= MAX_PROPOSALS and self._evict():
            pass
        proposal = Proposal(
            secrets.token_hex(16),
            kind,
            dict(target),
            label,
            name,
            before,
            after,
            expires=_clock() + PROPOSAL_TTL_SECS,
            action=action,
            options=dict(options or {}),
            replaces=replaces.id if replaces is not None else "",
        )
        self._held[proposal.id] = proposal
        return proposal

    def is_open(self, proposal: Proposal) -> bool:
        """Whether *proposal* is still held and not yet applied, so an edit may still stack on it."""
        return self.get(proposal.id) is proposal and proposal.result is None


# What the panel's requests proposed.
PANEL_PROPOSALS = ProposalStore()


def revise(proposal: Proposal, after: str | list[str]) -> None:
    """Replace what *proposal* writes, and keep it for a whole expiry period from now."""
    proposal.after, proposal.expires = after, _clock() + PROPOSAL_TTL_SECS


def retarget_fragment(kind: ProposalKind, old: str, new: str) -> None:
    for proposal in PANEL_PROPOSALS:
        if proposal.kind == kind and proposal.target.get("fragment_id") == old:
            proposal.target = {**proposal.target, "fragment_id": new}


def open_proposals(proposal_ids: Sequence[str]) -> list[Proposal]:
    """The proposals *proposal_ids* name that are still held and not applied: what earlier requests left for the user."""
    held = (PANEL_PROPOSALS.get(proposal_id) for proposal_id in dict.fromkeys(proposal_ids))
    return [proposal for proposal in held if proposal is not None and proposal.result is None]


def change_label(proposal: Proposal) -> str:
    """What *proposal* does, as a sentence names it: "the description of character "Mara"", "deleting world "Ashfall"."""
    if proposal.action == "delete":
        return f"deleting {proposal.label}"
    return f"the {FIELD_LABELS[proposal.name].lower()} of {proposal.label}"


def preview(proposal: Proposal) -> dict[str, Any]:
    """The preview the browser shows with Apply and Cancel; a later one with the same id, or naming it in ``replaces``,
    takes its place."""
    data: dict[str, Any] = {
        "proposal_id": proposal.id,
        "kind": proposal.kind,
        "action": proposal.action,
        "target": dict(proposal.target),
        "label": proposal.label,
        "fields": [
            {"field": proposal.name, "label": FIELD_LABELS[proposal.name], "before": proposal.before, "after": proposal.after}
        ],
        "expires_in_s": PROPOSAL_TTL_SECS,
    }
    if proposal.replaces:
        data["replaces"] = proposal.replaces
    return data


def pending_note(held: Sequence[Proposal], *, gone: bool = False) -> str:
    """The note a request carries about what earlier requests proposed and the user has not applied yet.

    Each pending text is shown so a further edit can build on it, clipped like a read; the server's own copy, never the
    browser's. *gone* says the model was left believing something waits that no longer does; with nothing held it is told
    so, or it would go on treating those proposals as pending.
    """
    if not held:
        return (
            "[Nothing proposed in earlier requests is waiting for the user's Apply any more: each was applied, cancelled or "
            "has expired.]"
            if gone
            else ""
        )
    return (
        "[Proposed in earlier requests and still waiting for the user's Apply. Reads show the stored text, not these. A further "
        "edit to one of these fields builds on its pending text and replaces it on the user's card. Do not propose any of "
        "them again. Anything proposed earlier and not listed was applied, cancelled or has expired.]\n" + proposal_lines(held)
    )


def proposal_lines(proposals: Sequence[Proposal]) -> str:
    """What each of *proposals* would change, a line or its text each."""
    lines: list[str] = []
    room = _PENDING_NOTE_CHARS
    for proposal in proposals:
        if proposal.action == "delete":
            lines.append(f"- Deleting {proposal.label}.")
            continue
        after = proposal.after
        if isinstance(after, list):
            lines.append(f"- An edit to {change_label(proposal)}; its pending list: {clip(after, room)}")
        else:
            shown = clip(after, max(0, min(_PENDING_TEXT_CHARS, room)))
            lines.append(f"- An edit to {change_label(proposal)} ({len(after):,} characters); its pending text:\n{shown}")
        room -= len(lines[-1])
    return "\n".join(lines)


_MISSING = "What this proposal changes no longer exists."
_STALE = "That text changed after the preview, so nothing was applied. Ask again for a fresh preview."
_BUSY = "That chat is generating right now. Apply again once it has finished."
_DOCUMENT_BUSY = "That document is generating right now. Try again once it has finished."


class _Refused(Exception):
    """A verdict other than ``applied``: ``stale``, ``missing`` or ``busy``, with what the user is told."""

    def __init__(self, verdict: str, message: str, **extra: Any) -> None:
        super().__init__(message)
        self.verdict = {"verdict": verdict, "message": message, **extra}


async def _write_message(proposal: Proposal, expected: str, text: str, guards: ChatGuards) -> None:
    """The message edit: admitted under its chat's lane, compared and written with every invariant in one transaction."""
    cid = proposal.target["conversation_id"]
    # Apply is not a chat route, so the deletion fence on chat paths does not cover it; the admission does.
    try:
        async with guards.admitted(cid):
            original = await get_message_by_id(proposal.target["message_id"])
            if await get_conversation(cid) is None or original is None or original["conversation_id"] != cid:
                raise _Refused("missing", _MISSING)
            if not await save_message_edit(original, text, expected=expected):
                raise _Refused("missing", _MISSING)
    except ChatUnavailable as exc:
        # Nothing is recorded: either may pass, and the same proposal can be applied again.
        if exc.reason == "deleting":
            raise _Refused("busy", "That chat is being deleted. Nothing was applied.") from None
        raise _Refused("busy", _BUSY) from None


def _utf16(text: str) -> int:
    return len(text.encode("utf-16-le")) // 2


def spliced_spans(spans: Sequence[Mapping[str, Any]], before: str, after: str, *, generated: bool) -> list[dict[str, int]]:
    """A document's generated spans once its content changed from *before* to *after*, as the editor splices them.

    The change is taken as one stretch, from the first character that differs to the last: spans before it stay, spans after
    it move with the text, and a span reaching into it is cut back to what is left outside. *generated* marks the new
    stretch as generated text. Offsets are the editor's, in UTF-16 units.
    """
    head = len(os.path.commonprefix((before, after)))
    tail = len(os.path.commonprefix((before[head:][::-1], after[head:][::-1])))
    start, old_end = _utf16(before[:head]), _utf16(before[: len(before) - tail])
    new_end = _utf16(after[: len(after) - tail])
    delta = new_end - old_end
    out: list[dict[str, int]] = []
    for span in spans:
        if span["end"] <= start:
            out.append({"start": span["start"], "end": span["end"]})
        elif span["start"] >= old_end:
            out.append({"start": span["start"] + delta, "end": span["end"] + delta})
        else:
            if span["start"] < start:
                out.append({"start": span["start"], "end": start})
            if span["end"] > old_end:
                out.append({"start": new_end, "end": span["end"] + delta})
    if generated and new_end > start:
        out.append({"start": start, "end": new_end})
    return sorted(out, key=lambda span: span["start"])


async def _write_document(proposal: Proposal, expected: str, value: str, guards: ChatGuards, *, generated: bool) -> None:
    """A document's title or content, compared as read and written under the revision read, as the editor's own save is.

    Its content carries the generated spans with it, moved to where the text now is.
    """
    document_id = proposal.target["document_id"]
    if guards.document_busy(document_id):
        raise _Refused("busy", _DOCUMENT_BUSY)
    document = await get_document(document_id)
    if document is None:
        raise _Refused("missing", _MISSING)
    if (document[proposal.name] or "") != expected:
        raise StaleWrite([proposal.name])
    data: dict[str, Any] = {proposal.name: value, "expected_revision": document["revision"]}
    if proposal.name == "content":
        data["generated_spans"] = spliced_spans(document["generated_spans"], expected, value, generated=generated)
    try:
        await update_document(document_id, data)
    except DocumentConflict:
        # Saved again between the read and the write: the editor's text is newer than the preview's.
        raise StaleWrite([proposal.name]) from None


async def _write_interactive(proposal: Proposal, expected: str, value: str) -> object:
    """An interactive fragment's text, compared and written in one transaction; an outcome's text inside its decision column."""
    fid, part = proposal.target["fragment_id"], OUTCOME_PARTS.get(proposal.name)
    if part is None:
        column = INTERACTIVE_TEXT_COLUMNS[proposal.name]
        return await update_interactive_fragment(fid, {column: value}, expected={column: expected})
    row = await get_interactive_fragment(fid)
    if row is None:
        return None
    key = proposal.target["outcome"]
    if outcome_text(row, part, key) != expected:
        raise StaleWrite([proposal.name])
    column = OUTCOME_COLUMNS[part]
    # The whole column as read is the comparison: a change to any outcome, or to the type, since the read is stale.
    held = {column: row[column], "field_type": row["field_type"], "decision_type": row["decision_type"]}
    return await update_interactive_fragment(fid, with_outcome_text(row, part, key, value), expected=held)


async def _write(
    proposal: Proposal, expected: str | list[str], value: str | list[str], guards: ChatGuards, *, undo: bool = False
) -> None:
    """Compare *expected* and write *value* in one transaction, through each target's own write path.

    *undo* is the write that puts an applied edit's stored text back.
    """
    if proposal.kind == "message":
        assert isinstance(expected, str) and isinstance(value, str)
        return await _write_message(proposal, expected, value, guards)
    if proposal.kind == "document":
        assert isinstance(expected, str) and isinstance(value, str)
        # The text an undo puts back was there before the assistant wrote anything.
        return await _write_document(proposal, expected, value, guards, generated=not undo)
    target, before, after = proposal.target, {proposal.name: expected}, {proposal.name: value}
    if proposal.kind == "interactive_fragment":
        assert isinstance(expected, str) and isinstance(value, str)
        if await _write_interactive(proposal, expected, value) is None:
            raise _Refused("missing", _MISSING)
        return None
    if proposal.kind == "mood_fragment":
        written: object = await update_mood_fragment(target["fragment_id"], after, expected=before)
    elif proposal.kind == "character":
        written = await update_character_card(target["character_id"], after, expected=before)
    elif proposal.kind == "prompt_block":
        written = await update_prompt_block(target["block_id"], after, target["profile_id"], expected=before)
    elif proposal.kind == "lorebook_entry":
        written = await update_lorebook_entry(target["entry_id"], after, expected=before, world_id=target["world_id"])
    else:
        written = await update_user_persona(target["persona_id"], after, expected=before)
    if written is None:
        raise _Refused("missing", _MISSING)


async def _delete_character(target: Mapping[str, Any], options: Mapping[str, Any], host: AssistantHost) -> bool:
    try:
        return await host.delete_character(target["character_id"], bool(options.get("delete_chats")))
    except HostRefusal as exc:
        raise _Refused("busy", f"{exc}. Nothing was deleted.") from None


async def _delete_entry(target: Mapping[str, Any], _options: Mapping[str, Any], host: AssistantHost) -> bool:
    world, entry = await get_world(target["world_id"]), await get_lorebook_entry(target["entry_id"])
    if world is None or entry is None or entry["world_id"] != world["id"]:
        return False
    return await host.delete_lore_entry(world, entry)


async def _delete_chat(target: Mapping[str, Any], _options: Mapping[str, Any], host: AssistantHost) -> bool:
    cid = target["conversation_id"]
    if await get_conversation(cid) is None:
        return False
    # The chat list's own delete stops a running reply first; a change reviewed in a card waits for it instead.
    if host.chat_busy(cid):
        raise _Refused("busy", _BUSY)
    try:
        return await host.delete_chat(cid)
    except HostRefusal as exc:
        raise _Refused("busy", f"{exc}.") from None


async def _delete_message(target: Mapping[str, Any], _options: Mapping[str, Any], host: AssistantHost) -> bool:
    cid, mid = target["conversation_id"], target["message_id"]
    message = await get_message_by_id(mid)
    if message is None or message["conversation_id"] != cid:
        return False
    if host.chat_busy(cid):
        raise _Refused("busy", _BUSY)
    try:
        return await host.delete_message(cid, mid)
    except HostRefusal as exc:
        raise _Refused("busy", f"{exc}.") from None


async def _delete_world(target: Mapping[str, Any], _options: Mapping[str, Any], _host: AssistantHost) -> bool:
    return await delete_world(target["world_id"])


async def _delete_phrase_group(target: Mapping[str, Any], _options: Mapping[str, Any], _host: AssistantHost) -> bool:
    return await delete_phrase_group(target["group_id"])


async def _delete_block(target: Mapping[str, Any], _options: Mapping[str, Any], _host: AssistantHost) -> bool:
    return await delete_prompt_block(target["block_id"], target["profile_id"])


_DELETERS: dict[str, Callable[[Mapping[str, Any], Mapping[str, Any], AssistantHost], Awaitable[bool]]] = {
    "character": _delete_character,
    "lorebook_entry": _delete_entry,
    "conversation": _delete_chat,
    "message": _delete_message,
    "world": _delete_world,
    "phrase_group": _delete_phrase_group,
    "prompt_block": _delete_block,
}


async def _sync_card(proposal: Proposal) -> None:
    """What the card route does after its write, in its own commit: safe to repeat, so a repeated Apply runs it again, and
    one that failed is retried until it succeeds."""
    if proposal.kind == "character" and proposal.action == "edit":
        card = await get_character_card(proposal.target["character_id"])
        if card is not None:
            await sync_conversations_for_card(proposal.target["character_id"], card)


async def _apply(proposal: Proposal, host: AssistantHost) -> dict[str, Any]:
    """Write *proposal* once and keep the answer; a repeated Apply returns that answer without comparing again."""
    repeated = proposal.result is not None
    if proposal.result is None:
        if proposal.action == "delete":
            if not await _DELETERS[proposal.kind](proposal.target, proposal.options, host):
                raise _Refused("missing", _MISSING)
            summary = f"Deleted {proposal.label}."
            resources = [{**proposal.target, "deleted": True}]
        else:
            try:
                await _write(proposal, proposal.before, proposal.after, host)
            except StaleWrite:
                raise _Refused("stale", _STALE, fields=[proposal.name]) from None
            summary = f"Applied the edit to {change_label(proposal)}."
            resources = [dict(proposal.target)]
        proposal.result = {"verdict": "applied", "summary": summary, "resources": resources}
        proposal.expires = _clock() + PROPOSAL_TTL_SECS
    await _sync_card(proposal)
    return {**proposal.result, "repeated": True} if repeated else proposal.result


def _expired(proposal_id: str) -> dict[str, Any]:
    message = "This proposal has expired or is unknown to the server. Ask again."
    return {"proposal_id": proposal_id, "verdict": "expired", "message": message}


async def apply_proposals(proposal_ids: Sequence[str], host: AssistantHost) -> list[dict[str, Any]]:
    """One verdict per proposal, each compared and written on its own, under its own lock.

    Concurrent and repeated Applies of one proposal wait for the first and return its answer. Once admitted a write settles
    whole, through a dropped connection too: a cancelled await proves nothing about whether SQLite committed.
    """
    verdicts = []
    for proposal_id in dict.fromkeys(proposal_ids):
        proposal = PANEL_PROPOSALS.get(proposal_id)
        if proposal is None:
            verdicts.append(_expired(proposal_id))
            continue
        async with proposal.lock:
            verdict = await apply_verdict(proposal, host)
        verdicts.append({"proposal_id": proposal_id, **verdict})
    return verdicts


async def apply_verdict(proposal: Proposal, host: AssistantHost) -> dict[str, Any]:
    try:
        return await settled(_apply(proposal, host))
    except _Refused as refused:
        return refused.verdict


async def undo_verdict(proposal: Proposal, guards: ChatGuards) -> dict[str, Any]:
    try:
        return await settled(_undo(proposal, guards))
    except _Refused as refused:
        return refused.verdict


async def _undo(proposal: Proposal, guards: ChatGuards) -> dict[str, Any]:
    if proposal.action == "delete":
        raise _Refused("refused", "A delete cannot be undone.")
    if proposal.result is None:
        raise _Refused("refused", "That edit has not been applied, so there is nothing to undo.")
    try:
        await _write(proposal, proposal.after, proposal.before, guards, undo=True)
    except StaleWrite:
        raise _Refused("stale", "The text changed after the edit was applied, so it was left as it is.") from None
    # Pending again: the card offers Apply once more, and a further edit may build on it.
    proposal.result = None
    proposal.expires = _clock() + PROPOSAL_TTL_SECS
    await _sync_card(proposal)
    return {
        "verdict": "undone",
        "summary": f"Undid the edit to {change_label(proposal)}.",
        "resources": [dict(proposal.target)],
    }


async def undo_proposals(proposal_ids: Sequence[str], guards: ChatGuards) -> list[dict[str, Any]]:
    """Put back the stored text of each applied edit *proposal_ids* names, where it still holds what Apply wrote.

    ``undone`` returns the proposal to pending; ``stale``, the text changed since; ``missing``, ``busy`` and ``expired`` as for
    Apply; ``refused``, a delete or an edit not applied.
    """
    verdicts = []
    for proposal_id in dict.fromkeys(proposal_ids):
        proposal = PANEL_PROPOSALS.get(proposal_id)
        if proposal is None:
            verdicts.append(_expired(proposal_id))
            continue
        async with proposal.lock:
            verdict = await undo_verdict(proposal, guards)
        verdicts.append({"proposal_id": proposal_id, **verdict})
    return verdicts


_FRAGMENT_KINDS = frozenset(("mood_fragment", "interactive_fragment"))


async def _fragment_problem(proposal: Proposal, text: str, rules: AppReads) -> str:
    """Why the user's *text* cannot become the fragment or block text *proposal* edits, as the edit tool would refuse it; or
    nothing."""
    if proposal.kind == "prompt_block":
        block = await get_prompt_block(proposal.target["block_id"], proposal.target["profile_id"])
        return _MISSING if block is None else block_text_problem(block, proposal.name, text)
    if proposal.kind == "mood_fragment":
        cap = TEXT_CAPS[proposal.name]
        return f"That is {len(text):,} characters; it may be at most {cap:,}." if len(text) > cap else ""
    if proposal.kind != "interactive_fragment":
        return ""
    row = await get_interactive_fragment(proposal.target["fragment_id"])
    if row is None:
        return _MISSING
    return fragment_text_problem(row, proposal.name, str(proposal.target.get("outcome") or ""), text, rules)


async def revise_proposal(proposal_id: str, text: str, rules: AppReads) -> dict[str, Any]:
    """Make *text*, the user's own, what the pending edit *proposal_id* writes; answers its new preview.

    Only a pending edit of a text field can be revised: a list is edited item by item, and a delete has no text.
    """
    proposal = PANEL_PROPOSALS.get(proposal_id)
    if proposal is None:
        return _expired(proposal_id)
    async with proposal.lock:
        if problem := await revision_problem(proposal, text, rules):
            return {"proposal_id": proposal_id, "verdict": "refused", "message": problem}
        # A message's macros resolve here, as when it was proposed, so Apply commits the text this preview shows.
        revise(proposal, resolve_inline(text) if proposal.kind == "message" else text)
        return {"proposal_id": proposal_id, "verdict": "revised", "proposal": preview(proposal)}


async def revision_problem(proposal: Proposal, text: str, rules: AppReads) -> str:
    """Why the user's own *text* cannot become what *proposal* writes, or nothing."""
    if proposal.result is not None:
        return "That edit is already applied."
    if proposal.action != "edit" or not isinstance(proposal.after, str):
        return "Only a text edit can be revised."
    after = resolve_inline(text) if proposal.kind == "message" else text
    fragment_required = proposal.kind in _FRAGMENT_KINDS and proposal.name in REQUIRED_TEXT
    block_required = proposal.kind == "prompt_block" and proposal.name == "label"
    required = proposal.name in ("name", "title") or proposal.kind == "message" or fragment_required or block_required
    if required and not after.strip():
        return "That cannot be left empty."
    if problem := await _fragment_problem(proposal, after, rules):
        return problem
    if proposal.kind == "document" and proposal.name == "title" and len(after) > DOCUMENT_TITLE_CHARS:
        return f"A document's title may be at most {DOCUMENT_TITLE_CHARS} characters."
    return "That is the stored text unchanged." if after == proposal.before else ""
