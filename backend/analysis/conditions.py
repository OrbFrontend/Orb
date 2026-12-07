"""Fragment conditions: a small, sandboxed Python-syntax expression over the chat's messages.

``ai(0).count("just") > 3 or ai(0).words > 1.5 * ai(1).words`` is parsed with :mod:`ast` and walked by its own evaluator;
nothing reaches ``eval``. Every read names its messages the same way: ``ai(d)`` and ``user(d)`` are the message *d* back from
that speaker's newest, where ``ai(0)`` is the reply being checked, and ``ai(a, b)`` reads depths a through b as one text.
``.dialogue`` or ``.narration`` narrows any of them to its quoted or unquoted parts, and every metric and function then reads
the same way, except that on several messages ``starts_with`` and ``ends_with`` hold only when each one does. ``echo`` compares
``ai(0)`` with the messages named, and ``replies`` counts the chat, not a text. Text appears only as a function argument, and
its macros are expanded after parsing, so a name with quotes in it cannot change the script.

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
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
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
# Metric name -> its value on a text; ``max_repeat`` also names its word, so _Scope.metric computes it.
_METRIC_VALUES: Mapping[str, Callable[[str], int]] = {
    "words": count_words,
    "chars": lambda text: len(text.strip()),
    "paragraphs": lambda text: len(split_paragraphs(text)),
    "sentences": lambda text: len(split_sentences(text)),
    "longest_paragraph": lambda text: max((count_words(p) for p in split_paragraphs(text)), default=0),
}
_METRICS = (*_METRIC_VALUES, "max_repeat")
# The longest run of words ai(0) shares with the messages named.
_ECHO = "echo"
# The chat's replies before this one; it reads no message.
_REPLIES = "replies"
# The words of an echo the report quotes.
_ECHO_SHOWN_WORDS = 12
# Function name -> (fewest, most) text arguments.
_FUNCTIONS: Mapping[str, tuple[int, int]] = {
    "count": (1, 16),
    "contains": (1, 16),
    "matches": (1, 1),
    "starts_with": (1, 16),
    "ends_with": (1, 16),
}
# Functions whose value is true or false, so they may stand as a check on their own.
_CHECK_FUNCTIONS = frozenset({"contains", "starts_with", "ends_with"})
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
    """What one read names: *speaker*'s messages from depth *first* through *last*, narrowed to *part* when set."""

    speaker: str
    first: int
    last: int
    part: str = ""


# The reply being checked, which echo compares with the messages a read names.
_REPLY = _Texts(_AI, 0, 0)


@dataclass(frozen=True, slots=True)
class ConditionResult:
    """Whether the condition held, every value it read as ``(source, value)`` in evaluation order, and any runtime error."""

    passed: bool
    values: tuple[tuple[str, str], ...] = ()
    error: str = ""


