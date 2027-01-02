"""Ranked word search over chats' kept branches, for the panel and for unattended runs."""

from __future__ import annotations

import asyncio
import sqlite3
import threading
import unicodedata
from collections import Counter
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

import regex
from pydantic import Field

from ....database import current_db_path, get_branch_ends, get_branch_messages, get_conversation, get_speaker_names
from ....database.models import KeptMessageRow
from ....database.queries.dataset import get_dataset_epoch
from ..contracts import MAX_RESULT_CHARS, AssistantTool, ToolArguments, ToolFailure, ToolOutput, ToolSet, encode_result
from .targets import clip, quoted

SEARCH_TOOL = "search_messages"
_QUERY_CHARS = 300
_HITS = 8
_EXCERPT_CHARS = 400
# How much of an excerpt comes before its first match.
_LEAD_CHARS = 60
_TITLE_CHARS = 120
_ROWS_BUDGET = MAX_RESULT_CHARS - 400
# The most different words one search looks for: a whole message may be searched with.
_MAX_TERMS = 64
DESCRIPTION = (
    "Search messages by their words, best match first, on the kept branch of {where}. It matches words and their endings, not "
    "meaning: try the words the chat itself would have used, names above all, and try others when nothing fits. Each result has "
    "an excerpt; read_messages reads around it. A text that several chats share is listed once, and openings they share are left "
    "out."
)

# Scripts written without spaces between words: each character becomes a word of its own, and a run of them is searched by its
# pairs. Korean has spaces but joins its endings to the word, so it is read the same way.
_UNSPACED = r"[\p{Han}\p{Hiragana}\p{Katakana}\p{Hangul}\p{Thai}\p{Lao}\p{Khmer}\p{Myanmar}ー]\p{M}*"
_UNIT = regex.compile(_UNSPACED)
_PIECES = regex.compile(
    rf"(?P<run>(?:{_UNSPACED})+)|(?P<word>(?:(?!{_UNSPACED})[\p{{L}}\p{{N}}\p{{M}}\p{{Co}}])+)",
)


LeaveOut = Callable[[KeptMessageRow], bool]


class SearchArgs(ToolArguments):
    query: str = Field(min_length=1, max_length=_QUERY_CHARS, description="Words to look for; a message may hold any of them.")


@dataclass(frozen=True)
class Hit:
    """One message a search found, as its chat holds it now; *number* is the #N the chat window shows."""

    message: KeptMessageRow
    number: int
    excerpt: str


def _indexed(text: str) -> str:
    """*text* as the index reads it, every character of an unspaced script set apart."""
    return _UNIT.sub(r" \g<0> ", unicodedata.normalize("NFC", text))


def _terms(query: str) -> dict[str, str]:
    """What *query* looks for: each term as a quoted FTS5 phrase, so none of it is read as an operator, with the pattern that
    finds it again in a message."""
    terms: dict[str, str] = {}
    for piece in _PIECES.finditer(unicodedata.normalize("NFC", query)):
        if word := piece["word"]:
            folded = word.lower()
            if len(folded) > 1 or folded.isdigit():
                # The stemmer matched on a word's stem; cutting its ending finds the same forms closely enough for an excerpt.
                stem = folded[: max(3, len(folded) - 3)]
                terms.setdefault(f'"{folded}"', rf"\b{regex.escape(stem)}")
            continue
        units = _UNIT.findall(piece["run"])
        for pair in ["".join(units[i : i + 2]) for i in range(max(1, len(units) - 1))]:
            terms.setdefault(f'"{" ".join(_UNIT.findall(pair))}"', regex.escape(pair))
    return dict(list(terms.items())[:_MAX_TERMS])


def _excerpt(text: str, patterns: Sequence[str]) -> str:
    """The stretch of *text* that holds the most different matches of *patterns*."""
    text = unicodedata.normalize("NFC", text).strip()
    if len(text) <= _EXCERPT_CHARS:
        return text
    found = [(m.start(), m.group().lower()) for m in regex.finditer("|".join(patterns), text, regex.IGNORECASE)]
    best, start = 0, 0
    reach = _EXCERPT_CHARS - _LEAD_CHARS
    for index, (at, _) in enumerate(found):
        held = set()
        for later, match in found[index:]:
            if later >= at + reach:
                break
            held.add(match)
        if len(held) > best:
            best, start = len(held), max(0, at - _LEAD_CHARS)
    start = max(0, min(start, len(text) - _EXCERPT_CHARS))
    end = start + _EXCERPT_CHARS
    return f"{'…' if start else ''}{text[start:end].strip()}{'…' if end < len(text) else ''}"


class _Index:
    """The words of the messages searched so far, in memory, kept between searches.

    Every search brings its messages as the database holds them now, and only what is new or changed is indexed. A message whose
    text changed gets a new row and its old one is never looked at again, so a result can only be a message that was brought, with
    the text it has now: an edit, a delete, a branch switch or a restore needs no notice here.
    """

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._db = sqlite3.connect(":memory:", check_same_thread=False)
        # Marks are part of a word, or the vowels of Thai and Devanagari would end it. The text itself is not stored.
        self._db.execute(
            "CREATE VIRTUAL TABLE words USING fts5(body, content='', tokenize=\"porter unicode61 categories 'L* N* Co Mn Mc'\")"
        )
        # By message id, its row and the hash of the text there.
        self._rows: dict[int, tuple[int, int]] = {}
        self._last = 0

    def ranked(self, messages: Sequence[KeptMessageRow], phrases: Sequence[str]) -> list[KeptMessageRow]:
        """Those of *messages* that hold any of *phrases*, best first (BM25)."""
        with self._lock:
            by_row: dict[int, KeptMessageRow] = {}
            added: list[tuple[int, str]] = []
            for message in messages:
                digest = hash(message["content"])
                row = self._rows.get(message["id"])
                if row is None or row[1] != digest:
                    self._last += 1
                    row = self._rows[message["id"]] = (self._last, digest)
                    added.append((self._last, _indexed(message["content"])))
                by_row[row[0]] = message
            self._db.executemany("INSERT INTO words (rowid, body) VALUES (?, ?)", added)
            self._db.commit()
            found = self._db.execute("SELECT rowid FROM words WHERE words MATCH ? ORDER BY rank", (" OR ".join(phrases),))
            return [by_row[row] for (row,) in found if row in by_row]


