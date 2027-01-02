"""Fragment conditions: a small, sandboxed Python-syntax expression over the chat's messages.

``ai(0).count("just") > 3 or ai(0).words > 1.5 * ai(1).words`` is parsed with :mod:`ast` and walked by its own evaluator;
nothing reaches ``eval``. Every read names its messages the same way: ``ai(d)`` and ``user(d)`` are the message *d* back from
that speaker's newest, where ``ai(0)`` is the reply being checked, and ``ai(a, b)`` reads depths a through b as one text.
``.dialogue`` or ``.narration`` narrows any of them to its quoted or unquoted parts, and every metric and function then reads
the same way; what reads a message's edge (``starts_with``, ``ends_with``, ``first_words``, ``last_words``) reads one
message or item, not a range. ``echo`` compares ``ai(0)`` with the messages named, and ``replies`` counts the chat, not a
text. Text appears
only as a function argument, and its macros are expanded after parsing, so a name with quotes in it cannot change the script.

A list works like a spreadsheet column: ``.each_message``, ``.each_paragraph`` or ``.each_sentence`` after the messages
turns a read into one value per item, as ``ai(0).each_paragraph.words``, and only an aggregate around it, ``any``, ``all``,
``count``, ``max``, ``min`` or ``sum``, turns the column back into one answer. Reads of the same list pair up item by item;
``X in LIST`` looks for opening or closing words among another list's.

Every regex the script runs draws on one budget, so a script costs at most ``REGEX_DEADLINE_SECONDS`` of matching; the other
metrics do not spend it. A runtime error (a timeout, a failed macro expansion, a script that does not validate) is reported,
and the condition does not pass.
"""

from __future__ import annotations

import ast
import io
import operator
import re
import tokenize as pytokenize
import warnings
from collections import Counter
from collections.abc import Callable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field, replace
from difflib import SequenceMatcher
from functools import cached_property, lru_cache
from itertools import groupby
from time import monotonic
from typing import Any

import regex

from ..core.text_segmentation import (
    CLOSE_QUOTES,
    HARD_LINE_BREAK_RE,
    OPEN_QUOTES,
    PARA_SPLIT,
    TOGGLE_QUOTES,
    split_paragraphs,
    split_sentences,
)
from .text.lexical import CJK_WORD_CHAR, STOPWORDS, count_words, normalize_word, tokenize, word_spans
from .text.markup import narration_mask

__all__ = [
    "REGEX_DEADLINE_SECONDS",
    "ConditionError",
    "ConditionInputs",
    "ConditionResult",
    "condition_report",
    "condition_vocabulary",
    "describe",
    "evaluate",
    "validate",
]

# The matching time every regex of one evaluation shares.
REGEX_DEADLINE_SECONDS = 0.5
# The furthest back a condition reads: ai(20).
MAX_DEPTH = 20

# Who wrote the messages a read names, and the chat role each speaker's messages have.
_SPEAKERS: Mapping[str, str] = {"ai": "assistant", "user": "user"}
_AI = "ai"
# The parts of a message a read may narrow to.
_PARTS = ("dialogue", "narration")
# What a list splits its messages into: one item per message (depth asked), paragraph or sentence.
_UNITS: Mapping[str, str] = {"each_message": "message", "each_paragraph": "paragraph", "each_sentence": "sentence"}
# Metric name -> its value on a text; ``max_repeat`` also names its word, so _Scope.metric computes it.
_METRIC_VALUES: Mapping[str, Callable[[str], int]] = {
    "words": count_words,
    "chars": lambda text: len(text.strip()),
    "paragraphs": lambda text: len(split_paragraphs(text)),
    "sentences": lambda text: len(split_sentences(text)),
}
_METRICS = (*_METRIC_VALUES, "max_repeat")
# The longest run of words ai(0) shares with the messages named.
_ECHO = "echo"
# The chat's replies before this one; it reads no message.
_REPLIES = "replies"
# The words of an echo the report quotes.
_ECHO_SHOWN_WORDS = 12
# The opening words of an item the report quotes when the check read no words of its own.
_WITNESS_WORDS = 5
# The function that counts a regular expression's matches; the others look for text.
_PATTERN = "count_pattern"
# Function name -> (fewest, most) text arguments.
_FUNCTIONS: Mapping[str, tuple[int, int]] = {
    "count": (1, 16),
    "contains": (1, 16),
    _PATTERN: (1, 1),
    "starts_with": (1, 16),
    "ends_with": (1, 16),
}
# Functions whose value is true or false, so they may stand as a check on their own.
_CHECK_FUNCTIONS = frozenset({"contains", "starts_with", "ends_with"})
# Functions whose value is a text's opening or closing words, compared with ==, != and in.
_WORDS_FUNCTIONS = ("first_words", "last_words")
_MAX_EDGE_WORDS = 50
_TEXT_FUNCTIONS = (*_FUNCTIONS, *_WORDS_FUNCTIONS)
# Functions that read a message's start or end, so one message or item, never a range.
_EDGE_FUNCTIONS = frozenset({"starts_with", "ends_with", *_WORDS_FUNCTIONS})
# Aggregate name -> an example: each turns a list back into one answer.
_AGGREGATES: Mapping[str, str] = {
    "any": "any(ai(0).each_paragraph.words > 150)",
    "all": 'all(ai(0, 3).each_message.ends_with("?"))',
    "count": 'count(ai(0).each_paragraph.starts_with("She")) > 2',
    "max": "max(ai(0).each_paragraph.words) > 150",
    "min": "min(ai(0).each_sentence.words) < 3",
    "sum": "sum(ai(1, 5).each_message.echo) > 20",
}
# Aggregates whose value is true or false.
_CHECK_AGGREGATES = frozenset({"any", "all"})
# The kinds of value a node has, which the validator tracks.
_NUMBER, _CHECK, _WORDS = "number", "check", "words"
# A letter or digit, where a text matches only whole words: not "_", which marks emphasis as in _she_.
_WORD_CHAR = r"[^\W_]"
# Quote marks, emphasis and brackets that starts_with and ends_with also look past: "Coming?" ends with "?".
_EDGE_MARKERS = "".join(sorted(OPEN_QUOTES | CLOSE_QUOTES | TOGGLE_QUOTES)) + "'*_()[]{}"
_COMPARE: Mapping[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Lt: operator.lt,
    ast.LtE: operator.le,
    ast.Gt: operator.gt,
    ast.GtE: operator.ge,
    ast.Eq: operator.eq,
    ast.NotEq: operator.ne,
}
_MEMBERSHIP = (ast.In, ast.NotIn)
_ARITHMETIC: Mapping[type[ast.operator], Callable[[Any, Any], Any]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    # Dividing by zero gives 0: a ratio to an empty text never fires.
    ast.Div: lambda a, b: a / b if b else 0,
    ast.Mod: lambda a, b: a % b if b else 0,
}
_UNARY: Mapping[type[ast.unaryop], Callable[[Any], Any]] = {
    ast.Not: operator.not_,
    ast.USub: operator.neg,
    ast.UAdd: operator.pos,
}
# Escapes plain quotes may use: each means what it looks like.
_TEXT_ESCAPES = frozenset("nt\\\"'")
_MACRO = re.compile(r"\{\{(?:(?!\}\}).)*\}\}", re.DOTALL)
# Curly quotes the text functions read as the straight ones.
_FOLD_QUOTES = str.maketrans({"’": "'", "‘": "'", "“": '"', "”": '"'})
# The names max_repeat leaves out, as a reply names them over and over.
_NAME_MACROS = ("{{char}}", "{{user}}")
# What the evaluator calls ai(0) in an item's name; the describer says it as its subject.
_THIS_REPLY = "this reply"

Expand = Callable[[str], str]


class ConditionError(ValueError):
    """A script that cannot run, or a run that failed; the message says why."""


@dataclass(frozen=True, slots=True)
class ConditionInputs:
    """What a condition reads: the reply being checked, ``ai(0)``, and the branch before it in chat order as ``(role, text)``,
    ending in this turn's user message when the turn has one. Roles other than ``assistant`` and ``user`` are not read."""

    draft: str
    messages: Sequence[tuple[str, str]] = ()


@dataclass(frozen=True, slots=True)
class _Texts:
    """What one read names: *speaker*'s messages from depth *first* through *last*, split into *unit* items when set, each
    narrowed to *part* when set."""

    speaker: str
    first: int
    last: int
    part: str = ""
    unit: str = ""

    @property
    def listed(self) -> _Texts:
        """The list this read goes over, whatever its part: reads of one list pair up item by item."""
        return _Texts(self.speaker, self.first, self.last, unit=self.unit)


# The reply being checked, which echo compares with the messages a read names.
_REPLY = _Texts(_AI, 0, 0)


@dataclass(frozen=True, slots=True, eq=False)
class _Words:
    """A text's opening or closing words, case and punctuation dropped; None for a text with fewer, which equals nothing."""

    words: tuple[str, ...] | None

    def __eq__(self, other: object) -> bool:
        return isinstance(other, _Words) and self.words is not None and self.words == other.words

    def __ne__(self, other: object) -> bool:
        return not self.__eq__(other)

    def shown(self) -> str:
        return f'"{" ".join(self.words)}"' if self.words else "none"


@dataclass(frozen=True, slots=True)
class ConditionResult:
    """Whether the condition held, every value it read as ``(source, value)`` in evaluation order, and any runtime error."""

    passed: bool
    values: tuple[tuple[str, str], ...] = ()
    error: str = ""


@dataclass(slots=True)
class _Within:
    """The aggregate a check is inside, and the list it goes over once a read names one."""

    name: str
    listed: _Texts | None = None