def _check(node: ast.AST, src: str, reads: list[ast.AST]) -> None:
    """Raise :class:`ConditionError` for anything outside the language; count metric reads and calls in *reads*."""
    if isinstance(node, ast.Expression):
        return _check(node.body, src, reads)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check(value, src, reads)
        return None
    if isinstance(node, ast.UnaryOp):
        if type(node.op) not in _UNARY:
            raise ConditionError(f"Unsupported operator in {_segment(src, node)!r}.")
        return _check(node.operand, src, reads)
    if isinstance(node, ast.Compare):
        if not all(type(op) in _COMPARE for op in node.ops):
            raise ConditionError("Comparisons are <, <=, >, >=, == and !=.")
        for operand in (node.left, *node.comparators):
            _check(operand, src, reads)
        return None
    if isinstance(node, ast.BinOp):
        if type(node.op) not in _ARITHMETIC:
            raise ConditionError("Arithmetic is +, -, *, / and %.")
        _check(node.left, src, reads)
        return _check(node.right, src, reads)
    if isinstance(node, ast.Constant):
        if isinstance(node.value, str):
            raise ConditionError(f"Text in quotes is only a function's argument: {_segment(src, node)}.")
        if not isinstance(node.value, int | float):
            raise ConditionError(f"Unsupported value {_segment(src, node)}.")
        return None
    if isinstance(node, ast.Name):
        if node.id == _REPLIES:
            reads.append(node)
            return None
        if node.id in _FUNCTIONS:
            raise ConditionError(f'{node.id} reads a message; call it on one, as in ai(0).{node.id}("...").')
        if node.id in _SPEAKERS:
            raise ConditionError(f"{node.id} takes how far back to read, as in {node.id}(0).words.")
        if node.id in _PARTS:
            raise ConditionError(f"{node.id} is part of a message, as in ai(0).{node.id}.words.")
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
        if node.attr in _PARTS:
            if texts.part:
                raise ConditionError(f"{named} is already a part; .{node.attr} cannot narrow it again.")
            raise ConditionError(f"{_segment(src, node)} needs a metric, as in {_segment(src, node)}.words.")
        if node.attr in _FUNCTIONS:
            raise ConditionError(f'{node.attr} is a function; call it, as in {named}.{node.attr}("...").')
        if node.attr == _REPLIES:
            raise ConditionError("replies counts the chat's replies; write it on its own.")
        if node.attr == _ECHO:
            if texts.speaker == _AI and texts.first == 0:
                raise ConditionError("echo compares the reply, ai(0), with other messages: start at ai(1), or read user(...).")
        elif node.attr not in _METRICS:
            raise ConditionError(f"{named} has no metric {node.attr!r}. Metrics: {', '.join((*_METRICS, _ECHO))}.")
        reads.append(node)
        return None
    if isinstance(node, ast.Call):
        name = _function_name(node, src)
        if node.keywords:
            raise ConditionError(f"{name}() takes no named arguments.")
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
            if name == "matches":
                _compile_check(arg.value)
        reads.append(node)
        return None
    raise ConditionError(f"Unsupported syntax: {_segment(src, node)}.")


def _check_escapes(name: str, literal: str) -> None:
    """Refuse a backslash that would not mean what it looks like in *literal*, the argument as written.

    Plain quotes take ``\\n`` (a line break), ``\\t``, ``\\\\`` and escaped quotes; any other escape is a Python one ("\\b" is
    a backspace) that a pattern never meant. In ``r"..."`` a backslash is literal, which only a pattern can use: in a text
    function ``r"\\n"`` would look for a backslash and an "n".
    """
    if "\\" not in literal:
        return
    if literal[:1] in ("r", "R"):
        if name != "matches":
            raise ConditionError(f'{name}() looks for text, not a pattern: write a line break as {name}("\\n...").')
        return
    if any(escape not in _TEXT_ESCAPES for escape in re.findall(r"\\(.)", literal, re.DOTALL)):
        if name == "matches":
            raise ConditionError('A pattern with a backslash goes in r"...", as in matches(r"\\bword\\b").')
        raise ConditionError(f'{name}() takes \\n, \\t, \\\\ and \\" as escapes; for a pattern, use matches(r"...").')


def _string_literals(literal: str) -> int:
    """How many quoted strings *literal* is: Python joins ``"a" "b"`` into one argument, which a missing comma makes."""
    try:
        return sum(1 for token in pytokenize.generate_tokens(io.StringIO(literal).readline) if token.type == pytokenize.STRING)
    except (pytokenize.TokenError, SyntaxError):
        return 1


def _check_truth(node: ast.AST, src: str) -> None:
    """Refuse a number where a check belongs: the condition itself, and each side of ``and``, ``or`` and ``not``."""
    if isinstance(node, ast.Expression):
        return _check_truth(node.body, src)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check_truth(value, src)
        return None
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.Not):
        return _check_truth(node.operand, src)
    if isinstance(node, ast.Compare):
        return None
    if isinstance(node, ast.Call) and _function_name(node, src) in _CHECK_FUNCTIONS:
        return None
    segment = _segment(src, node)
    raise ConditionError(f"{segment} is a number, not a check: compare it, as in {segment} > 0.")


