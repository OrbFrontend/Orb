"""The read-only presets an unattended run works with. Each fixes the tools and what they can reach."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from typing import Any

from pydantic import Field

from ....core import text_hash
from ....core.settings import Settings
from ..contracts import MAX_RESULT_CHARS, AssistantTool, ToolArguments, ToolFailure, ToolOutput, ToolSet, encode_result
from .reads import MAX_MESSAGES, text_page
from .search import DESCRIPTION, FoundIn, SearchArgs, found_in, found_summary, hit_rows, search_branches
from .targets import ChatScope, clip
from .web import FoundPage, build_web_tools

_DEFAULT_MESSAGES = 8
_MESSAGE_CHARS = 1200
_TITLE_CHARS = 120
_ROWS_BUDGET = MAX_RESULT_CHARS - 400
# What a run's findings may rest on, by the message id or page address a tool gave: each as the Inspector and the prompts name it.
Sources = dict[int | str, dict[str, Any]]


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


async def search_scope(scope: ChatScope, query: str, known: str, sources: Sources) -> list[dict[str, Any]]:
    """The best matches for *query* in *scope*, as the model reads them, added to *sources*.

    Messages the request already shows (their text is in *known*) are left out, and so is the message the run is about.
    """
    asked = scope.ends.get(scope.home)
    hits = await search_branches(
        scope.ends, query, leave_out=lambda row: row["id"] == asked or (row["content"] or "").strip() in known, home=scope.home
    )
    rows = await hit_rows(hits, home=scope.home)
    shown = {row["id"]: row for row in rows}
    for hit in hits:
        if row := shown.get(hit.message["id"]):
            chat = FoundIn(row["chat"], {}, row.get("with", ""))
            sources[row["id"]] = _source(hit.message, hit.number, chat, scope.home)
    return rows


def build_chat_tools(scope: ChatScope, known: str, sources: Sources) -> list[AssistantTool]:
    """Search and read over *scope*. *known* is what the request already shows, and *sources* collects what the tools return."""
    tools = ToolSet()
    wide = len(scope.ends) > 1
    where = "this chat and the other chats with its characters, each named under `with`" if wide else "this chat"

    @tools.add("read", SearchArgs, DESCRIPTION.format(where=where))
    async def search_messages(args: SearchArgs) -> ToolOutput:
        rows = await search_scope(scope, args.query, known, sources)
        return ToolOutput({"results": rows}, found_summary(args.query, len(rows)), {"message_ids": [row["id"] for row in rows]})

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
                sources[path[index]["id"]] = _source(row, at + 1, chat, scope.home)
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


class _ChatFindings(ToolArguments):
    found: bool = Field(description="Whether anything found bears on this moment. false ends with nothing to report.")
    text: str = Field(
        default="", max_length=2000, description="What was found, in a few plain sentences. Empty when found is false."
    )
    sources: list[int] = Field(default_factory=list, max_length=12, description="The ids of the messages the text rests on.")


class _WebFindings(_ChatFindings):
    sources: list[str] = Field(  # type: ignore[assignment]
        default_factory=list,
        max_length=12,
        description="The addresses of the pages the text rests on, as search_web gave them.",
    )


def build_finish_tool(
    sources: Sources, pages: Mapping[str, FoundPage] | None, report: Callable[[str, list[dict[str, Any]]], None]
) -> AssistantTool:
    """The call that ends a run. It hands *report* the text and the sources it names, or no text when nothing was found, and
    refuses findings that rest on nothing the run's tools returned."""
    tools = ToolSet()

    @tools.add("finish", _ChatFindings if pages is None else _WebFindings, "End with what you found, or that nothing fits.")
    async def finish(args: Any) -> ToolOutput:
        if not args.found:
            report("", [])
            return ToolOutput({}, "Found nothing to report.")
        if not args.text.strip():
            raise ToolFailure("text is empty. Write what was found, or set found to false.")
        if pages is not None:
            sources.update({url: {"kind": "page", "url": url, "title": page.title} for url, page in pages.items()})
        named = [sources[key] for key in dict.fromkeys(args.sources) if key in sources]
        if not named:
            raise ToolFailure(
                f"sources names no {'page' if pages is not None else 'message'} these tools returned. Give at least one the text "
                "rests on, or set found to false."
            )
        report(args.text.strip(), named)
        return ToolOutput({}, "Reported what was found.")

    return tools[0]


def build_preset_tools(
    settings: Settings,
    scope: ChatScope | None,
    known: str,
    sources: Sources,
    report: Callable[[str, list[dict[str, Any]]], None],
) -> list[AssistantTool]:
    """One run's tools: over the chats in *scope*, or over the web without one. Web text and other chats never meet in a run."""
    if scope is not None:
        return [build_finish_tool(sources, None, report), *build_chat_tools(scope, known, sources)]
    pages: dict[str, FoundPage] = {}
    return [build_finish_tool(sources, pages, report), *build_web_tools(settings, returned=pages)]
