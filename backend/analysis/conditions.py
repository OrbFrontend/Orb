"""Fragment conditions: a small, sandboxed Python-syntax expression over a reply's text metrics.

``count("just") > 3 or words > 1.5 * prev.words`` is parsed with :mod:`ast` and walked by its own evaluator; nothing reaches
``eval``. Bare names read the draft; ``prev``, ``user``, ``dialogue`` and ``narration`` read the previous reply, the user's
message, and the draft's quoted and unquoted parts. ``prev(n)`` reads the last n replies as one text, except that
``starts_with`` and ``ends_with`` hold only when each of the n does. ``prev.echo`` and ``user.echo`` compare the draft with
those texts, and ``replies`` reads the chat, not a text. Text appears only as a function argument, and its macros are expanded
after parsing, so a name with quotes in it cannot change the script.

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
    "MAX_READS",
    "MAX_SOURCE_CHARS",
    "REGEX_DEADLINE_SECONDS",
    "ConditionError",
    "ConditionInputs",
    "ConditionResult",
    "condition_report",
    "condition_vocabulary",
    "evaluate",
    "validate",
]

MAX_SOURCE_CHARS = 500
# Metric reads and function calls one script may make.
MAX_READS = 32
# The matching time every regex of one evaluation shares.
REGEX_DEADLINE_SECONDS = 0.05
# The most replies prev(n) reads.
MAX_PREVIOUS = 20

_SCOPES = ("prev", "user", "dialogue", "narration")
# The one prefix that takes a count of replies: prev(3).
_PREVIOUS = "prev"
# Metric name -> its value on a text; ``max_repeat`` also names its word, so _Scope.metric computes it.
_METRIC_VALUES: Mapping[str, Callable[[str], int]] = {
    "words": count_words,
    "chars": lambda text: len(text.strip()),
    "paragraphs": lambda text: len(split_paragraphs(text)),
    "sentences": lambda text: len(split_sentences(text)),
    "longest_paragraph": lambda text: max((count_words(p) for p in split_paragraphs(text)), default=0),
}
_METRICS = (*_METRIC_VALUES, "max_repeat")
# The longest run of words the draft shares with the text its prefix names; only these prefixes name another text.
_ECHO = "echo"
_ECHO_SCOPES = ("prev", "user")
# The chat's replies before this one; it reads no text, so it takes no prefix.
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
    """What a condition reads: the draft, the previous replies newest first (none before the first), the user's message, and how
    many replies precede the draft on its branch (the greeting included)."""

    draft: str
    previous: Sequence[str] = ()
    user: str = ""
    replies: int = 0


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
        if node.id in _FUNCTIONS:
            raise ConditionError(f'{node.id} is a function; call it, as in {node.id}("...").')
        if node.id in _SCOPES:
            raise ConditionError(f"{node.id} needs a metric, as in {node.id}.words.")
        if node.id == _ECHO:
            raise ConditionError(_ECHO_PREFIX)
        if node.id not in (*_METRICS, _REPLIES):
            raise ConditionError(f"Unknown name {node.id!r}. Metrics: {', '.join((*_METRICS, _REPLIES))}.")
        reads.append(node)
        return None
    if isinstance(node, ast.Attribute):
        scope = prefix[0] if (prefix := _prefix(node.value)) else ""
        if not scope:
            raise ConditionError(f"{_segment(src, node)!r}: only {', '.join(_SCOPES)} have metrics.")
        if node.attr in _FUNCTIONS:
            raise ConditionError(f'{node.attr} is a function; call it, as in {_segment(src, node.value)}.{node.attr}("...").')
        if node.attr == _REPLIES:
            raise ConditionError(f"replies counts the chat's replies; write it without {scope}.")
        if node.attr == _ECHO:
            if scope not in _ECHO_SCOPES:
                raise ConditionError(_ECHO_PREFIX)
        elif node.attr not in _METRICS:
            metrics = (*_METRICS, _ECHO) if scope in _ECHO_SCOPES else _METRICS
            raise ConditionError(f"{_segment(src, node.value)} has no metric {node.attr!r}. Metrics: {', '.join(metrics)}.")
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


_ECHO_PREFIX = "echo compares the reply with another text: write prev.echo or user.echo."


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
    if isinstance(func, ast.Name) and func.id in _FUNCTIONS:
        return func.id
    if isinstance(func, ast.Attribute) and func.attr in _FUNCTIONS and _prefix(func.value):
        return func.attr
    if _prefix(node):
        raise ConditionError(f"{_segment(src, node)} needs a metric, as in {_segment(src, node)}.words.")
    raise ConditionError(f"Unknown function {_segment(src, func)!r}. Functions: {', '.join(_FUNCTIONS)}.")


def _prefix(node: ast.AST) -> tuple[str, int] | None:
    """The text a prefix names and, for prev, how many replies it reads; None when *node* is no prefix.

    :class:`ConditionError` for a count anywhere but prev, or one that is not a whole number from 1 to MAX_PREVIOUS.
    """
    if isinstance(node, ast.Name) and node.id in _SCOPES:
        return node.id, 1
    if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in _SCOPES):
        return None
    if node.func.id != _PREVIOUS:
        raise ConditionError(f"Only prev takes a number of replies, as in prev(3).words; {node.func.id} is one text.")
    count = node.args[0] if len(node.args) == 1 and not node.keywords else None
    if not (isinstance(count, ast.Constant) and type(count.value) is int and 1 <= count.value <= MAX_PREVIOUS):
        raise ConditionError(f"prev() takes how many replies to read, 1 to {MAX_PREVIOUS}, as in prev(3).words.")
    return _PREVIOUS, count.value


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
    if len(src) > MAX_SOURCE_CHARS:
        raise ConditionError(f"A condition is at most {MAX_SOURCE_CHARS} characters; this one is {len(src)}.")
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
    _check(tree, src.strip(), reads)
    if len(reads) > MAX_READS:
        raise ConditionError(f"A condition reads at most {MAX_READS} metrics and functions; this one reads {len(reads)}.")
    if not reads:
        raise ConditionError("The condition reads nothing, so it never changes: use a metric or function, as in words > 240.")
    _check_truth(tree, src.strip())
    return tree


def condition_vocabulary() -> dict[str, Any]:
    """The names a condition may use, for an editor's autocomplete: the metrics each prefix takes (``""`` is none)."""
    metrics = {"": [*_METRICS, _REPLIES]}
    for scope in _SCOPES:
        metrics[scope] = [*_METRICS, _ECHO] if scope in _ECHO_SCOPES else list(_METRICS)
    return {"scopes": list(_SCOPES), "metrics": metrics, "functions": list(_FUNCTIONS)}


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
    """One text's metrics and functions. A prev(n) scope also keeps its *replies*, oldest first, and the *size* it asked for."""

    def __init__(self, text: str, run: _Run, replies: Sequence[str] | None = None, size: int = 0) -> None:
        self.text = text
        self._run = run
        self._metrics: dict[str, tuple[float, str]] = {}
        self._replies = replies
        self._size = size

    @cached_property
    def folded(self) -> str:
        return _fold(self.text)

    @cached_property
    def tokens(self) -> list[str]:
        """The text's words as ``words`` counts them, case and punctuation dropped; ``""`` parts replies, so no echo spans two."""
        if self._replies is None:
            return _tokens(self.text)
        tokens: list[str] = []
        for reply in self._replies:
            tokens.extend(("", *_tokens(reply)) if tokens else _tokens(reply))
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
        if self._replies is None:
            return _at_edge(self.folded, name, args)
        # Each of the n replies must start or end so: a streak, which does not hold before there are n.
        return len(self._replies) == self._size and all(_at_edge(_fold(reply), name, args) for reply in self._replies)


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
    scopes: dict[str, _Scope] = field(default_factory=dict)
    _names: frozenset[str] | None = None

    def scope(self, name: str, size: int = 1) -> _Scope:
        key = f"{name}({size})" if name == _PREVIOUS else name
        if key not in self.scopes:
            draft = self.inputs.draft
            if name in ("dialogue", "narration"):
                mask = narration_mask(draft)
                for part in ("dialogue", "narration"):
                    self.scopes[part] = _Scope(_part(draft, mask, keep=part == "narration"), self)
            elif name == _PREVIOUS:
                replies = [reply.strip() for reply in reversed(self.inputs.previous[:size])]
                self.scopes[key] = _Scope("\n\n".join(replies), self, replies, size)
            else:
                self.scopes[key] = _Scope({"draft": draft, "user": self.inputs.user}[name], self)
        return self.scopes[key]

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
            if node.id == _REPLIES:
                return self._read(node, (self.inputs.replies, str(self.inputs.replies)))
            return self._read(node, self.scope("draft").metric(node.id))
        if isinstance(node, ast.Attribute):
            prefix = _prefix(node.value)
            assert prefix is not None
            if node.attr == _ECHO:
                return self._read(node, self.scope("draft").echo(self.scope(*prefix)))
            return self._read(node, self.scope(*prefix).metric(node.attr))
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                prefix = _prefix(node.func.value)
                assert prefix is not None
                scope, name = self.scope(*prefix), node.func.attr
            else:
                assert isinstance(node.func, ast.Name)
                scope, name = self.scope("draft"), node.func.id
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


def condition_report(src: str, result: ConditionResult) -> str:
    """What ``{{condition}}`` stands for: the script, then the values it read, as ``words > 240 (words = 312)``."""
    script = " ".join(src.split())
    if not script:
        return ""
    if not result.values:
        return script
    return f"{script} ({', '.join(f'{label} = {shown}' for label, shown in result.values)})"