def _check(node: ast.AST, src: str, reads: list[ast.AST], within: _Within | None = None, *, pool: bool = False) -> str:
    """Raise :class:`ConditionError` for anything outside the language; count metric reads and calls in *reads*. Returns the
    kind of value *node* has. A list read registers with the aggregate *within*, unless it is the *pool* an ``in`` looks in."""
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _require_check(value, _check(value, src, reads, within), src)
        return _CHECK
    if isinstance(node, ast.UnaryOp):
        if type(node.op) not in _UNARY:
            raise ConditionError(f"Unsupported operator in {_segment(src, node)!r}.")
        kind = _check(node.operand, src, reads, within)
        if isinstance(node.op, ast.Not):
            _require_check(node.operand, kind, src)
            return _CHECK
        _numeric(node.operand, kind, src)
        return _NUMBER
    if isinstance(node, ast.Compare):
        return _check_compare(node, src, reads, within)
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _ARITHMETIC:
            raise ConditionError("Arithmetic is +, -, *, / and %.")
        _numeric(node.left, _check(node.left, src, reads, within), src)
        _numeric(node.right, _check(node.right, src, reads, within), src)
        return _NUMBER
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            raise ConditionError(f"Text in quotes is only a function's argument: {_segment(src, node)}.")
        if isinstance(node.value, bool):
            raise ConditionError(f"{node.value} is not a value here: a check stands on its own, or after not.")
        if not isinstance(node.value, int | float):
            raise ConditionError(f"Unsupported value {_segment(src, node)}.")
        return _NUMBER
    if isinstance(node, ast.Name):
        if node.id == _REPLIES:
            reads.append(node)
            return _NUMBER
        if node.id in _AGGREGATES:
            raise ConditionError(f"{node.id} goes over a list; call it, as in {_AGGREGATES[node.id]}.")
        if node.id in _FUNCTIONS:
            raise ConditionError(f'{node.id} reads a message; call it on one, as in ai(0).{node.id}("...").')
        if node.id in _WORDS_FUNCTIONS:
            raise ConditionError(f"{node.id} reads a message; call it on one, as in ai(0).{node.id}(3).")
        if node.id in _SPEAKERS:
            raise ConditionError(f"{node.id} takes how far back to read, as in {node.id}(0).words.")
        if node.id in _PARTS:
            raise ConditionError(f"{node.id} is part of a message, as in ai(0).{node.id}.words.")
        if node.id in _UNITS:
            raise ConditionError(f"{node.id} splits the messages named before it, as in ai(0).{node.id}.words.")
        if node.id in (*_METRICS, _ECHO):
            raise ConditionError(f"{node.id} reads a message; name it, as in ai(0).{node.id}.")
        raise ConditionError(f"Unknown name {node.id!r}. Messages are read as ai(0).words or user(0).words.")
    if isinstance(node, ast.Attribute):
        texts = _texts(node.value, src)
        if texts is None:
            if isinstance(node.value, ast.Name) and node.value.id != _REPLIES:
                _check(node.value, src, reads)  # Its own message says what the name is.
            raise ConditionError(f"{_segment(src, node)!r}: name the messages first, as in ai(0).words or user(1).words.")
        named = _segment(src, node.value)
        segment = _segment(src, node)
        if node.attr in _UNITS:
            listed = _texts(node, src)  # Refuses a second each_, or one after a part.
            assert listed is not None
            raise ConditionError(
                f"{segment} is a list of {listed.unit}s: read each one, as in {segment}.words, or count them, as in "
                f"count({segment})."
            )
        if node.attr in _PARTS:
            if texts.part:
                raise ConditionError(f"{named} is already a part; .{node.attr} cannot narrow it again.")
            raise ConditionError(f"{segment} needs a metric, as in {segment}.words.")
        if node.attr in _TEXT_FUNCTIONS:
            example = "3" if node.attr in _WORDS_FUNCTIONS else '"..."'
            raise ConditionError(f"{node.attr} is a function; call it, as in {named}.{node.attr}({example}).")
        if node.attr == _REPLIES:
            raise ConditionError("replies counts the chat's replies; write it on its own.")
        if node.attr == _ECHO:
            if texts.speaker == _AI and texts.first == 0:
                raise ConditionError("echo compares the reply, ai(0), with other messages: start at ai(1), or read user(...).")
        elif node.attr not in _METRICS:
            raise ConditionError(f"{named} has no metric {node.attr!r}. Metrics: {', '.join((*_METRICS, _ECHO))}.")
        _item(node, texts, _NUMBER, src, within)
        reads.append(node)
        return _NUMBER
    if isinstance(node, ast.Call):
        if isinstance(node.func, ast.Name) and node.func.id in _AGGREGATES:
            return _check_aggregate(node, src, reads, within)
        name = _function_name(node, src)
        assert isinstance(node.func, ast.Attribute)
        if node.keywords:
            raise ConditionError(f"{name}() takes no named arguments.")
        if name in _WORDS_FUNCTIONS:
            _edge_size(node, src)
            kind = _WORDS
        else:
            _check_text_arguments(node, name, src)
            kind = _CHECK if name in _CHECK_FUNCTIONS else _NUMBER
        texts = _texts(node.func.value, src)
        assert texts is not None
        if name in _EDGE_FUNCTIONS and not texts.unit and texts.first != texts.last:
            _refuse_range_edge(node, name, texts, src)
        if not pool:
            _item(node, texts, kind, src, within)
        reads.append(node)
        return kind
    raise ConditionError(f"Unsupported syntax: {_segment(src, node)}.")


def _check_text_arguments(node: ast.Call, name: str, src: str) -> None:
    fewest, most = _FUNCTIONS[name]
    if not fewest <= len(node.args) <= most:
        wanted = f"{fewest}" if fewest == most else f"{fewest} to {most}"
        raise ConditionError(f"{name}() takes {wanted} text argument{'s' if most > 1 else ''}.")
    for arg in node.args:
        if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
            raise ConditionError(f'{name}() takes text in quotes, as in {name}("...").')
        if not arg.value:
            raise ConditionError(f"{name}() needs non-empty text.")
        if name in ("starts_with", "ends_with") and not arg.value.strip():
            raise ConditionError(f"{name}() skips whitespace at the edge; give it text to look for.")
        literal = _segment(src, arg)
        if _string_literals(literal) > 1:
            if most == 1:
                raise ConditionError(f"{literal}: {name}() takes one text, in one pair of quotes.")
            raise ConditionError(f'{literal}: separate the texts with commas, as in {name}("a", "b").')
        _check_escapes(name, literal)
        if name == _PATTERN:
            _compile_check(arg.value)


def _edge_size(node: ast.Call, src: str) -> int:
    """How many words ``first_words(n)`` or ``last_words(n)`` reads."""
    assert isinstance(node.func, ast.Attribute)
    name = node.func.attr
    arg = node.args[0] if len(node.args) == 1 and not node.keywords else None
    if not (isinstance(arg, ast.Constant) and type(arg.value) is int and 1 <= arg.value <= _MAX_EDGE_WORDS):
        raise ConditionError(
            f"{name}() takes how many words, a whole number from 1 to {_MAX_EDGE_WORDS}, as in {name}(3): {_segment(src, node)}."
        )
    return arg.value


def _item(node: ast.AST, texts: _Texts, kind: str, src: str, within: _Within | None) -> None:
    """Register a read of a list with the aggregate *within*; refuse it outside one, or when it reads a second list."""
    if not texts.unit:
        return
    segment = _segment(src, node)
    if within is None:
        if kind == _NUMBER:
            hint = f"gives one number per {texts.unit}: wrap it, as in max(...) or any(... > 150)."
        elif kind == _CHECK:
            hint = f"gives one answer per {texts.unit}: wrap it, as in any(...) or count(...) > 2."
        else:
            hint = f"gives words for each {texts.unit}: wrap it, as in any(... in ai(1, 5).each_{texts.unit}.first_words(3))."
        raise ConditionError(f"{segment} {hint}")
    if within.listed is None:
        within.listed = texts.listed
    elif within.listed != texts.listed:
        raise ConditionError(
            f"{segment} reads a different list from {_list_name(within.listed)}: one {within.name}() goes over one list. "
            "To look among another list's words, use in, as in "
            "any(ai(0).each_paragraph.first_words(3) in ai(1, 5).each_paragraph.first_words(3))."
        )


def _list_name(listed: _Texts) -> str:
    depths = f"{listed.first}" if listed.first == listed.last else f"{listed.first}, {listed.last}"
    unit = next(name for name, unit in _UNITS.items() if unit == listed.unit)
    return f"{listed.speaker}({depths}).{unit}"


def _numeric(node: ast.AST, kind: str, src: str) -> None:
    if kind == _CHECK:
        raise ConditionError(_not_a_number(node, src))
    if kind == _WORDS:
        raise ConditionError(
            f"{_segment(src, node)} is words, not a number: compare it with ==, != or in, as in "
            "ai(0).first_words(3) == ai(1).first_words(3)."
        )


