"""The assistant's reviewed edits: seven tools that propose a change to existing text and write nothing.

A field an earlier request already proposed an edit to, and the user has not applied, is edited on from that pending text: the
new proposal replaces the earlier one on the user's card.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, Literal

from pydantic import Field, create_model

from ....core.macros import resolve_inline
from ....database import get_active_path, greeting_rerolls
from ..contracts import MAX_ITEM_CHARS, AssistantTool, ToolArguments, ToolFailure, ToolOutput, ToolSet, ViewContext
from .fragments import MOOD_TEXT_FIELDS, TEXT_CAPS, check_field_applies, fragment_text, fragment_text_problem
from .host import AssistantHost
from .layout import block_field, block_label, block_of, block_text_problem, check_block_field, profile_name
from .proposals import DOCUMENT_TITLE_CHARS, PANEL_PROPOSALS, Proposal, ProposalStore, change_label, preview, revise
from .skills import skill_pointer
from .targets import (
    CHARACTER_LIST_FIELDS,
    CharacterField,
    CharacterListField,
    character_field,
    character_of,
    chat_field,
    chat_in_view,
    document_field,
    document_of,
    entry_field,
    entry_of,
    fragment_field,
    interactive_fragment_of,
    message_label,
    message_of,
    mood_fragment_of,
    persona_of,
    quoted,
    world_field,
)

# What one argument may carry, and the longest field a whole-field rewrite may replace. Longer text is refused, never cut: a
# change to a field that long names the part to change in find.
_EDIT_CHARS = MAX_ITEM_CHARS

# How a read marks the place it shortened a text. Edits refuse text carrying it: it is the reader's note, not the field's.
_CLIP_MARK = re.compile(r"…\[\+\d+ chars\]")

# A tag as long as a new card's tag.
_TAG_CHARS = 60

_FIND = (
    "Text to replace, copied exactly from the field; every occurrence changes. Empty: `text` becomes the whole field, only "
    "for a field you have read whole."
)
_TEXT = "The new text, in place of `find` or of the whole field; empty with `find` deletes it."
_ESCAPES = {"n": "\n", "r": "\r", "t": "\t", '"': '"', "\\": "\\", "/": "/"}


def _unescaped(text: str) -> str:
    """*text* with JSON string escapes decoded: a read shows a field JSON-encoded, and a copy of it as shown carries them."""
    return re.sub(r'\\(["\\/nrt])', lambda match: _ESCAPES[match[1]], text)


_LOOKALIKES = ('"“”„', "'‘’", "-–—")


def _loosely(find: str) -> re.Pattern[str]:
    """*find* matching through what a copy tends to retype: quote and dash styles, an ellipsis, runs of whitespace."""

    def token(match: re.Match[str]) -> str:
        text = match[0]
        if text.isspace():
            return r"\s+"
        if text in ("...", "…"):
            return r"(?:\.\.\.|…)"
        alike = next((group for group in _LOOKALIKES if text in group), None)
        return f"[{re.escape(alike)}]" if alike else re.escape(text)

    return re.compile(re.sub(r"\s+|\.\.\.|.", token, find, flags=re.DOTALL))


def _edited(before: str, args: Any, reread: str) -> str:
    """The field after *args*: with no find, *text* whole; otherwise every occurrence of find replaced by *text*.

    *reread* tells the model how to read this field whole, for a refusal that needs it to.
    """
    if _CLIP_MARK.search(args.text) and not _CLIP_MARK.search(before):
        raise ToolFailure(
            "The text contains a marker like …[+N chars]: a read puts it where it shortened a field, and it is not part of "
            f"the field. {reread} Then send only the field's real text. Nothing was proposed."
        )
    if not args.find:
        if len(before) > _EDIT_CHARS:
            raise ToolFailure(
                f"That field is {len(before)} characters, more than a whole-field rewrite may replace ({_EDIT_CHARS}). Name "
                f"the part to change in find, once for each part. {reread} Nothing was proposed."
            )
        return args.text
    find, text = args.find, args.text
    if find not in before:
        find, text = _unescaped(find), _unescaped(text)
        if find not in before:
            pattern = _loosely(find)
            if not pattern.search(before):
                raise ToolFailure(f"The find text does not occur in that field. {reread} Then copy the text exactly.")
            return pattern.sub(lambda _match: text, before)
    return before.replace(find, text)


_STACKED = "Added on top of the edit already proposed for this field: the one proposal now holds both."

_STALE_EARLIER = (
    "An earlier request proposed an edit to this field, but the stored text has changed since, so that preview could never "
    "apply. This edit starts from the stored text and replaces it. Nothing has changed yet."
)


def _preview(proposal: Proposal, note: str) -> ToolOutput:
    """The tool's result for *proposal* as it now stands, and the preview the browser shows with Apply and Cancel."""
    before, after = proposal.before, proposal.after
    listed = isinstance(after, list)
    key, unit = ("items", "items") if listed else ("chars", "characters")
    data = {
        "proposed": change_label(proposal),
        f"before_{key}": len(before),
        f"after_{key}": len(after),
        **({"note": note} if note else {}),
    }
    return ToolOutput(
        data,
        f"Proposed an edit to {change_label(proposal)} ({len(before):,} → {len(after):,} {unit}); nothing changes until it "
        "is applied.",
        {"proposal_id": proposal.id, **{key: value for key, value in proposal.target.items() if key != "kind"}},
        proposal=preview(proposal),
    )