def _function_name(node: ast.Call, src: str) -> str:
    func = node.func
    if isinstance(func, ast.Attribute) and func.attr in _FUNCTIONS and _texts(func.value, src):
        return func.attr
    if isinstance(func, ast.Name) and func.id in _FUNCTIONS:
        raise ConditionError(f'{func.id}() reads a message; call it on one, as in ai(0).{func.id}("...").')
    if _texts(node, src):
        raise ConditionError(f"{_segment(src, node)} needs a metric, as in {_segment(src, node)}.words.")
    raise ConditionError(f"Unknown function {_segment(src, func)!r}. Functions: {', '.join(_FUNCTIONS)}.")


def _texts(node: ast.AST, src: str) -> _Texts | None:
    """The messages *node* names, as ``ai(0)``, ``user(1, 3)`` or ``ai(1).dialogue`` do; None when it names none.

    :class:`ConditionError` for a speaker without depths, or depths that are not whole numbers from 0 to MAX_DEPTH in order.
    """
    if isinstance(node, ast.Attribute) and node.attr in _PARTS:
        whole = _texts(node.value, src)
        if whole is None or whole.part:
            return None
        return _Texts(whole.speaker, whole.first, whole.last, node.attr)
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
        _check(tree, src.strip(), reads)
        if not reads:
            raise ConditionError(
                "The condition reads nothing, so it never changes: use a metric or function, as in ai(0).words > 240."
            )
        _check_truth(tree, src.strip())
    except RecursionError:
        raise ConditionError("The condition is too deeply nested.") from None
    return tree


def condition_vocabulary() -> dict[str, Any]:
    """The names a condition may use, for an editor's autocomplete: the speakers that name messages, the parts of a message,
    what every message reads, and the names that read the chat."""
    return {
        "speakers": list(_SPEAKERS),
        "parts": list(_PARTS),
        "metrics": [*_METRICS, _ECHO],
        "functions": list(_FUNCTIONS),
        "chat": [_REPLIES],
    }


def validate(src: str) -> str:
    """Why *src* is not a valid condition; ``""`` when it is, or when it is blank (no condition)."""
    if not src.strip():
        return ""
    try:
        _parsed(src)
    except ConditionError as exc:
        return str(exc)
    return ""


def _fold(text: str) -> str:
    return text.casefold().translate(_FOLD_QUOTES)


def _part(text: str, mask: list[bool], keep: bool) -> str:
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
    """The metrics and functions of the messages one read names: *messages* oldest first, which *size* depths asked for (fewer
    exist early in a chat), read as one text joined by blank lines."""

    def __init__(self, messages: Sequence[str], size: int, run: _Run) -> None:
        self.text = "\n\n".join(message for message in messages if message)
        self._messages = messages
        self._size = size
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
        if name == "matches":
            return self._run.matches(args[0], self.text)
        # Each message must start or end so: over several, a streak, which does not hold before there are that many.
        return len(self._messages) == self._size and all(_at_edge(_fold(message), name, args) for message in self._messages)


def _tokens(text: str) -> list[str]:
    return [token for start, end in word_spans(text) if (token := normalize_word(text[start:end]))]


def _at_edge(folded: str, name: str, args: list[str]) -> bool:
    """Whether *folded* starts (or ends) with any of *args*, also looking past quote marks, emphasis and brackets."""
    text = folded.strip()
    bare = text.lstrip(_EDGE_MARKERS + " \t\n") if name == "starts_with" else text.rstrip(_EDGE_MARKERS + " \t\n")
    for needle in args:
        target = _fold(needle).strip()
        if target and any(edge.startswith(target) if name == "starts_with" else edge.endswith(target) for edge in (text, bare)):
            return True
    return False


def _word_edge(char: str) -> bool:
    return bool(regex.match(r"\w", char)) and not CJK_WORD_CHAR.match(char)