def _check_compare(node: ast.Compare, src: str, reads: list[ast.AST], within: _Within | None) -> str:
    ops = [type(op) for op in node.ops]
    if not all(op in _COMPARE or op in _MEMBERSHIP for op in ops):
        raise ConditionError("Comparisons are <, <=, >, >=, ==, != and in.")
    if any(op in _MEMBERSHIP for op in ops):
        if len(ops) != 1:
            raise ConditionError(f"in stands on its own, not in a chain: {_segment(src, node)}.")
        pool = node.comparators[0]
        if _check(node.left, src, reads, within) != _WORDS:
            raise ConditionError(
                f"in looks for opening or closing words: {_segment(src, node.left)} is not words. Write it as in "
                "ai(0).first_words(3) in ai(1, 5).each_message.first_words(3)."
            )
        texts = _texts(pool.func.value, src) if isinstance(pool, ast.Call) and isinstance(pool.func, ast.Attribute) else None
        if (
            texts is None
            or not texts.unit
            or not isinstance(pool, ast.Call)
            or _function_name(pool, src) not in _WORDS_FUNCTIONS
        ):
            raise ConditionError(
                f"in looks among a list's words, as in ... in ai(1, 5).each_message.first_words(3); to compare with one "
                f"message, use ==: {_segment(src, pool)}."
            )
        _check(pool, src, reads, within, pool=True)
        _same_size(node.left, pool, src)
        return _CHECK
    operands = (node.left, *node.comparators)
    kinds = [_check(operand, src, reads, within) for operand in operands]
    for operand, kind in zip(operands, kinds, strict=True):
        if kind == _CHECK:
            raise ConditionError(_not_a_number(operand, src))
    if _WORDS in kinds:
        if len(ops) != 1 or ops[0] not in (ast.Eq, ast.NotEq) or kinds.count(_WORDS) != 2:
            raise ConditionError(
                f"Opening and closing words compare only with each other, by ==, != or in: {_segment(src, node)}."
            )
        _same_size(node.left, node.comparators[0], src)
    return _CHECK


def _refuse_range_edge(node: ast.Call, name: str, texts: _Texts, src: str) -> None:
    """Several messages joined have no edge of their own: point to each_message, which reads each one's."""
    edge = "start" if name in ("starts_with", "first_words") else "end"
    each = f"{texts.speaker}({texts.first}, {texts.last}).each_message" + (f".{texts.part}" if texts.part else "")
    if name in _WORDS_FUNCTIONS:
        size = _edge_size(node, src)
        example = f"ai(0).{name}({size}) in {each}.{name}({size})"
    else:
        example = f"all({each}.{name}({', '.join(_segment(src, arg) for arg in node.args)})) or any(...)"
    raise ConditionError(f"{_segment(src, node)}: several messages have no single {edge}. Read each one's, as in {example}.")


def _not_a_number(node: ast.AST, src: str) -> str:
    segment = _segment(src, node)
    hint = "write it on its own, or after not"
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr == "contains":
        hint += f"; to count, use {_segment(src, node.func.value)}.count(...)"
    elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _CHECK_AGGREGATES:
        hint += "; to count the items it holds for, use count(...)"
    return f"{segment} is a check, true or false, not a number: {hint}."


def _same_size(left: ast.AST, right: ast.AST, src: str) -> None:
    assert isinstance(left, ast.Call) and isinstance(right, ast.Call)
    if _edge_size(left, src) != _edge_size(right, src):
        raise ConditionError(
            f"{_segment(src, left)} and {_segment(src, right)} read different numbers of words, so they never match."
        )


def _check_aggregate(node: ast.Call, src: str, reads: list[ast.AST], within: _Within | None) -> str:
    assert isinstance(node.func, ast.Name)
    name = node.func.id
    example = _AGGREGATES[name]
    if within is not None:
        raise ConditionError(
            f"{name}() cannot go inside {within.name}(): write them side by side, as in any(...) and count(...) > 2."
        )
    if node.keywords or len(node.args) != 1:
        raise ConditionError(f"{name}() takes one list to go over, as in {example}.")
    arg = node.args[0]
    if name == "count" and isinstance(arg, ast.Constant) and isinstance(arg.value, str):
        raise ConditionError(
            'count("...") counts a text in a message: call it on one, as in ai(0).count("..."). '
            "count(...) around a list counts its items."
        )
    if name == "count" and _bare_list(arg, src):
        reads.append(node)
        return _NUMBER
    inner = _Within(name)
    kind = _check(arg, src, reads, inner)
    if inner.listed is None:
        if any(isinstance(op, _MEMBERSHIP) for sub in ast.walk(arg) if isinstance(sub, ast.Compare) for op in sub.ops):
            raise ConditionError(f"in already looks among a list: write it without {name}(), or split the left side too.")
        raise ConditionError(
            f"{name}() goes over a list: split the messages with each_message, each_paragraph or each_sentence, "
            f"as in {example}."
        )
    if name in _CHECK_AGGREGATES or name == "count":
        _require_check(arg, kind, src)
    elif kind != _NUMBER:
        raise ConditionError(
            f"{name}() takes a number for each item, as in {example}; to count the items where a check holds, use count(...)."
        )
    reads.append(node)
    return _CHECK if name in _CHECK_AGGREGATES else _NUMBER


def _bare_list(node: ast.AST, src: str) -> _Texts | None:
    """The list *node* names with nothing read from it, as ``count(ai(0).each_sentence)`` counts."""
    if isinstance(node, ast.Attribute) and node.attr in _UNITS:
        texts = _texts(node, src)
        if texts is not None and texts.unit:
            return texts
    return None


def _iterated(node: ast.AST, src: str) -> _Texts | None:
    """The list an aggregate's argument goes over: its first list read, not counting the pool an ``in`` looks in."""
    if bare := _bare_list(node, src):
        return bare.listed
    if isinstance(node, ast.Compare) and any(isinstance(op, _MEMBERSHIP) for op in node.ops):
        return _iterated(node.left, src)
    if isinstance(node, ast.Attribute):
        texts = _texts(node.value, src)
        return texts.listed if texts is not None and texts.unit else None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
        texts = _texts(node.func.value, src)
        return texts.listed if texts is not None and texts.unit else None
    for child in ast.iter_child_nodes(node):
        if found := _iterated(child, src):
            return found
    return None


def _check_escapes(name: str, literal: str) -> None:
    """Refuse a backslash that would not mean what it looks like in *literal*, the argument as written.

    Plain quotes take ``\\n`` (a line break), ``\\t``, ``\\\\`` and escaped quotes; any other escape is a Python one ("\\b" is
    a backspace) that a pattern never meant. In ``r"..."`` a backslash is literal, which only a pattern can use: in a text
    function ``r"\\n"`` would look for a backslash and an "n".
    """
    if "\\" not in literal:
        return
    if literal[:1] in ("r", "R"):
        if name != _PATTERN:
            raise ConditionError(f'{name}() looks for text, not a pattern: write a line break as {name}("\\n...").')
        return
    if any(escape not in _TEXT_ESCAPES for escape in re.findall(r"\\(.)", literal, re.DOTALL)):
        if name == _PATTERN:
            raise ConditionError(f'A pattern with a backslash goes in r"...", as in {_PATTERN}(r"\\bword\\b").')
        raise ConditionError(f'{name}() takes \\n, \\t, \\\\ and \\" as escapes; for a pattern, use {_PATTERN}(r"...").')


def _string_literals(literal: str) -> int:
    """How many quoted strings *literal* is: Python joins ``"a" "b"`` into one argument, which a missing comma makes."""
    try:
        return sum(1 for token in pytokenize.generate_tokens(io.StringIO(literal).readline) if token.type == pytokenize.STRING)
    except (pytokenize.TokenError, SyntaxError):
        return 1


def _require_check(node: ast.AST, kind: str, src: str) -> None:
    if kind == _CHECK:
        return
    segment = _segment(src, node)
    if kind == _WORDS:
        raise ConditionError(
            f"{segment} is words, not a check: compare it, as in ai(0).first_words(3) == ai(1).first_words(3)."
        )
    raise ConditionError(f"{segment} is a number, not a check: compare it, as in {segment} > 0.")


def _function_name(node: ast.Call, src: str) -> str:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _TEXT_FUNCTIONS and _texts(func.value, src):
        return func.attr
    if isinstance(func, ast.Name) and func.id in _AGGREGATES:
        return func.id
    if isinstance(func, ast.Name) and func.id in _TEXT_FUNCTIONS:
        example = "3" if func.id in _WORDS_FUNCTIONS else '"..."'
        raise ConditionError(f"{func.id}() reads a message; call it on one, as in ai(0).{func.id}({example}).")
    if _texts(node, src):
        raise ConditionError(f"{_segment(src, node)} needs a metric, as in {_segment(src, node)}.words.")
    raise ConditionError(
        f"Unknown function {_segment(src, func)!r}. Functions: {', '.join(_TEXT_FUNCTIONS)}; "
        f"around a list: {', '.join(_AGGREGATES)}."
    )


def _texts(node: ast.AST, src: str) -> _Texts | None:
    """The messages *node* names, as ``ai(0)``, ``user(1, 3)``, ``ai(1).dialogue`` or ``ai(0).each_sentence.dialogue`` do;
    None when it names none.

    :class:`ConditionError` for a speaker without depths, depths that are not whole numbers from 0 to MAX_DEPTH in order, a
    second ``each_``, or one after a part.
    """
    if isinstance(node, ast.Attribute) and node.attr in _PARTS:
        whole = _texts(node.value, src)
        if whole is None or whole.part:
            return None
        return replace(whole, part=node.attr)
    if isinstance(node, ast.Attribute) and node.attr in _UNITS:
        whole = _texts(node.value, src)
        if whole is None:
            return None
        if whole.part:
            raise ConditionError(f"{node.attr} comes before the part, as in ai(0).{node.attr}.{whole.part}.words.")
        if whole.unit:
            raise ConditionError(f"{_segment(src, node)}: a read splits its messages once, with one each_.")
        return replace(whole, unit=_UNITS[node.attr])
    if isinstance(node, ast.Name) and node.id in _SPEAKERS:
        raise ConditionError(f"{node.id} takes how far back to read, as in {node.id}(0).words.")
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SPEAKERS):
        return None
    speaker = node.func.id
    depths = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and type(arg.value) is int]
    if node.keywords or not 1 <= len(node.args) <= 2 or len(depths) != len(node.args):
        raise ConditionError(
            f"{speaker}() takes how far back to read, as in {speaker}(0), or a range, as in {speaker}(1, 3): {_segment(src, node)}."
        )
    first, last = depths[0], depths[-1]
    if not 0 <= first <= last <= MAX_DEPTH:
        raise ConditionError(
            f"{_segment(src, node)}: depths run from 0 to {MAX_DEPTH}, the nearer first, as in {speaker}(1, 3)."
        )
    return _Texts(speaker, first, last)