_LIST_FIELDS = (
    "tags and alternate_greetings are lists, edited one item a call: an empty find adds `text` as an item; a find naming a "
    "whole item replaces it with `text`, or removes it when text is empty."
)


def _edit_args(name: str, *, lists: bool = False, **target: Any) -> type[ToolArguments]:
    """An edit tool's arguments: what it targets, then the text to find and the text to put there.

    Removing a list item takes no text, so with *lists* the text may be left out.
    """
    return create_model(
        name,
        __base__=ToolArguments,
        **target,
        find=(str, Field(default="", max_length=_EDIT_CHARS, description=_FIND)),
        text=(str, Field("" if lists else ..., max_length=_EDIT_CHARS, description=_TEXT)),
    )


_CHAT = (str, chat_field())

_CharacterEdit = _edit_args(
    "_CharacterEdit",
    lists=True,
    character_id=(str, character_field()),
    field=(Literal[CharacterField, "name", CharacterListField], ...),
    index=(
        int,
        Field(
            default=0,
            ge=0,
            description="alternate_greetings only: one greeting's number, from 1, in the list as this request's earlier "
            "edits leave it. find and text then edit that greeting's text as a field's; both empty remove it.",
        ),
    ),
)

_EntryEdit = _edit_args(
    "_EntryEdit",
    world_id=(str, world_field()),
    entry_id=(int, entry_field()),
    field=(Literal["name", "content"], ...),
)

_PersonaEdit = _edit_args(
    "_PersonaEdit",
    persona_id=(int, Field(ge=1, description="The persona, from list_personas.")),
    field=(Literal["name", "description"], ...),
)

_MessageEdit = _edit_args(
    "_MessageEdit", conversation_id=_CHAT, message_id=(int, Field(ge=1, description="The message, from read_messages."))
)

_DocumentEdit = _edit_args("_DocumentEdit", document_id=(str, document_field()), field=(Literal["title", "content"], ...))

_MoodFragmentEdit = _edit_args("_MoodFragmentEdit", fragment_id=(str, fragment_field()), field=(Literal[MOOD_TEXT_FIELDS], ...))

_InteractiveFragmentEdit = _edit_args(
    "_InteractiveFragmentEdit",
    fragment_id=(str, fragment_field()),
    field=(
        Literal[
            "label",
            "description",
            "injection_label",
            "gate_question",
            "condition",
            "question",
            "situation",
            "outcome_meaning",
            "outcome_guidance",
        ],
        ...,
    ),
    outcome=(str, Field(default="", max_length=64, description="outcome_meaning and outcome_guidance: which outcome.")),
)

_PromptBlockEdit = _edit_args("_PromptBlockEdit", block_id=(str, block_field()), field=(Literal["label", "content"], ...))

_GREETING_REROLLS = (
    "Message {id} is this chat's opening greeting, and it still holds random macros such as {{{{roll}}}} that roll again each "
    "time the chat is shown, until the user sends a first message. Its text changes on every view, so no preview of it could "
    "ever apply. Nothing was proposed. Tell the user to edit the greeting with the Edit button on it in the chat, which keeps "
    "the text as written; or, once they have sent a message, it stays fixed and can be edited here."
)

_UNDONE = (
    "That returns the field to its stored text, undoing the edit already proposed for it. Nothing changed: that edit is still "
    "proposed. If the user no longer wants it, tell them to Cancel it on the card."
)

_ON_PENDING = (
    "This field already has an edit proposed in this request, and a further edit works on the text with that edit made, not "
    "the stored text a read shows."
)