def _shown(value: int | bool) -> str:
    """A function's result as the report shows it: a count, or true/false."""
    return ("true" if value else "false") if isinstance(value, bool) else str(value)


@dataclass(slots=True)
class _Run:
    """One evaluation: its inputs, its scopes, the values it read, and the matching time its regexes have left."""

    src: str
    inputs: ConditionInputs
    expand: Expand | None
    regex_budget: float = REGEX_DEADLINE_SECONDS
    values: list[tuple[str, str]] = field(default_factory=list)
    scopes: dict[_Texts, _Scope] = field(default_factory=dict)
    by_speaker: dict[str, list[str]] = field(default_factory=dict)
    parts: dict[str, tuple[str, str]] = field(default_factory=dict)
    _names: frozenset[str] | None = None

    def scope(self, texts: _Texts) -> _Scope:
        if texts not in self.scopes:
            chosen = reversed(self.newest_first(texts.speaker)[texts.first : texts.last + 1])
            messages = [self.part(message, texts.part) if texts.part else message.strip() for message in chosen]
            self.scopes[texts] = _Scope(messages, texts.last - texts.first + 1, self)
        return self.scopes[texts]

    def newest_first(self, speaker: str) -> list[str]:
        """*speaker*'s messages, newest first: ai's begin with the reply being checked."""
        if speaker not in self.by_speaker:
            role = _SPEAKERS[speaker]
            earlier = [text for kind, text in reversed(self.inputs.messages) if kind == role]
            self.by_speaker[speaker] = [self.inputs.draft, *earlier] if speaker == _AI else earlier
        return self.by_speaker[speaker]

    def part(self, message: str, part: str) -> str:
        if message not in self.parts:
            mask = narration_mask(message)
            self.parts[message] = (_part(message, mask, keep=False), _part(message, mask, keep=True))
        return self.parts[message][_PARTS.index(part)]

    def record(self, node: ast.AST, shown: str) -> None:
        label = _segment(self.src, node)
        if all(label != seen for seen, _ in self.values):
            self.values.append((label, shown))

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
            pattern = r"(?<!\w)" + pattern
        if _word_edge(target[-1]):
            pattern += r"(?!\w)"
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
            return self._read(node, (replies, str(replies)))
        if isinstance(node, ast.Attribute):
            named = _texts(node.value, self.src)
            assert named is not None
            if node.attr == _ECHO:
                return self._read(node, self.scope(_REPLY).echo(self.scope(named)))
            return self._read(node, self.scope(named).metric(node.attr))
        if isinstance(node, ast.Call):
            assert isinstance(node.func, ast.Attribute)
            named = _texts(node.func.value, self.src)
            assert named is not None
            scope, name = self.scope(named), node.func.attr
            texts = [arg.value for arg in node.args if isinstance(arg, ast.Constant) and isinstance(arg.value, str)]
            args = [self.text_arg(text, pattern=name == "matches") for text in texts]
            value = scope.call(name, args)
            self.record(node, _shown(value))
            return value
        raise ConditionError(f"Unsupported syntax: {_segment(self.src, node)}.")

    def _read(self, node: ast.AST, metric: tuple[float, str]) -> float:
        value, shown = metric
        self.record(node, shown)
        return value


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