def _compile_check(pattern: str) -> None:
    # A macro stands for escaped text, so any one stands in for all of them here.
    try:
        regex.compile(_MACRO.sub("x", pattern))
    except regex.error as exc:
        raise ConditionError(f"Bad pattern {pattern!r}: {exc}.") from None


def _segment(src: str, node: ast.AST) -> str:
    return ast.get_source_segment(src, node) or type(node).__name__


@lru_cache(maxsize=256)
def _parsed(src: str) -> ast.Expression:
    """The checked tree of *src*; :class:`ConditionError` when it is not a valid condition."""
    try:
        with warnings.catch_warnings():
            # An invalid escape such as "\p" warns (DeprecationWarning before Python 3.12); _check refuses it instead.
            warnings.simplefilter("ignore", SyntaxWarning)
            warnings.simplefilter("ignore", DeprecationWarning)
            tree = ast.parse(src.strip(), mode="eval")
    except SyntaxError as exc:
        raise ConditionError(f"Syntax error: {exc.msg}.") from None
    except (ValueError, MemoryError, RecursionError):
        raise ConditionError("The condition is too deeply nested or has invalid characters.") from None
    reads: list[ast.AST] = []
    try:
        kind = _check(tree.body, src.strip(), reads)
        if not reads:
            raise ConditionError(
                "The condition reads nothing, so it never changes: use a metric or function, as in ai(0).words > 240."
            )
        _require_check(tree.body, kind, src.strip())
    except RecursionError:
        raise ConditionError("The condition is too deeply nested.") from None
    return tree


def condition_vocabulary() -> dict[str, Any]:
    """The names a condition may use, for an editor's autocomplete: the speakers that name messages, the units a list splits
    them into, the parts of a message, what every message reads (``word_functions`` take a number of words, the other
    functions text), the aggregates around a list, and the names that read the chat."""
    return {
        "speakers": list(_SPEAKERS),
        "units": list(_UNITS),
        "parts": list(_PARTS),
        "metrics": [*_METRICS, _ECHO],
        "functions": list(_TEXT_FUNCTIONS),
        "word_functions": list(_WORDS_FUNCTIONS),
        "aggregates": list(_AGGREGATES),
        "chat": [_REPLIES],
    }


def _refuse_reply_reads(tree: ast.AST, src: str) -> None:
    """Refuse a read of ``ai(0)``, which ``echo`` makes too, in a condition checked before that reply is written."""
    for node in ast.walk(tree):
        if isinstance(node, ast.Attribute) and node.attr == _ECHO:
            raise ConditionError(
                f"{_segment(src, node)} compares ai(0), the reply, which is not written yet when this is checked."
            )
        if isinstance(node, ast.Call) and (texts := _texts(node, src)) and texts.speaker == _AI and texts.first == 0:
            raise ConditionError(
                f"{_segment(src, node)} reads the reply, which is not written yet when this is checked: start at ai(1)."
            )


def validate(src: str, *, before_reply: bool = False) -> str:
    """Why *src* is not a valid condition; ``""`` when it is, or when it is blank (no condition). *before_reply* is for one
    checked before the turn's reply exists."""
    if not src.strip():
        return ""
    try:
        tree = _parsed(src)
        if before_reply:
            _refuse_reply_reads(tree, src.strip())
    except ConditionError as exc:
        return str(exc)
    return ""


def _fold(text: str) -> str:
    return text.casefold().translate(_FOLD_QUOTES)


def _part(text: str, mask: Sequence[bool], keep: bool) -> str:
    """Join retained runs with their whitespace or a separator matching the omitted text's line or paragraph boundary."""
    pieces: list[str] = []
    offset = previous_end = 0
    for flag, run in groupby(mask):
        start = offset
        offset += sum(1 for _ in run)
        if flag != keep:
            continue
        raw = text[start:offset]
        kept = raw.strip()
        if not kept:
            continue
        start += len(raw) - len(raw.lstrip())
        if pieces:
            gap = text[previous_end:start]
            if gap.isspace():
                pieces.append(gap)
            elif PARA_SPLIT.search(gap):
                pieces.append("\n\n")
            elif line := HARD_LINE_BREAK_RE.search(gap):
                pieces.append(line.group())
            else:
                pieces.append(" ")
        pieces.append(kept)
        previous_end = start + len(kept)
    return "".join(pieces)


class _Scope:
    """The metrics and functions of the messages one read names, or of one item of a list: *messages* oldest first, read as
    one text joined by blank lines."""

    def __init__(self, messages: Sequence[str], run: _Run) -> None:
        self.text = "\n\n".join(message for message in messages if message)
        self._messages = messages
        self._run = run
        self._metrics: dict[str, tuple[float, str]] = {}

    @cached_property
    def folded(self) -> str:
        return _fold(self.text)

    @cached_property
    def tokens(self) -> list[str]:
        """The text's words as ``words`` counts them, case and punctuation dropped; ``""`` parts messages, so no echo spans two."""
        tokens: list[str] = []
        for message in self._messages:
            tokens.extend(("", *_tokens(message)) if tokens else _tokens(message))
        return tokens

    def echo(self, other: _Scope) -> tuple[float, str]:
        """The longest run of words this text shares with *other*, and the run, for the report."""
        mine, theirs = self.tokens, other.tokens
        match = SequenceMatcher(None, mine, theirs, autojunk=False).find_longest_match(0, len(mine), 0, len(theirs))
        if not match.size:
            return 0, "0"
        run = mine[match.a : match.a + match.size]
        shown = " ".join(run[:_ECHO_SHOWN_WORDS]) + (" …" if match.size > _ECHO_SHOWN_WORDS else "")
        return match.size, f'{match.size} ("{shown}")'

    def metric(self, name: str) -> tuple[float, str]:
        """The metric's value and how the report shows it."""
        if name not in self._metrics:
            self._metrics[name] = self._measure(name)
        return self._metrics[name]

    def _measure(self, name: str) -> tuple[float, str]:
        if name != "max_repeat":
            value = _METRIC_VALUES[name](self.text)
            return value, str(value)
        skip = STOPWORDS | self._run.names()
        counts = Counter(token for token in tokenize(self.text) if token not in skip and not token.isdigit())
        if not counts:
            return 0, "0"
        word, top = counts.most_common(1)[0]
        return top, f'{top} ("{word}")'

    def call(self, name: str, args: list[str]) -> int | bool:
        if name == "count":
            return sum(self._run.count(self.folded, needle) for needle in args)
        if name == "contains":
            return any(self._run.count(self.folded, needle) for needle in args)
        if name == _PATTERN:
            return self._run.matches(args[0], self.text)
        return _at_edge(self.folded, name, args)

    def edge_words(self, name: str, size: int) -> _Words:
        """The text's first or last *size* words, or none when it has fewer."""
        words = [token for token in self.tokens if token]
        if len(words) < size:
            return _Words(None)
        return _Words(tuple(words[:size] if name == "first_words" else words[-size:]))


def _tokens(text: str) -> list[str]:
    return [token for start, end in word_spans(text) if (token := normalize_word(text[start:end]))]


def _at_edge(folded: str, name: str, args: list[str]) -> bool:
    """Whether *folded* starts (or ends) with any of *args*, also looking past quote marks, emphasis and brackets."""
    text = folded.strip()
    start = name == "starts_with"
    bare = text.lstrip(_EDGE_MARKERS + " \t\n") if start else text.rstrip(_EDGE_MARKERS + " \t\n")
    for needle in args:
        target = _fold(needle).strip()
        if target and any(_edge_match(edge, target, start=start) for edge in (text, bare)):
            return True
    return False


def _edge_match(text: str, target: str, *, start: bool) -> bool:
    """Whether *text* starts (or ends) with *target*, a whole word where *target* has a word edge, as count matches it:
    "She" does not start "Shelly"."""
    if start:
        after = text[len(target) : len(target) + 1]
        return text.startswith(target) and not (_word_edge(target[-1]) and _is_word_char(after))
    before = text[: len(text) - len(target)][-1:]
    return text.endswith(target) and not (_word_edge(target[0]) and _is_word_char(before))


def _is_word_char(char: str) -> bool:
    return bool(char) and bool(regex.match(_WORD_CHAR, char))


def _word_edge(char: str) -> bool:
    return bool(regex.match(_WORD_CHAR, char)) and not CJK_WORD_CHAR.match(char)


def _shown(value: int | bool) -> str:
    """A function's result as the report shows it: a count, or true/false."""
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


def _number(value: float) -> str:
    """An aggregate's number as the report shows it: a ratio to two decimals."""
    if isinstance(value, float):
        return str(int(value)) if value.is_integer() else str(round(value, 2))
    return str(value)