_index: tuple[tuple[str, str], _Index] | None = None


def _index_of(dataset: tuple[str, str]) -> _Index:
    """The index for *dataset*, a database file and its epoch; another one's is dropped."""
    global _index
    if _index is None or _index[0] != dataset:
        _index = dataset, _Index()
    return _index[1]


def _search(index: _Index, messages: Sequence[KeptMessageRow], query: str, leave_out: LeaveOut, home: str) -> list[Hit]:
    terms = _terms(query)
    if not terms:
        return []
    first: dict[str, KeptMessageRow] = {}
    for row in messages:
        held = first.get(row["conversation_id"])
        if held is None or row["depth"] > held["depth"]:
            first[row["conversation_id"]] = row
    openings = Counter(row["content"] for row in first.values() if row["role"] == "assistant")
    shared = {text for text, count in openings.items() if count > 1}
    # A checkpoint holds its source's messages: what the home chat holds too happened there, whichever copy ranks first.
    own = {row["content"]: row for row in messages if row["conversation_id"] == home}
    hits: list[Hit] = []
    seen: set[str] = set()
    for ranked in index.ranked(messages, list(terms)):
        text = ranked["content"]
        row = own.get(text, ranked)
        if text in seen or text in shared or leave_out(row):
            continue
        seen.add(text)
        number = first[row["conversation_id"]]["depth"] - row["depth"] + 1
        hits.append(Hit(row, number, _excerpt(text, list(terms.values()))))
        if len(hits) == _HITS:
            break
    return hits


async def search_branches(
    ends: Mapping[str, int], query: str, *, leave_out: LeaveOut = lambda _: False, home: str = ""
) -> list[Hit]:
    """The messages on the branches that end at *ends* that best match *query*'s words, without those to *leave_out*. A text that
    several chats hold is listed once: as the chat *home*'s own where it is one of them."""
    messages = await get_branch_messages(ends)
    dataset = (current_db_path(), await get_dataset_epoch())
    try:
        # Off the event loop: a first search across a large library indexes all of it.
        return await asyncio.to_thread(lambda: _search(_index_of(dataset), messages, query, leave_out, home))
    except sqlite3.OperationalError as exc:
        if "fts5" in str(exc):
            raise ToolFailure(
                "This server's SQLite was built without full-text search, so messages cannot be searched."
            ) from None
        raise


@dataclass(frozen=True)
class FoundIn:
    """A chat as a result names it."""

    title: str
    names: Mapping[str, str]
    # Who the chat is with: its character, or a group's whole cast.
    character: str

    def speaker(self, message: Mapping[str, Any]) -> str:
        if message["role"] == "user":
            return message["persona_name"] or ""
        return self.names.get(message["speaker_member_id"] or "", "") if self.names else self.character


async def found_in(conversation_id: str) -> FoundIn:
    conv = await get_conversation(conversation_id)
    if conv is None:
        return FoundIn("", {}, "")
    group = conv.get("kind") == "group"
    names = await get_speaker_names(conversation_id) if group else {}
    return FoundIn(conv["title"], names, ", ".join(names.values()) if group else conv["character_name"])


async def hit_rows(hits: Sequence[Hit], *, home: str = "") -> list[dict[str, Any]]:
    """*hits* as the model reads them, as many as one result holds; those in the chat *home* are marked as this chat's."""
    chats = {cid: await found_in(cid) for cid in dict.fromkeys(hit.message["conversation_id"] for hit in hits)}
    rows: list[dict[str, Any]] = []
    for hit in hits:
        message, cid = hit.message, hit.message["conversation_id"]
        speaker = chats[cid].speaker(message)
        where = {
            "chat": clip(chats[cid].title, _TITLE_CHARS),
            "with": clip(chats[cid].character, _TITLE_CHARS),
            **({} if home else {"conversation_id": cid}),
        }
        rows.append(
            {
                "id": message["id"],
                "number": hit.number,
                **({"chat": "this chat"} if cid == home else where),
                "date": message["created_at"][:10],
                "role": message["role"],
                **({"speaker": clip(speaker, _TITLE_CHARS)} if speaker else {}),
                "excerpt": hit.excerpt,
            }
        )
    while rows and len(encode_result(rows)) > _ROWS_BUDGET:
        rows.pop()
    return rows


def found_summary(query: str, count: int, where: str = "messages") -> str:
    return f"Searched {where} for {quoted(query)}: {count} {'result' if count == 1 else 'results'}."


def build_search_tool() -> AssistantTool:
    """The panel's search, over every chat."""
    tools = ToolSet()

    @tools.add("read", SearchArgs, DESCRIPTION.format(where="every chat"))
    async def search_messages(args: SearchArgs) -> ToolOutput:
        rows = await hit_rows(await search_branches(await get_branch_ends(), args.query))
        return ToolOutput({"results": rows}, found_summary(args.query, len(rows)), {"message_ids": [row["id"] for row in rows]})

    return tools[0]