@dataclass(slots=True)
class _English:
    """One rendering of a checked tree: its source, what ``ai(0)`` is called, and the values not yet shown."""

    src: str
    subject: str
    values: dict[str, str]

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
        if isinstance(node, ast.Call) and _function_name(node, self.src) in _CHECK_FUNCTIONS:
            return self.call_check(node, negate=negate), ""
        return (f"not ({self.number(node)})" if negate else self.number(node)), ""

    def compare(self, node: ast.Compare, *, negate: bool) -> tuple[str, str]:
        terms = (node.left, *node.comparators)
        ops = [type(op) for op in node.ops]
        if len(ops) == 1:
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
            scope = self.texts(texts)
            if node.attr == "longest_paragraph":
                return f"the longest paragraph in {scope} has {_quantity(amount, 'word')}"
            if node.attr == "max_repeat":
                return f"the most-used content word in {scope} appears {_quantity(amount, 'time')}"
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
            texts = _texts(node.func.value, self.src)
            assert texts is not None
            scope, args = self.texts(texts), self.arguments(node)
            if node.func.attr == "count" and len(args) == 1:
                return f"{args[0]} appears {_quantity(amount, 'time')} in {scope}"
            if node.func.attr == "matches":
                return f"the pattern {args[0]} matches {_quantity(amount, 'time')} in {scope}"
        return None

    def call_check(self, node: ast.Call, *, negate: bool) -> str:
        assert isinstance(node.func, ast.Attribute)
        texts = _texts(node.func.value, self.src)
        assert texts is not None
        name = node.func.attr
        needles = self.arguments(node)
        args = _joined(needles, "or")
        several = texts.last > texts.first
        if name == "contains":
            noun = self.texts(texts, combined=True)
            if negate and len(needles) > 1:
                args = f"any of {args}"
            return f"{noun} {'does not contain' if negate else 'contains'} {args}"
        edge = "start" if name == "starts_with" else "end"
        if several:
            part = f" their {texts.part}" if texts.part else ""
            all_do = "do not all" if negate else "all"
            return f"{self.noun(texts)} {all_do} {edge}{part} with {args}"
        noun = self.texts(texts)
        return f"{noun} does not {edge} with {args}" if negate else f"{noun} {edge}s with {args}"

    def arguments(self, node: ast.Call) -> list[str]:
        return [_segment(self.src, arg) for arg in node.args]

    def number(self, node: ast.AST) -> str:
        if isinstance(node, ast.Constant):
            value = node.value
            if isinstance(value, bool):
                return str(value).lower()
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
            elif node.attr == "longest_paragraph":
                phrase = f"the word count of the longest paragraph in {scope}"
            else:
                phrase = f"the {_COUNT_UNITS[node.attr]} count for {scope}"
            return self.valued(node, phrase)
        if isinstance(node, ast.Call):
            name = _function_name(node, self.src)
            if name in _CHECK_FUNCTIONS:
                return f"({self.call_check(node, negate=False)})"
            assert isinstance(node.func, ast.Attribute)
            texts = _texts(node.func.value, self.src)
            assert texts is not None
            args = self.arguments(node)
            if name == "matches":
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
        return f"{phrase} ({prefix}{_QUOTED_VALUE.sub(_UNNESTED, shown)})"

    def echo_target(self, texts: _Texts) -> str:
        noun = self.noun(texts)
        if texts.first != texts.last:
            noun = f"any of {noun}"
        return f"the {texts.part} in {noun}" if texts.part else noun

    def texts(self, texts: _Texts, *, combined: bool = False) -> str:
        noun = self.noun(texts)
        if combined and texts.first != texts.last:
            return f"the combined {texts.part or 'text'} of {noun}"
        return f"the {texts.part} in {noun}" if texts.part else noun

    def noun(self, texts: _Texts) -> str:
        """The messages *texts* names, without its part."""
        first, last = texts.first, texts.last
        if texts.speaker == _AI:
            if first == last:
                if first == 0:
                    return self.subject
                if first == 1:
                    return "the previous reply"
                return f"the {_ordinal(first)} reply before this one"
            previous = "the previous reply" if last == 1 else f"the previous {last} replies"
            if first == 0:
                return f"{self.subject} and {previous}"
            if first == 1:
                return previous
            return f"the {_ordinal(first)} through {_ordinal(last)} replies before this one"
        if first == last:
            return "the latest user message" if first == 0 else f"the {_ordinal(first + 1)} most recent user message"
        if first == 0:
            return f"the last {last + 1} user messages"
        return f"the {_ordinal(first + 1)} through {_ordinal(last + 1)} most recent user messages"