def _spans(text: str, pieces: Sequence[str]) -> Iterator[tuple[int, int]]:
    """Where each of *pieces*, substrings of *text* in order, stands in it."""
    cursor = 0
    for piece in pieces:
        start = text.find(piece, cursor)
        if start < 0:
            continue
        cursor = start + len(piece)
        yield start, cursor


def _message_noun(speaker: str, depth: int, subject: str) -> str:
    """The message *depth* back from *speaker*'s newest; ``ai(0)`` is *subject*."""
    if speaker == _AI:
        if depth == 0:
            return subject
        if depth == 1:
            return "the previous reply"
        return f"the {_ordinal(depth)} reply before this one"
    return "the latest user message" if depth == 0 else f"the {_ordinal(depth + 1)} most recent user message"


@dataclass(frozen=True, slots=True)
class _Item:
    """One item of a list: its name in the report, and its span of *message*, the whole message it is part of."""

    label: str
    message: str
    start: int
    end: int

    @property
    def text(self) -> str:
        return self.message[self.start : self.end]


@dataclass(slots=True)
class _Run:
    """One evaluation: its inputs, its scopes, the values it read, and the matching time its regexes have left. While an
    aggregate goes over a list, *index* is the item it is at, and *captured* holds what the item's reads gave."""

    src: str
    inputs: ConditionInputs
    expand: Expand | None
    regex_budget: float = REGEX_DEADLINE_SECONDS
    values: list[tuple[str, str]] = field(default_factory=list)
    scopes: dict[_Texts, _Scope] = field(default_factory=dict)
    item_scopes: dict[tuple[_Texts, int], _Scope] = field(default_factory=dict)
    lists: dict[_Texts, list[_Item]] = field(default_factory=dict)
    pools: dict[str, tuple[list[_Words], Counter[tuple[str, ...]]]] = field(default_factory=dict)
    by_speaker: dict[str, list[str]] = field(default_factory=dict)
    masks: dict[str, list[bool]] = field(default_factory=dict)
    parts: dict[str, tuple[str, str]] = field(default_factory=dict)
    index: int = 0
    captured: list[tuple[str, Any]] | None = None
    _names: frozenset[str] | None = None

    def scope(self, texts: _Texts) -> _Scope:
        if texts.unit:
            return self.item_scope(texts, self.index)
        if texts not in self.scopes:
            chosen = reversed(self.newest_first(texts.speaker)[texts.first : texts.last + 1])
            messages = [self.part(message, texts.part) if texts.part else message.strip() for message in chosen]
            self.scopes[texts] = _Scope(messages, self)
        return self.scopes[texts]

    def item_scope(self, texts: _Texts, index: int) -> _Scope:
        """Item *index* of the list *texts* reads, narrowed to its share of the whole message's part: a quote may run
        across sentences, so the part is found on the message, not the item."""
        key = (texts, index)
        if key not in self.item_scopes:
            item = self.items(texts.listed)[index]
            text = item.text
            if texts.part:
                mask = self.mask(item.message)[item.start : item.end]
                text = _part(text, mask, keep=texts.part == "narration")
            self.item_scopes[key] = _Scope([text.strip()], self)
        return self.item_scopes[key]

    def items(self, listed: _Texts) -> list[_Item]:
        """The items of *listed* in chat order. Each depth asked is one message, empty when it is not there yet; paragraphs
        and sentences come only from the messages there are."""
        if listed not in self.lists:
            newest = self.newest_first(listed.speaker)
            items: list[_Item] = []
            for depth in range(listed.last, listed.first - 1, -1):
                message = newest[depth] if depth < len(newest) else ""
                noun = _message_noun(listed.speaker, depth, _THIS_REPLY)
                if listed.unit == "message":
                    start = len(message) - len(message.lstrip())
                    items.append(_Item(noun, message, start, start + len(message.strip())))
                    continue
                pieces = split_paragraphs(message) if listed.unit == "paragraph" else split_sentences(message)
                where = f" of {noun}" if listed.first != listed.last else ""
                for number, (start, end) in enumerate(_spans(message, pieces), 1):
                    items.append(_Item(f"{listed.unit} {number}{where}", message, start, end))
            self.lists[listed] = items
        return self.lists[listed]

    def newest_first(self, speaker: str) -> list[str]:
        """*speaker*'s messages, newest first: ai's begin with the reply being checked."""
        if speaker not in self.by_speaker:
            role = _SPEAKERS[speaker]
            earlier = [text for kind, text in reversed(self.inputs.messages) if kind == role]
            self.by_speaker[speaker] = [self.inputs.draft, *earlier] if speaker == _AI else earlier
        return self.by_speaker[speaker]

    def mask(self, message: str) -> list[bool]:
        if message not in self.masks:
            self.masks[message] = narration_mask(message)
        return self.masks[message]

    def part(self, message: str, part: str) -> str:
        if message not in self.parts:
            mask = self.mask(message)
            self.parts[message] = (_part(message, mask, keep=False), _part(message, mask, keep=True))
        return self.parts[message][_PARTS.index(part)]

    def record(self, node: ast.AST, shown: str) -> None:
        label = _segment(self.src, node)
        if all(label != seen for seen, _ in self.values):
            self.values.append((label, shown))

    def note(self, node: ast.AST, texts: _Texts, shown: str, value: Any) -> None:
        """Record what a read gave; an item's read is kept for the aggregate's witness instead."""
        if not texts.unit:
            self.record(node, shown)
        elif self.captured is not None:
            self.captured.append((shown, value))

    def names(self) -> frozenset[str]:
        """The words of the character's and the user's names, which max_repeat leaves out; none without macros."""
        if self._names is None:
            expand = self.expand
            filled = [expand(macro) for macro in _NAME_MACROS] if expand is not None else []
            self._names = frozenset(word for name in filled if "{{" not in name for word in tokenize(name))
        return self._names

    def count(self, folded: str, needle: str) -> int:
        target = _fold(needle)
        if not target:
            return 0
        pattern = regex.escape(target)
        # A whole word starts and ends at a boundary, except at a Han or kana character, which runs on without spaces.
        if _word_edge(target[0]):
            pattern = f"(?<!{_WORD_CHAR})" + pattern
        if _word_edge(target[-1]):
            pattern += f"(?!{_WORD_CHAR})"
        return self.matches(pattern, folded)

    def matches(self, pattern: str, text: str) -> int:
        """How many times *pattern* matches in *text*, spending the run's regex budget; TimeoutError once it is gone."""
        if self.regex_budget <= 0:
            raise TimeoutError
        started = monotonic()
        try:
            return sum(1 for _ in regex.finditer(pattern, text, timeout=self.regex_budget))
        finally:
            self.regex_budget -= monotonic() - started

    def text_arg(self, raw: str, *, pattern: bool) -> str:
        if self.expand is None or "{{" not in raw:
            return raw
        if not pattern:
            return self.expand(raw)
        # Each macro in a pattern stands for its text, escaped: a name cannot change what the pattern means.
        expand = self.expand
        return _MACRO.sub(lambda match: regex.escape(expand(match.group(0))), raw)

    def eval(self, node: ast.AST) -> Any:
        if isinstance(node, ast.Expression):
            return self.eval(node.body)
        if isinstance(node, ast.BoolOp):
            is_and = isinstance(node.op, ast.And)
            result: Any = None
            for value in node.values:
                result = self.eval(value)
                if bool(result) != is_and:
                    return result
            return result
        if isinstance(node, ast.UnaryOp):
            return _UNARY[type(node.op)](self.eval(node.operand))
        if isinstance(node, ast.Compare):
            if isinstance(node.ops[0], _MEMBERSHIP):
                found = self.among(node.left, node.comparators[0])
                return found == isinstance(node.ops[0], ast.In)
            left = self.eval(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self.eval(comparator)
                if not _COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.BinOp):
            return _ARITHMETIC[type(node.op)](self.eval(node.left), self.eval(node.right))
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            replies = sum(1 for role, _ in self.inputs.messages if role == _SPEAKERS[_AI])
            self.record(node, str(replies))
            return replies
        if isinstance(node, ast.Attribute):
            named = _texts(node.value, self.src)
            assert named is not None
            if node.attr == _ECHO:
                value, shown = self.scope(_REPLY).echo(self.scope(named))
            else:
                value, shown = self.scope(named).metric(node.attr)
            self.note(node, named, shown, value)
            return value
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                return self.aggregate(node)
            assert isinstance(node.func, ast.Attribute)
            named = _texts(node.func.value, self.src)
            assert named is not None
            scope, name = self.scope(named), node.func.attr
            if name in _WORDS_FUNCTIONS:
                words = scope.edge_words(name, _edge_size(node, self.src))
                self.note(node, named, words.shown(), words)
                return words
            texts = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            args = [self.text_arg(text, pattern=name == _PATTERN) for text in texts]
            value = scope.call(name, args)
            self.note(node, named, _shown(value), value)
            return value
        raise ConditionError(f"Unsupported syntax: {_segment(self.src, node)}.")

    def among(self, left: ast.AST, node: ast.AST) -> bool:
        """Look up the left operand's words, excluding its own row only for a list-to-same-list comparison."""
        value: _Words = self.eval(left)
        assert isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute)
        named = _texts(node.func.value, self.src)
        assert named is not None
        label = _segment(self.src, node)
        if label not in self.pools:
            size, name = _edge_size(node, self.src), node.func.attr
            count = len(self.items(named.listed))
            words = [self.item_scope(named, index).edge_words(name, size) for index in range(count)]
            self.pools[label] = words, Counter(item.words for item in words if item.words is not None)
        words, counts = self.pools[label]
        if value.words is None:
            return False
        found = counts[value.words]
        if _iterated(left, self.src) == named.listed and words[self.index] == value:
            found -= 1
        return found > 0

    def aggregate(self, node: ast.Call) -> Any:
        """Go over the list the aggregate's argument reads, item by item, and record its answer with a witness."""
        assert isinstance(node.func, ast.Name)
        name, arg = node.func.id, node.args[0]
        if bare := _bare_list(arg, self.src):
            total = len(self.items(bare.listed))
            self.record(node, str(total))
            return total
        listed = _iterated(arg, self.src)
        assert listed is not None
        items = self.items(listed)
        results: list[tuple[Any, list[tuple[str, Any]]]] = []
        try:
            for index, item in enumerate(items):
                self.index, self.captured = index, []
                value = self.eval(arg)
                if name == "any" and value:
                    self.record(node, f"true ({_witness(item, self.captured)})")
                    return True
                if name == "all" and not value:
                    self.record(node, f"false ({_witness(item, self.captured)})")
                    return False
                results.append((value, self.captured))
        finally:
            self.index, self.captured = 0, None
        if name in _CHECK_AGGREGATES:
            # Over no items, all() is false like any(): a streak does not hold before there are messages to make it.
            held = name == "all" and bool(items)
            self.record(node, _shown(held))
            return held
        if name == "count":
            total = sum(1 for value, _ in results if value)
            self.record(node, str(total))
            return total
        if name == "sum":
            amount = sum(value for value, _ in results)
            self.record(node, _number(amount))
            return amount
        if not results:
            self.record(node, "0")
            return 0
        pick = max if name == "max" else min
        best = pick(range(len(results)), key=lambda index: results[index][0])
        value = results[best][0]
        shown = _number(value)
        self.record(node, f"{shown} ({_witness(items[best], results[best][1], value=shown)})")
        return value