def _list_edit(args: Any) -> Callable[[list[str], str], list[str]]:
    """How *args* change a list field: add `text` as an item, or replace or remove the whole item `find` names."""
    text = _item(args.text, args.field) if args.text.strip() else ""
    find = args.find.strip()
    if not find and not text:
        raise ToolFailure(f"{_LIST_FIELDS} Both were empty. Nothing was proposed.")

    def edit(base: list[str], _reread: str) -> list[str]:
        if not find:
            if text in base:
                raise ToolFailure(f"{args.field} already holds {json.dumps(text, ensure_ascii=False)}. Nothing was proposed.")
            return [*base, text]
        named = find if find in base else _unescaped(find)
        if named not in base:
            raise ToolFailure(
                f"find names no item of {args.field}, which holds {json.dumps(base, ensure_ascii=False)[:1000]}. "
                "Copy one whole item. Nothing was proposed."
            )
        if not text:
            return [item for item in base if item != named]
        replaced = [text if item == named else item for item in base]
        return list(dict.fromkeys(replaced)) if args.field == "tags" else replaced

    return edit


def _item_edit(args: Any) -> Callable[[list[str], str], list[str]]:
    """How *args* change the one item their index names: its text edited as a text field's is, or with nothing given removed."""

    def edit(base: list[str], reread: str) -> list[str]:
        if args.index > len(base):
            raise ToolFailure(f"index is an item's number from 1 to {len(base)}. Nothing was proposed.")
        head, tail = base[: args.index - 1], base[args.index :]
        if not args.find and not args.text:
            return [*head, *tail]
        text = _edited(base[args.index - 1], args, reread)
        if not text.strip():
            raise ToolFailure(
                "An item cannot be left empty: its index with find and text both empty removes it. Nothing was proposed."
            )
        return [*head, text, *tail]

    return edit


def _item(text: str, field: str) -> str:
    """*text* as a new list item, checked and stripped."""
    item = text.strip()
    if _CLIP_MARK.search(item):
        reread = 'read_character with fields ["alternate_greetings"] and a greeting\'s index reads it whole.'
        raise ToolFailure(
            "The text contains a marker like …[+N chars], which a read puts where it shortened text. "
            f"{reread} Then send the item's real text. Nothing was proposed."
        )
    if field == "tags" and len(item) > _TAG_CHARS:
        raise ToolFailure(f"A tag is at most {_TAG_CHARS} characters. Nothing was proposed.")
    return item


def proposal_key(target: Mapping[str, Any], name: str) -> str:
    """The one slot a target's field (or its delete) holds among the proposals a request knows of."""
    return json.dumps([dict(target), name], sort_keys=True)


