"""The tools an agentic fragment works with: the assistant's own, held to the chats and pages the fragment may reach."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import replace
from typing import Any

from pydantic import Field, create_model

from ....core import AGENTIC_TOOLS, AgenticFragment, text_hash
from ....core.settings import Settings
from ..contracts import (
    MAX_RESULT_CHARS,
    AssistantTool,
    NoArguments,
    ToolArguments,
    ToolFailure,
    ToolOutput,
    ToolSet,
    ViewContext,
    encode_result,
)
from .deletes import build_delete_tools
from .edits import build_edit_tools
from .host import AssistantHost
from .reads import MAX_MESSAGES, build_read_tools, text_page
from .saved import RunProposals
from .search import DESCRIPTION, FoundIn, SearchArgs, found_in, found_summary, hit_rows, search_branches
from .sources import MAX_SOURCES, Sources
from .targets import ChatScope, SearchedChats, clip
from .web import build_web_tools

_DEFAULT_MESSAGES = 8
_MESSAGE_CHARS = 1200
_TITLE_CHARS = 120
_ROWS_BUDGET = MAX_RESULT_CHARS - 400
_HANDOVER_CHARS = 4000


# Where a search looked, as the Inspector's steps name it.
SEARCHED: Mapping[SearchedChats, str] = {
    "this_chat": "this chat",
    "character_chats": "chats with the current cast",
    "every_chat": "every chat",
}


class _SearchArgs(SearchArgs):
    chats: SearchedChats = Field(
        default="character_chats",
        description="Where to look. this_chat: only this chat. character_chats: this chat and the others with its characters, "
        "without those the user played only as another persona. every_chat: the whole library. Take the narrowest your "
        "instructions call for.",
    )


class _ReadArgs(ToolArguments):
    message_id: int = Field(default=0, ge=0, description="Read around this message, from a result. 0: this chat's latest.")
    number: int = Field(default=0, ge=0, description="The same, by a message's #N in this chat.")
    before_message_id: int = Field(default=0, ge=0, description="Read what comes before this message: a page's earlier_from.")
    count: int = Field(
        default=_DEFAULT_MESSAGES, ge=1, le=MAX_MESSAGES, description="Messages to read; 1 with message_id reads it whole."
    )
    text_offset: int = Field(default=0, ge=0, description="To read on in one whole message: the last page's next_offset.")


def _source(row: Mapping[str, Any], number: int, chat: FoundIn, home: str) -> dict[str, Any]:
    cid = row["conversation_id"]
    where = {} if cid == home else {"chat": chat.title, "with": chat.character, "date": row["created_at"][:10]}
    named = {"kind": "message", "conversation_id": cid, "message_id": row["id"], "number": number, **where}
    return {**named, "text_hash": text_hash(row["content"])}


async def search_scope(
    scope: ChatScope, query: str, known: str, sources: Sources, chats: SearchedChats = "character_chats"
) -> list[dict[str, Any]]:
    """The best matches for *query* in those of *scope* that *chats* names, as the model reads them, added to *sources*.

    Messages the request already shows (their text is in *known*) are left out, and so are those the run is about.
    """
    hits = await search_branches(
        scope.covered(chats),
        query,
        leave_out=lambda row: row["id"] in scope.asked or (row["content"] or "").strip() in known,
        home=scope.home,
    )
    rows = await hit_rows(hits, home=scope.home)
    shown = {row["id"]: row for row in rows}
    for hit in hits:
        if row := shown.get(hit.message["id"]):
            chat = FoundIn(row["chat"], {}, row.get("with", ""))
            sources.add(row["id"], _source(hit.message, hit.number, chat, scope.home))
    return rows


def build_chat_tools(scope: ChatScope, known: str, sources: Sources) -> list[AssistantTool]:
    """Search and read over *scope*. *known* is what the request already shows, and *sources* collects what the tools return."""
    tools = ToolSet()

    @tools.add("read", _SearchArgs, DESCRIPTION.format(where="the chats you choose; `with` names another chat's characters"))
    async def search_messages(args: _SearchArgs) -> ToolOutput:
        rows = await search_scope(scope, args.query, known, sources, args.chats)
        summary = found_summary(args.query, len(rows), SEARCHED[args.chats])
        return ToolOutput({"results": rows}, summary, {"message_ids": [row["id"] for row in rows]})

    @tools.add(
        "read",
        _ReadArgs,
        "Read messages in order: those around one a result gave, in its own chat; those before one; or this chat's latest.",
    )
    async def read_messages(args: _ReadArgs) -> ToolOutput:
        if sum(map(bool, (args.message_id, args.number, args.before_message_id))) > 1:
            raise ToolFailure("Give one of message_id, number and before_message_id.")
        if args.message_id or args.before_message_id:
            path, center = await scope.path_with(args.message_id or args.before_message_id)
        else:
            path = await scope.path(scope.home)
            if args.number > len(path):
                raise ToolFailure(f"This chat has messages #1 to #{len(path)}.")
            center = (args.number or len(path)) - 1
        named = bool(args.message_id or args.number)
        last = len(path) - 1
        if args.before_message_id:
            center = last = center - 1
        if center < 0:
            raise ToolFailure("No message comes before that one.")
        cid = path[center]["conversation_id"]
        chat = await found_in(cid)
        elsewhere = {
            "chat": clip(chat.title, _TITLE_CHARS),
            "with": clip(chat.character, _TITLE_CHARS),
            "date": path[center]["created_at"][:10],
        }
        head = {"chat": "this chat"} if cid == scope.home else elsewhere
        # The messages a checkpoint shares with its source are this chat's own history, in whichever of the two they are read.
        shared = {} if cid == scope.home else {row["content"]: (i, row) for i, row in enumerate(await scope.path(scope.home))}

        def row_of(index: int, content: str) -> dict[str, Any]:
            message = path[index]
            speaker = chat.speaker(message)
            named_by = {"speaker": clip(speaker, _TITLE_CHARS)} if speaker else {}
            own = {"in_this_chat": shared[message["content"]][0] + 1} if message["content"] in shared else {}
            return {"id": message["id"], "number": index + 1, "role": message["role"], **named_by, **own, "content": content}

        def read(indexes: Sequence[int], data: Mapping[str, Any], summary: str) -> ToolOutput:
            for index in indexes:
                at, row = shared.get(path[index]["content"], (index, path[index]))
                sources.add(path[index]["id"], _source(row, at + 1, chat, scope.home), opened=True)
            return ToolOutput(data, summary, {"conversation_id": cid, "message_ids": [path[index]["id"] for index in indexes]})

        if named and args.count == 1:
            about = {key: value for key, value in row_of(center, "").items() if key != "content"}
            data = text_page(path[center]["content"] or "", args.text_offset, {**head, **about}, "content")
            return read([center], data, f"Read message #{center + 1} from character {args.text_offset}.")
        if args.text_offset:
            raise ToolFailure("text_offset reads on in one message: give its message_id and count 1.")
        # Outward from the message asked for, so what does not fit is what is farthest from it.
        rows: dict[int, dict[str, Any]] = {}
        size = 0
        for index in sorted(range(last + 1), key=lambda i: (abs(i - center), i))[: args.count]:
            row = row_of(index, clip(path[index]["content"], _MESSAGE_CHARS))
            size += len(encode_result(row)) + 1
            if rows and size > _ROWS_BUDGET:
                break
            rows[index] = row
        shown = sorted(rows)
        cut = any(len(path[index]["content"] or "") > _MESSAGE_CHARS for index in shown)
        data = {
            **head,
            "path_length": len(path),
            **({"earlier_from": path[shown[0]]["id"]} if shown[0] else {}),
            "messages": [rows[index] for index in shown],
            **({"note": "A message ending with …[+N chars] was shortened; count 1 reads it whole."} if cut else {}),
        }
        return read(shown, data, f"Read messages #{shown[0] + 1} to #{shown[-1] + 1}.")

    return tools


class _Handover(ToolArguments):
    hand_over: bool = Field(
        description="Whether you have something to hand over. false ends with nothing, which is a good result."
    )
    text: str = Field(
        default="",
        max_length=_HANDOVER_CHARS,
        description="What its readers are given, complete in itself. Empty when hand_over is false.",
    )


_SOURCES_HELP = "if it reports what they say"
_MESSAGES = Field(
    default_factory=list, max_length=MAX_SOURCES, description=f"Ids of the messages the text rests on, {_SOURCES_HELP}."
)
_PAGES = Field(
    default_factory=list, max_length=MAX_SOURCES, description=f"Addresses of the web pages the text rests on, {_SOURCES_HELP}."
)


def build_finish_tool(
    fragment: AgenticFragment, sources: Sources, report: Callable[[str, list[dict[str, Any]]], None]
) -> AssistantTool:
    """The call that ends a run. It hands *report* the text with its sources: those it names, or else what the run read. Without a
    text it reports nothing, as does a run that has no reader. Sources its tools never returned are refused."""
    tools = ToolSet()
    if not fragment.reader:
        ending = "End, once every change you want is proposed, or when nothing has to change."

        @tools.add("finish", NoArguments, ending, name="finish")
        async def end(_args: NoArguments) -> ToolOutput:
            report("", [])
            return ToolOutput({}, "Finished.")

        return tools[0]

    fields: dict[str, Any] = {}
    if "chats" in fragment.tools:
        fields["messages"] = (list[int], _MESSAGES)
    if "web" in fragment.tools:
        fields["pages"] = (list[str], _PAGES)

    @tools.add("finish", create_model("_Finish", __base__=_Handover, **fields), "End, with what you hand over or with nothing.")
    async def finish(args: Any) -> ToolOutput:
        if not args.hand_over:
            report("", [])
            return ToolOutput({}, "Finished with nothing to add.")
        if not args.text.strip():
            raise ToolFailure("text is empty. Write what to hand over, or set hand_over to false.")
        named = [str(key) for field in fields for key in getattr(args, field)]
        found = sources.named(named)
        if named and not found:
            wanted = " and ".join(fields)
            raise ToolFailure(f"{wanted} named nothing these tools returned. Name what the text rests on, or leave it empty.")
        report(args.text.strip(), found or sources.read())
        return ToolOutput({}, "Returned an answer.")

    return tools[0]


def build_own_tools(
    fragment: AgenticFragment,
    settings: Settings,
    view: ViewContext,
    host: AssistantHost,
    *,
    scope: ChatScope,
    known: str,
    sources: Sources,
    proposals: RunProposals | None = None,
) -> list[AssistantTool]:
    """The tools *fragment* was given, over the chats in *scope* and bound to *view*.

    *known* is what its request already shows, *sources* collects what the tools return, and *proposals* the changes they make.
    """
    names = [name for group in fragment.tools for name in AGENTIC_TOOLS[group]]
    proposals = proposals or RunProposals()
    own = {
        tool.name: tool
        for tool in (
            *build_read_tools(settings, replace(view, ends=scope.ends), host),
            *build_web_tools(settings, sources=sources),
            # Last, in place of the assistant's own of the same names.
            *build_chat_tools(scope, known, sources),
            *build_edit_tools(view, host, proposals.held, proposals.store),
            *build_delete_tools(view, host, proposals.held, proposals.store),
        )
    }
    return [own[name] for name in (*names, *fragment.change_tools)]