def _witness(item: _Item, captured: Sequence[tuple[str, Any]], *, value: str = "") -> str:
    """The item an aggregate's answer rests on, as the report names it: where it stands, the number its check read (unless
    it is the aggregate's own *value*), and a short quote, the words it compared or else its opening words."""
    shown = [item.label]
    quote = ""
    for read_shown, read in captured:
        if isinstance(read, _Words):
            quote = quote or (read_shown if read.words else "")
        elif not isinstance(read, bool) and len(shown) == 1:
            number = _QUOTED_VALUE.sub(_UNNESTED, read_shown)
            if value and (number == value or number.startswith(f"{value}, ")):
                number = number[len(value) + 2 :]
            if number:
                shown.append(number)
    if not quote and '"' not in shown[-1]:
        words = _tokens(item.text)
        if words:
            quote = f'"{" ".join(words[:_WITNESS_WORDS])}{" …" if len(words) > _WITNESS_WORDS else ""}"'
    return ", ".join([*shown, quote] if quote else shown)


def evaluate(src: str, inputs: ConditionInputs, *, expand: Expand | None = None) -> ConditionResult:
    """Run condition *src* over *inputs*. *expand* fills the macros in its text arguments.

    A blank script passes. A script does not pass, and ``error`` says why, when it does not validate, its regexes spend more
    than their shared budget, or a macro expansion fails.
    """
    if not src.strip():
        return ConditionResult(passed=True)
    run = _Run(src.strip(), inputs, expand)
    try:
        return ConditionResult(passed=bool(run.eval(_parsed(src))), values=tuple(run.values))
    except TimeoutError:
        error = f"A pattern ran past {int(REGEX_DEADLINE_SECONDS * 1000)} ms."
    except ConditionError as exc:
        error = str(exc)
    except Exception as exc:  # A macro expansion or a metric that failed: the condition does not hold.
        error = f"{type(exc).__name__}: {exc}"
    return ConditionResult(passed=False, values=tuple(run.values), error=error)


def condition_report(src: str, result: ConditionResult, *, subject: str = "draft") -> str:
    """What ``{{condition}}`` stands for: the condition in plain English, with ``ai(0)`` called *subject* as the prompt
    around it calls it, and the values it read, as ``the draft has more than 240 words (found 312)``."""
    return describe(src, result.values, subject=subject)


def describe(src: str, values: Sequence[tuple[str, str]] = (), *, subject: str = "this reply") -> str:
    """Condition *src* in sparse plain English; ``ai(0)`` is *subject*. *values*, as a result reads them, follow what they
    measure. ``""`` when blank; a script that does not validate comes back as written."""
    script = src.strip()
    if not script:
        return ""
    try:
        tree = _parsed(script)
    except ConditionError:
        return " ".join(script.split())
    subject = f"the {subject}" if subject in ("draft", "reply") else subject
    return _English(script, subject, dict(values)).check(tree.body, negate=False)


_COUNT_UNITS: Mapping[str, str] = {
    "words": "word",
    "chars": "character",
    "paragraphs": "paragraph",
    "sentences": "sentence",
}
# Comparison -> its phrase, and the comparison that is its negation or that reads it from the other side.
_COMPARE_PHRASES: Mapping[type[ast.cmpop], str] = {
    ast.Gt: "is more than",
    ast.GtE: "is at least",
    ast.Lt: "is less than",
    ast.LtE: "is at most",
    ast.Eq: "is exactly",
    ast.NotEq: "is not",
}
_AMOUNT_PHRASES: Mapping[type[ast.cmpop], str] = {
    ast.Gt: "more than",
    ast.GtE: "at least",
    ast.Lt: "fewer than",
    ast.LtE: "at most",
    ast.Eq: "exactly",
}
_NEGATED: Mapping[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Gt: ast.LtE,
    ast.GtE: ast.Lt,
    ast.Lt: ast.GtE,
    ast.LtE: ast.Gt,
    ast.Eq: ast.NotEq,
    ast.NotEq: ast.Eq,
}
_FLIPPED: Mapping[type[ast.cmpop], type[ast.cmpop]] = {
    ast.Gt: ast.Lt,
    ast.GtE: ast.LtE,
    ast.Lt: ast.Gt,
    ast.LtE: ast.GtE,
    ast.Eq: ast.Eq,
    ast.NotEq: ast.NotEq,
}
# Arithmetic -> (symbol, precedence).
_ARITHMETIC_SYMBOLS: Mapping[type[ast.operator], tuple[str, int]] = {
    ast.Add: ("+", 1),
    ast.Sub: ("-", 1),
    ast.Mult: ("times", 2),
    ast.Div: ("÷", 2),
    ast.Mod: ("mod", 2),
}
# A value that quotes what it measured, as ``8 ("the rain kept")``: shown as ``8, "the rain kept"`` so parentheses do not nest.
_QUOTED_VALUE = re.compile(r"^(\S+) \((.*)\)$", re.DOTALL)
_UNNESTED = r"\1, \2"


def _joined(items: Sequence[str], conjunction: str) -> str:
    if len(items) <= 2:
        return f" {conjunction} ".join(items)
    return f"{', '.join(items[:-1])}, {conjunction} {items[-1]}"


def _ordinal(value: int) -> str:
    suffix = "th" if 11 <= value % 100 <= 13 else {1: "st", 2: "nd", 3: "rd"}.get(value % 10, "th")
    return f"{value}{suffix}"


def _quantity(amount: str, unit: str, plural: str = "") -> str:
    label = unit if amount.rsplit(" ", 1)[-1].lstrip("+-") == "1" else plural or f"{unit}s"
    return f"{amount} {label}"


def _literal(node: ast.AST) -> bool:
    """A number as written, signed or not: a comparison reads better with it on the right."""
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub | ast.UAdd):
        node = node.operand
    return isinstance(node, ast.Constant) and type(node.value) in (int, float)


# Stands for the item an aggregate goes over while its check is rendered; filled with "a paragraph of the draft" and the like.
_ITEM = "\x00"
# A verb after a plural subject: "more than 2 paragraphs of the draft start with".
_PLURAL_VERBS: Mapping[str, str] = {
    "has": "have",
    "does": "do",
    "is": "are",
    "starts": "start",
    "ends": "end",
    "contains": "contain",
    "shares": "share",
    "opens": "open",
    "closes": "close",
}
# Words function -> (verb, its base form).
_EDGE_VERBS: Mapping[str, tuple[str, str]] = {"first_words": ("opens", "open"), "last_words": ("closes", "close")}


def _singular(amount: str) -> bool:
    return amount.rsplit(" ", 1)[-1].lstrip("+-") == "1"


def _unit_names(listed: _Texts) -> tuple[str, str]:
    """What one item of *listed* is called, and several."""
    if listed.unit == "message":
        return ("reply", "replies") if listed.speaker == _AI else ("message", "messages")
    return listed.unit, f"{listed.unit}s"


def _edge_call(node: ast.AST) -> bool:
    return isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _WORDS_FUNCTIONS