def build_edit_tools(
    view: ViewContext, host: AssistantHost, held: Sequence[Proposal] = (), proposals: ProposalStore = PANEL_PROPOSALS
) -> list[AssistantTool]:
    """The edit tools, bound to the request's view and to *held*, the pending edits earlier requests proposed. What they propose is
    put in *proposals*, which has those too.

    The run holds one proposal per target and field: a later edit to a field it already proposed an edit to is made on that
    proposal's pending text and updates the same proposal, so its preview always compares the stored text with the result of
    every edit the request made to it. A field with a held edit is edited on from that edit's pending text, into a new proposal
    that replaces it.
    """

    tools = ToolSet()
    pending: dict[str, Proposal] = {proposal_key(item.target, item.name): item for item in held if item.action == "edit"}
    earlier = {item.id for item in held}

    def propose(
        target: dict[str, Any],
        label: str,
        name: str,
        stored: str | list[str],
        args: Any,
        reread: str,
        *,
        required: str = "",
        list_edit: Callable[[list[str], str], list[str]] | None = None,
        check: Callable[[str], str] | None = None,
    ) -> ToolOutput:
        """Propose the edit *args* make to field *name* of *target*; *required* names a field that may not be left empty.

        A list field takes *list_edit*, which makes its new list from the stored one or the one already proposed. *check*
        says why a new text cannot be stored, or nothing.
        """
        kind = target["kind"]
        key = proposal_key(target, name)
        held = pending.get(key)
        if held is not None and not proposals.is_open(held):
            # Applied, expired or forgotten meanwhile: this edit starts a new proposal from the stored text.
            held = None
        inherited = held is not None and held.id in earlier
        note = _STACKED if held is not None else ""
        if inherited and held is not None and held.before != stored:
            # The stored text moved under an earlier request's preview, which can never apply: start from what is stored.
            base, note = stored, _STALE_EARLIER
        else:
            base = stored if held is None else held.after
        reread = reread if held is None else f"{_ON_PENDING} {reread}"
        if list_edit is not None:
            assert isinstance(base, list)
            after: str | list[str] = list_edit(base, reread)
        else:
            assert isinstance(base, str)
            after = _edited(base, args, reread)
        if kind == "message" and isinstance(after, str):
            # Inline macros resolve once, here, as the edit route resolves them on save: Apply commits this exact text, so a
            # random macro cannot roll a second time and save something the preview did not show.
            after = resolve_inline(after)
        if required and isinstance(after, str) and not after.strip():
            raise ToolFailure(f"{required} cannot be left empty. Nothing was proposed.")
        if check is not None and isinstance(after, str) and (problem := check(after)):
            raise ToolFailure(f"{problem} Nothing was proposed.")
        if after == base:
            raise ToolFailure("That leaves the text exactly as it is, so there is nothing to propose.")
        if held is not None and after == stored:
            raise ToolFailure(_UNDONE)
        if held is None or inherited:
            pending[key] = proposals.add(kind, target, label, name, stored, after, replaces=held)
            return _preview(pending[key], note)
        revise(held, after)
        return _preview(held, note)

    @tools.add(
        "confirm",
        _CharacterEdit,
        "Propose an edit to a character: its name, a text field (description, personality, scenario, first_mes (first "
        f"message), mes_example (example messages), creator_notes), or a list field. {_LIST_FIELDS}",
    )
    async def edit_character(args: Any) -> ToolOutput:
        card = await character_of(args.character_id, view)
        target = {"kind": "character", "character_id": card.get("id")}
        label = f"character {quoted(card.get('name'))}"
        if args.index and args.field != "alternate_greetings":
            raise ToolFailure("index is only for alternate_greetings. Nothing was proposed.")
        if args.field in CHARACTER_LIST_FIELDS:
            reread = (
                f'read_character with fields ["alternate_greetings"] and index {args.index} reads it whole, one page per '
                "text_offset."
                if args.index
                else ""
            )
            return propose(
                target,
                label,
                args.field,
                [str(item) for item in card.get(args.field) or []],
                args,
                reread,
                list_edit=_item_edit(args) if args.index else _list_edit(args),
            )
        if args.field == "name":
            reread = "read_character shows the name."
            return propose(target, label, "name", str(card.get("name") or ""), args, reread, required="A character's name")
        reread = f'read_character with fields ["{args.field}"] reads it whole, one page per text_offset.'
        return propose(target, label, args.field, str(card.get(args.field) or ""), args, reread)

    @tools.add("confirm", _EntryEdit, "Propose an edit to a lore entry's name or content.")
    async def edit_lore_entry(args: Any) -> ToolOutput:
        world, entry = await entry_of(args.world_id, args.entry_id, view)
        reread = "list_lore_entries with entry_id reads the entry whole: its name, and its content one page per text_offset."
        target = {"kind": "lorebook_entry", "world_id": world["id"], "entry_id": entry["id"]}
        label = f"lore entry {quoted(entry['name'])} in {quoted(world['name'])}"
        required = "An entry's name" if args.field == "name" else ""
        return propose(target, label, args.field, str(entry[args.field] or ""), args, reread, required=required)

    @tools.add("confirm", _PersonaEdit, "Propose an edit to a persona's name or description.")
    async def edit_persona(args: Any) -> ToolOutput:
        persona = await persona_of(args.persona_id)
        reread = (
            "list_personas with persona_id reads the persona whole: its name, and its description one page per text_offset."
        )
        target = {"kind": "persona", "persona_id": persona["id"]}
        label, before = f"persona {quoted(persona['name'])}", str(persona[args.field] or "")
        required = "A persona's name" if args.field == "name" else ""
        return propose(target, label, args.field, before, args, reread, required=required)

    @tools.add(
        "confirm",
        _MessageEdit,
        "Propose an edit to one chat message's text. Inline macros such as {{roll}} resolve in the preview.",
    )
    async def edit_message(args: Any) -> ToolOutput:
        conv = await chat_in_view(args.conversation_id, view, host, changes=True, idle=True)
        cid = conv["id"]
        message = await message_of(cid, args.message_id)
        if await greeting_rerolls(cid, message["id"]):
            raise ToolFailure(_GREETING_REROLLS.format(id=message["id"]))
        reread = "read_messages with message_id reads that message whole, one page per text_offset."
        target = {"kind": "message", "conversation_id": cid, "message_id": message["id"]}
        label = f"{message_label(await get_active_path(cid), message['id'])} in {quoted(conv['title'])}"
        return propose(target, label, "content", message["content"] or "", args, reread, required="A message")

    @tools.add(
        "confirm",
        _DocumentEdit,
        "Propose an edit to a document's title or its saved content. A document is long: change its content one passage "
        "at a time, named in find.",
    )
    async def edit_document(args: Any) -> ToolOutput:
        document = await document_of(args.document_id, view)
        reread = "read_document reads the saved content, one page per offset."
        target = {"kind": "document", "document_id": document["id"]}
        label = f"document {quoted(document['title'])}"
        if args.field == "content":
            return propose(target, label, "content", document["content"] or "", args, reread)

        def check(text: str) -> str:
            cap = DOCUMENT_TITLE_CHARS
            return f"A document's title may be at most {cap} characters." if len(text) > cap else ""

        return propose(
            target, label, "title", document["title"] or "", args, reread, required="A document's title", check=check
        )

    @tools.add(
        "confirm", _MoodFragmentEdit, "Propose an edit to a mood fragment's label, description, prompt text or negative prompt."
    )
    async def edit_mood_fragment(args: Any) -> ToolOutput:
        fragment = await mood_fragment_of(args.fragment_id)
        reread = f'read_fragment with kind "mood", its fragment_id and field "{args.field}" reads it whole.'
        target = {"kind": "mood_fragment", "fragment_id": fragment["id"]}
        label = f"mood fragment {quoted(fragment['label'])}"
        required = {"label": "A fragment's label", "prompt_text": "A mood's prompt text"}.get(args.field, "")
        cap = TEXT_CAPS[args.field]

        def check(text: str) -> str:
            return f"That is {len(text):,} characters; a {args.field} may be at most {cap:,}." if len(text) > cap else ""

        stored = str(fragment[args.field] or "")
        return propose(target, label, args.field, stored, args, reread, required=required, check=check)

    @tools.add(
        "confirm",
        _InteractiveFragmentEdit,
        "Propose an edit to an interactive fragment's text: label, description, injection_label; a recast, rewrite, "
        f"feedback or agentic fragment's condition (its language: {skill_pointer('conditions')}); a recast or rewrite fragment's "
        f"gate_question; a decision's question, situation (its macros: {skill_pointer('decisions')}), or one outcome's meaning "
        "(what it means, for the Judge) or guidance (what the story does on it).",
    )
    async def edit_interactive_fragment(args: Any) -> ToolOutput:
        fragment = await interactive_fragment_of(args.fragment_id)
        check_field_applies(fragment, args.field, args.outcome)
        target: dict[str, Any] = {
            "kind": "interactive_fragment",
            "fragment_id": fragment["id"],
            **({"outcome": args.outcome} if args.outcome else {}),
        }
        label = f"fragment {quoted(fragment['label'])}" + (f", outcome {quoted(args.outcome)}" if args.outcome else "")
        outcome = f', outcome "{args.outcome}"' if args.outcome else ""
        reread = f'read_fragment with kind "interactive", its fragment_id and field "{args.field}"{outcome} reads it whole.'
        stored = fragment_text(fragment, args.field, args.outcome) or ""

        def check(text: str) -> str:
            return fragment_text_problem(fragment, args.field, args.outcome, text, host, to_model=True)

        return propose(target, label, args.field, stored, args, reread, check=check)

    @tools.add(
        "confirm",
        _PromptBlockEdit,
        "Propose an edit to a prompt block of the active profile's layout: a custom block's label or text, or an editable "
        "built-in block's text, which must keep its placeholder (such as {{scene_guidance}}).",
    )
    async def edit_prompt_block(args: Any) -> ToolOutput:
        row = await block_of(args.block_id)
        check_block_field(row, args.field)
        target = {"kind": "prompt_block", "profile_id": row["profile_id"], "block_id": row["id"]}
        label = block_label(row, await profile_name(row["profile_id"]))
        reread = "read_prompt_block reads the block whole, its text one page per text_offset."
        required = "A block's label" if args.field == "label" else ""

        def check(text: str) -> str:
            return block_text_problem(row, args.field, text)

        return propose(target, label, args.field, row[args.field], args, reread, required=required, check=check)

    return tools