@dataclass(slots=True)
class _English:
    """One rendering of a checked tree: its source, what ``ai(0)`` is called, the values not yet shown, and the list the
    aggregate being rendered goes over."""

    src: str
    subject: str
    values: dict[str, str]
    listed: _Texts | None = None

    def check(self, node: ast.AST, *, negate: bool) -> str:
        return self.clause(node, negate=negate)[0]

    def clause(self, node: ast.AST, *, negate: bool) -> tuple[str, str]:
        """A check, or its negation when *negate*, and the bare ``and`` or ``or`` that joins its parts (``""`` when none
        does), so a caller that joins it the other way groups it. ``not`` is pushed inward rather than said."""
        if isinstance(node, ast.BoolOp):
            joiner = "and" if isinstance(node.op, ast.And) != negate else "or"
            parts = []
            for value in node.values:
                text, inner = self.clause(value, negate=negate)
                parts.append(f"({text})" if inner and inner != joiner else text)
            return f" {joiner} ".join(parts), joiner
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
            return self.clause(node.operand, negate=not negate)
        if isinstance(node, ast.Compare):
            return self.compare(node, negate=negate)
        if isinstance(node, ast.Call):
            name = _function_name(node, self.src)
            if isinstance(node.func, ast.Name) and name in _CHECK_AGGREGATES:
                return self.aggregate_check(node, negate=negate)
            if name in _CHECK_FUNCTIONS:
                return self.call_check(node, negate=negate), ""
        return (f"not ({self.number(node)})" if negate else self.number(node)), ""

    def compare(self, node: ast.Compare, *, negate: bool) -> tuple[str, str]:
        terms = (node.left, *node.comparators)
        ops = [type(op) for op in node.ops]
        if len(ops) == 1:
            if ops[0] in _MEMBERSHIP or _edge_call(terms[0]):
                return self.words_check(node, negate=negate), ""
            return self.compare_pair(terms[0], ops[0], terms[1], negate=negate), ""
        # A range such as 0 < x < 100 can share a single subject and unit.
        if len(ops) == 2 and _literal(terms[0]) and _literal(terms[2]):
            first_op, last_op = _FLIPPED[ops[0]], ops[1]
            if negate:
                first_op, last_op = _NEGATED[first_op], _NEGATED[last_op]
            first, last = _AMOUNT_PHRASES.get(first_op), _AMOUNT_PHRASES.get(last_op)
            if first and last:
                joiner = "or" if negate else "and"
                amount = f"{first} {self.number(terms[0])} {joiner} {last} {self.number(terms[2])}"
                if clause := self.count_check(terms[1], amount):
                    return self.valued(terms[1], clause, prefix="found "), joiner
        # A relative clause refers back to the previous operand without repeating its expression.
        left = self.number(terms[0])
        comparisons = [f"{_COMPARE_PHRASES[op]} {self.number(term)}" for op, term in zip(ops, terms[1:], strict=True)]
        text = f"{left} {', which '.join(comparisons)}"
        return (f"not ({text})" if negate else text), ""

    def compare_pair(self, left: ast.AST, op: type[ast.cmpop], right: ast.AST, *, negate: bool) -> str:
        op = _NEGATED[op] if negate else op
        if _literal(left) and not _literal(right):
            left, op, right = right, _FLIPPED[op], left
        if _literal(right):
            bound = self.number(right)
            if bound == "0" and op in (ast.Eq, ast.NotEq):
                match left:
                    case ast.BinOp(
                        left=ast.Name(id="replies") as replies, op=ast.Mod(), right=ast.Constant(value=int(divisor))
                    ) if divisor > 0:
                        relation = "is" if op is ast.Eq else "is not"
                        return f"{self.number(replies)} {relation} divisible by {int(divisor)}"
            if isinstance(left, ast.Attribute) and left.attr == _ECHO:
                texts = _texts(left.value, self.src)
                assert texts is not None
                target = self.echo_target(texts)
                if op in (ast.Eq, ast.NotEq):
                    phrase = f"the longest sequence of words {self.subject} shares with {target}"
                    clause = f"{phrase} {_COMPARE_PHRASES[op]} {_quantity(bound, 'word')} long"
                else:
                    clause = (
                        f"{self.subject} shares {_quantity(f'{_AMOUNT_PHRASES[op]} {bound}', 'word')} in a row with {target}"
                    )
                return self.valued(left, clause, prefix="found ")
            if amount := _AMOUNT_PHRASES.get(op):
                if clause := self.count_check(left, f"{amount} {bound}"):
                    return self.valued(left, clause, prefix="found ")
        return f"{self.number(left)} {_COMPARE_PHRASES[op]} {self.number(right)}"

    def count_check(self, node: ast.AST, amount: str) -> str | None:
        """Use a subject, verb and unit when the left side is a count, without formatting its observed value yet."""
        if isinstance(node, ast.Name):
            return f"the chat has {_quantity(amount, 'earlier reply', 'earlier replies')}"
        if isinstance(node, ast.Attribute):
            texts = _texts(node.value, self.src)
            assert texts is not None
            if unit := _COUNT_UNITS.get(node.attr):
                return f"{self.texts(texts, combined=True)} has {_quantity(amount, unit)}"
            if node.attr == "max_repeat":
                return f"the most-used content word in {self.texts(texts)} appears {_quantity(amount, 'time')}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if subject := self.length_extreme(node):
                return f"{subject} has {_quantity(amount, 'word')}"
            return self.counted(node, amount) if node.func.id == "count" else None
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            texts = _texts(node.func.value, self.src)
            assert texts is not None
            scope, args = self.texts(texts), self.arguments(node)
            if node.func.attr == "count" and len(args) == 1:
                return f"{args[0]} appears {_quantity(amount, 'time')} in {scope}"
            if node.func.attr == _PATTERN:
                return f"the pattern {args[0]} matches {_quantity(amount, 'time')} in {scope}"
        return None

    def counted(self, node: ast.Call, amount: str) -> str:
        """``count(...)`` compared with a number: "more than 2 paragraphs of the draft start with "She"\"."""
        arg = node.args[0]
        if bare := _bare_list(arg, self.src):
            singular, plural = _unit_names(bare)
            return f"{self.noun(replace(bare, unit=''))} has {_quantity(amount, singular, plural)}"
        listed = _iterated(arg, self.src)
        assert listed is not None
        clause = self.over(listed, arg)
        if not _singular(amount):
            clause = self.plural(clause)
        return self.fill(clause, self.quantified(listed, "count", amount), listed)

    def plural(self, clause: str) -> str:
        """*clause* with the verb after an item that leads it made plural."""
        if not clause.startswith(f"{_ITEM} "):
            return clause
        verb, space, rest = clause[2:].partition(" ")
        return f"{_ITEM} {_PLURAL_VERBS.get(verb, verb)}{space}{rest}"

    def aggregate_check(self, node: ast.Call, *, negate: bool) -> tuple[str, str]:
        """``any(...)`` or ``all(...)``: the check said of a quantified item, with the item it rests on."""
        assert isinstance(node.func, ast.Name)
        name, arg = node.func.id, node.args[0]
        listed = _iterated(arg, self.src)
        assert listed is not None
        joiner = ""
        if listed.unit == "message" and listed.first == listed.last:
            # There is exactly one row even for a missing depth. Both quantifiers reduce to its predicate.
            text, joiner = self.clause(arg, negate=negate)
        elif listed.unit == "message" and name == "all" and isinstance(arg, ast.Call):
            text = self.call_check(arg, negate=negate, every_message=True)
        else:
            form = {("any", False): "any", ("any", True): "none", ("all", False): "every", ("all", True): "not every"}
            text = self.fill(self.over(listed, arg), self.quantified(listed, form[name, negate]), listed)
        witness = self.witness(self.values.pop(_segment(self.src, node), None))
        if witness:
            text += f" ({'found' if (name == 'any') != negate else 'except'}: {witness})"
        return text, joiner

    def length_extreme(self, node: ast.Call) -> str:
        """The paragraph or sentence picked by a minimum or maximum word count."""
        if not isinstance(node.func, ast.Name) or node.func.id not in ("min", "max"):
            return ""
        arg = node.args[0]
        if not isinstance(arg, ast.Attribute) or arg.attr != "words":
            return ""
        texts = _texts(arg.value, self.src)
        if not texts or texts.part or texts.unit not in ("paragraph", "sentence"):
            return ""
        which = "longest" if node.func.id == "max" else "shortest"
        return f"the {which} {texts.unit} in {self.noun(texts)}"

    def aggregate_number(self, node: ast.Call) -> str:
        assert isinstance(node.func, ast.Name)
        name, arg = node.func.id, node.args[0]
        if name in _CHECK_AGGREGATES:
            return f"({self.aggregate_check(node, negate=False)[0]})"
        if name == "count" and (bare := _bare_list(arg, self.src)):
            return self.valued(node, f"the number of {_unit_names(bare)[1]} in {self.noun(replace(bare, unit=''))}")
        listed = _iterated(arg, self.src)
        assert listed is not None
        that = f"that {_unit_names(listed)[0]}"
        if name == "count":
            clause = self.over(listed, arg)
            if clause.startswith(f"{_ITEM} "):
                phrase = f"how many {self.fill(self.plural(clause), self.quantified(listed, 'many'), listed)}"
            else:
                phrase = f"the number of {self.quantified(listed, 'all')} for which {self.fill(clause, that, listed)}"
            return self.valued(node, phrase)
        inner = _texts(arg.value, self.src) if isinstance(arg, ast.Attribute) else None
        if subject := self.length_extreme(node):
            phrase = f"the word count of {subject}"
        elif name != "sum" and isinstance(arg, ast.Attribute) and arg.attr in _COUNT_UNITS and inner and not inner.part:
            most = "most" if name == "max" else "fewest"
            phrase = f"the {most} {_COUNT_UNITS[arg.attr]}s in {self.quantified(listed, 'any')}"
        else:
            lead = {"max": "the highest", "min": "the lowest", "sum": "the total"}[name]
            phrase = f"{lead} of {self.fill(self.over(listed, arg, number=True), self.quantified(listed, 'each'), listed)}"
        shown = self.values.pop(_segment(self.src, node), None)
        if shown is None:
            return phrase
        if match := _QUOTED_VALUE.match(shown):
            return f"{phrase} ({match.group(1)} in {self.witness(shown)})"
        return f"{phrase} ({shown})"

    def over(self, listed: _Texts, node: ast.AST, *, number: bool = False) -> str:
        """*node* rendered with each read of *listed* said as the item it is at."""
        outer, self.listed = self.listed, listed
        try:
            return self.number(node) if number else self.check(node, negate=False)
        finally:
            self.listed = outer

    def quantified(self, listed: _Texts, form: str, amount: str = "") -> str:
        """The items of *listed* as a check says them: "a paragraph of the draft", "none of the previous 5 replies"."""
        noun = self.noun(replace(listed, unit=""))
        if listed.unit == "message":
            if form == "all" or (listed.first == listed.last and form != "count"):
                return noun
            lead = {"any": "one", "none": "none", "every": "every one", "not every": "not every one", "each": "each"}
            return f"{amount if form == 'count' else lead.get(form, '')} of {noun}".strip()
        unit, units = _unit_names(listed)
        if form == "count":
            return f"{_quantity(amount, unit, units)} of {noun}"
        if form in ("many", "all"):
            return f"{units} of {noun}"
        lead = {"any": "a", "none": "no", "every": "every", "not every": "not every", "each": "each"}[form]
        return f"{lead} {unit} of {noun}"

    def fill(self, clause: str, first: str, listed: _Texts) -> str:
        """*clause* with its first item said as *first*, and any later one as "that paragraph"."""
        head, *rest = clause.split(_ITEM)
        if not rest:
            return clause
        return head + first + f"that {_unit_names(listed)[0]}".join(rest)

    def witness(self, shown: str | None) -> str:
        """The item an aggregate's value names, with ai(0) called as this description calls it."""
        match = _QUOTED_VALUE.match(shown or "")
        if not match:
            return ""
        label, sep, rest = match.group(2).partition(", ")
        return label.replace(_THIS_REPLY, self.subject) + sep + rest

    def words_check(self, node: ast.Compare, *, negate: bool) -> str:
        """``==``, ``!=`` or ``in`` over opening or closing words: "the draft opens with the same 3 words as ...\"."""
        left, right = node.left, node.comparators[0]
        assert isinstance(left, ast.Call) and isinstance(left.func, ast.Attribute)
        assert isinstance(right, ast.Call) and isinstance(right.func, ast.Attribute)
        op = type(node.ops[0])
        held = (op in (ast.In, ast.Eq)) != negate
        mine, theirs = _texts(left.func.value, self.src), _texts(right.func.value, self.src)
        assert mine is not None and theirs is not None
        verb, base = _EDGE_VERBS[left.func.attr]
        subject = self.valued(left, self.texts(mine))
        other = (
            self.pool(theirs, every=not held, other=mine.listed == theirs.listed)
            if op in _MEMBERSHIP
            else self.valued(right, self.texts(theirs))
        )
        tail = f"as {other}" if right.func.attr == left.func.attr else f"{other} {_EDGE_VERBS[right.func.attr][0]} with"
        size = _quantity(str(_edge_size(left, self.src)), "word")
        return f"{subject} {verb if held else f'does not {base}'} with the same {size} {tail}"

    def pool(self, texts: _Texts, *, every: bool, other: bool) -> str:
        """The list an ``in`` looks in: "a paragraph of the previous 5 replies", or "another" when it is the list itself."""
        noun = self.noun(replace(texts, part="", unit=""))
        if texts.unit == "message":
            if texts.first == texts.last:
                lead = "any other" if every else "another"
                phrase = f"{lead} {_unit_names(texts)[0]} in that range" if other else noun
            else:
                lead = ("any other one" if other else "any") if every else ("another one" if other else "one")
                phrase = f"{lead} of {noun}"
        else:
            lead = ("any other" if other else "any") if every else ("another" if other else "a")
            phrase = f"{lead} {texts.unit} of {noun}"
        return f"the {texts.part} in {phrase}" if texts.part else phrase

    def call_check(self, node: ast.Call, *, negate: bool, every_message: bool = False) -> str:
        assert isinstance(node.func, ast.Attribute)
        texts = _texts(node.func.value, self.src)
        assert texts is not None
        name = node.func.attr
        needles = self.arguments(node)
        args = _joined(needles, "or")
        if every_message:
            noun = self.noun(texts)
            how = "do not all" if negate else "all"
            if name == "contains":
                part = f" in their {texts.part}" if texts.part else ""
                return f"{noun} {how} contain {args}{part}"
            edge = "start" if name == "starts_with" else "end"
            part = f" their {texts.part}" if texts.part else ""
            return f"{noun} {how} {edge}{part} with {args}"
        noun = self.texts(texts, combined=True)
        if name == "contains":
            if negate and len(needles) > 1:
                args = f"any of {args}"
            return f"{noun} {'does not contain' if negate else 'contains'} {args}"
        edge = "start" if name == "starts_with" else "end"
        return f"{noun} does not {edge} with {args}" if negate else f"{noun} {edge}s with {args}"

    def arguments(self, node: ast.Call) -> list[str]:
        return [_segment(self.src, arg) for arg in node.args]

    def number(self, node: ast.AST) -> str:
        if isinstance(node, ast.Constant):
            value = node.value
            return str(int(value)) if isinstance(value, float) and value.is_integer() and abs(value) < 1e15 else str(value)
        if isinstance(node, ast.Name):
            return self.valued(node, "the number of earlier replies")
        if isinstance(node, ast.Attribute):
            texts = _texts(node.value, self.src)
            assert texts is not None
            scope = self.texts(texts, combined=node.attr in _COUNT_UNITS)
            if node.attr == _ECHO:
                phrase = f"the number of words in the longest sequence {self.subject} shares with {self.echo_target(texts)}"
            elif node.attr == "max_repeat":
                phrase = f"the number of times the most-used content word appears in {scope}"
            else:
                phrase = f"the {_COUNT_UNITS[node.attr]} count for {scope}"
            return self.valued(node, phrase)
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name):
                return self.aggregate_number(node)
            name = _function_name(node, self.src)
            if name in _CHECK_FUNCTIONS:
                return f"({self.call_check(node, negate=False)})"
            assert isinstance(node.func, ast.Attribute)
            texts = _texts(node.func.value, self.src)
            assert texts is not None
            args = self.arguments(node)
            if name in _WORDS_FUNCTIONS:
                edge = "first" if name == "first_words" else "last"
                return self.valued(node, f"the {edge} {args[0]} words of {self.texts(texts)}")
            if name == _PATTERN:
                what = f"the number of matches for the pattern {args[0]}"
            else:
                what = f"the count of {args[0]}" if len(args) == 1 else f"the combined count of {_joined(args, 'and')}"
            return self.valued(node, f"{what} in {self.texts(texts)}")
        if isinstance(node, ast.BinOp):
            symbol, rank = _ARITHMETIC_SYMBOLS[type(node.op)]
            left, right = self.number(node.left), self.number(node.right)
            if isinstance(node.left, ast.BinOp) and (
                isinstance(node.left.op, ast.Mod) or _ARITHMETIC_SYMBOLS[type(node.left.op)][1] < rank
            ):
                left = f"({left})"
            if isinstance(node.right, ast.BinOp) and (
                isinstance(node.right.op, ast.Mod) or _ARITHMETIC_SYMBOLS[type(node.right.op)][1] <= rank
            ):
                right = f"({right})"
            if isinstance(node.op, ast.Mod):
                return f"the remainder after dividing {left} by {right}"
            return f"{left} {symbol} {right}"
        if isinstance(node, ast.UnaryOp) and not isinstance(node.op, ast.Not):
            operand = self.number(node.operand)
            if isinstance(node.operand, ast.BinOp):
                operand = f"({operand})"
            return f"{'-' if isinstance(node.op, ast.USub) else '+'}{operand}"
        return f"({self.check(node, negate=False)})"

    def valued(self, node: ast.AST, phrase: str, *, prefix: str = "") -> str:
        """*phrase* with the value read at *node*, the first time it is shown."""
        shown = self.values.pop(_segment(self.src, node), None)
        if shown is None:
            return phrase
        if isinstance(node, ast.Call) and self.length_extreme(node):
            if match := _QUOTED_VALUE.match(shown):
                label = self.witness(shown).partition(", ")[0]
                return f"{phrase} ({label} has {match[1]})"
            return f"{phrase} (found 0, no items)"
        return f"{phrase} ({prefix}{_QUOTED_VALUE.sub(_UNNESTED, shown)})"

    def echo_target(self, texts: _Texts) -> str:
        noun = self.noun(texts)
        if texts.first != texts.last and noun != _ITEM:
            noun = f"any of {noun}"
        return f"the {texts.part} in {noun}" if texts.part else noun

    def texts(self, texts: _Texts, *, combined: bool = False) -> str:
        noun = self.noun(texts)
        if combined and texts.first != texts.last and noun != _ITEM:
            return f"the combined {texts.part or 'text'} of {noun}"
        return f"the {texts.part} in {noun}" if texts.part else noun

    def noun(self, texts: _Texts) -> str:
        """The messages *texts* names, without its part; the item, when it reads the list being gone over."""
        if texts.unit and texts.listed == self.listed:
            return _ITEM
        first, last = texts.first, texts.last
        if first == last:
            return _message_noun(texts.speaker, first, self.subject)
        if texts.speaker == _AI:
            previous = "the previous reply" if last == 1 else f"the previous {last} replies"
            if first == 0:
                return f"{self.subject} and {previous}"
            if first == 1:
                return previous
            return f"the {_ordinal(first)} through {_ordinal(last)} replies before this one"
        if first == 0:
            return f"the last {last + 1} user messages"
        return f"the {_ordinal(first + 1)} through {_ordinal(last + 1)} most recent user messages"
