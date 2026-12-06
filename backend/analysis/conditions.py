"""Fragment conditions: a small, sandboxed Python-syntax expression over a reply's text metrics.

``count("just") > 3 or words > 1.5 * prev.words`` is parsed with :mod:`ast` and walked by its own evaluator; nothing reaches
``eval``. Bare names read the draft; ``prev``, ``user``, ``dialogue`` and ``narration`` read the previous reply, the user's
message, and the draft's quoted and unquoted parts. Text appears only as a function argument, and its macros are expanded
after parsing, so a name with quotes in it cannot change the script.

Every regex the script runs shares one deadline, so a script costs at most ``REGEX_DEADLINE_SECONDS`` of matching. A runtime
error (a timeout, a failed macro expansion, a script that does not validate) is reported, and the condition does not pass.
"""

from __future__ import annotations

import ast
import re
import warnings
from collections import Counter
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from functools import lru_cache
from itertools import groupby
from time import monotonic
from typing import Any

import regex

from ..core.text_segmentation import HARD_LINE_BREAK_RE, PARA_SPLIT, split_paragraphs, split_sentences
from .text.lexical import STOPWORDS, count_words, tokenize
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
# Shared by every regex one evaluation runs.
REGEX_DEADLINE_SECONDS = 0.05

_SCOPES = ("prev", "user", "dialogue", "narration")
_METRICS = ("words", "chars", "paragraphs", "sentences", "longest_paragraph", "max_repeat")
# Read from the draft only, as bare names.
_DRAFT_METRICS = ("dialogue_words", "narration_words", "dialogue_ratio")
# Function name -> (fewest, most) text arguments.
_FUNCTIONS: Mapping[str, tuple[int, int]] = {
    "count": (1, 16),
    "contains": (1, 16),
    "matches": (1, 1),
    "starts_with": (1, 1),
    "ends_with": (1, 1),
}
_COMPARE: Mapping[type[ast.cmpop], Callable[[Any, Any], bool]] = {
    ast.Lt: lambda a, b: a < b,
    ast.LtE: lambda a, b: a <= b,
    ast.Gt: lambda a, b: a > b,
    ast.GtE: lambda a, b: a >= b,
    ast.Eq: lambda a, b: a == b,
    ast.NotEq: lambda a, b: a != b,
}
_ARITHMETIC = (ast.Add, ast.Sub, ast.Mult, ast.Div)
_MACRO = re.compile(r"\{\{(?:(?!\}\}).)*\}\}", re.DOTALL)

Expand = Callable[[str], str]


class ConditionError(ValueError):
    """A script that cannot run, or a run that failed; the message says why."""


@dataclass(frozen=True, slots=True)
class ConditionInputs:
    """The texts a condition reads: the draft, the newest previous reply (``""`` before the first), the user's message."""

    draft: str
    previous: str = ""
    user: str = ""


@dataclass(frozen=True, slots=True)
class ConditionResult:
    """Whether the condition held, every value it read as ``(source, value)`` in evaluation order, and any runtime error."""

    passed: bool
    values: tuple[tuple[str, str], ...] = ()
    error: str = ""


def _names() -> str:
    return ", ".join((*_METRICS, *_DRAFT_METRICS))


def _check(node: ast.AST, src: str, reads: list[ast.AST]) -> None:
    """Raise :class:`ConditionError` for anything outside the language; count metric reads and calls in *reads*."""
    if isinstance(node, ast.Expression):
        return _check(node.body, src, reads)
    if isinstance(node, ast.BoolOp):
        for value in node.values:
            _check(value, src, reads)
        return None
    if isinstance(node, ast.UnaryOp):
        if not isinstance(node.op, ast.Not | ast.USub | ast.UAdd):
            raise ConditionError(f"Unsupported operator in {_segment(src, node)!r}.")
        return _check(node.operand, src, reads)
    if isinstance(node, ast.Compare):
        if not all(type(op) in _COMPARE for op in node.ops):
            raise ConditionError("Comparisons are <, <=, >, >=, == and !=.")
        for operand in (node.left, *node.comparators):
            _check(operand, src, reads)
        return None
    if isinstance(node, ast.BinOp):
        if not isinstance(node.op, _ARITHMETIC):
            raise ConditionError("Arithmetic is +, -, * and /.")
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
        if node.id not in _METRICS and node.id not in _DRAFT_METRICS:
            raise ConditionError(f"Unknown name {node.id!r}. Metrics: {_names()}.")
        reads.append(node)
        return None
    if isinstance(node, ast.Attribute):
        scope = node.value.id if isinstance(node.value, ast.Name) else ""
        if scope not in _SCOPES:
            raise ConditionError(f"{_segment(src, node)!r}: only {', '.join(_SCOPES)} have metrics.")
        if node.attr in _FUNCTIONS:
            raise ConditionError(f'{node.attr} is a function; call it, as in {scope}.{node.attr}("...").')
        if node.attr not in _METRICS:
            raise ConditionError(f"{scope} has no metric {node.attr!r}. Metrics: {', '.join(_METRICS)}.")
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
            # A backslash in plain quotes is a Python escape ("\b" is a backspace), never what a pattern meant.
            if "\\" in _segment(src, arg) and _segment(src, arg)[:1] not in ("r", "R"):
                raise ConditionError(f'Text with a backslash goes in r"...", as in {name}(r"\\bword\\b").')
            if name == "matches":
                _compile_check(arg.value)
        reads.append(node)
        return None
    raise ConditionError(f"Unsupported syntax: {_segment(src, node)}.")


def _function_name(node: ast.Call, src: str) -> str:
    func = node.func
    if isinstance(func, ast.Name) and func.id in _FUNCTIONS:
        return func.id
    if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id in _SCOPES:
        if func.attr in _FUNCTIONS:
            return func.attr
    raise ConditionError(f"Unknown function {_segment(src, func)!r}. Functions: {', '.join(_FUNCTIONS)}.")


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
    return tree


def condition_vocabulary() -> dict[str, list[str]]:
    """The names a condition may use, for an editor's autocomplete."""
    return {
        "scopes": list(_SCOPES),
        "metrics": list(_METRICS),
        "draft_metrics": list(_DRAFT_METRICS),
        "functions": list(_FUNCTIONS),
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
    return text.casefold().replace("’", "'")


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
    """One text's metrics and functions, each computed on first use."""

    def __init__(self, text: str, run: _Run) -> None:
        self.text = text
        self._run = run
        self._cache: dict[str, Any] = {}

    def metric(self, name: str) -> tuple[float, str]:
        """The metric's value and how the report shows it."""
        if name == "max_repeat":
            counts = Counter(token for token in tokenize(self.text) if token not in STOPWORDS and not token.isdigit())
            if not counts:
                return 0, "0"
            word, top = counts.most_common(1)[0]
            return top, f'{top} ("{word}")'
        value: float
        if name == "words":
            value = count_words(self.text)
        elif name == "chars":
            value = len(self.text.strip())
        elif name == "paragraphs":
            value = len(split_paragraphs(self.text))
        elif name == "sentences":
            value = len(split_sentences(self.text))
        elif name == "longest_paragraph":
            value = max((count_words(paragraph) for paragraph in split_paragraphs(self.text)), default=0)
        else:
            raise ConditionError(f"Unknown metric {name!r}.")
        return value, _shown(value)

    def call(self, name: str, args: list[str]) -> float | bool:
        folded = self._cache.get("folded")
        if folded is None:
            folded = self._cache["folded"] = _fold(self.text)
        if name == "count":
            return sum(self._run.count(folded, needle) for needle in args)
        if name == "contains":
            return any(self._run.count(folded, needle) for needle in args)
        if name == "matches":
            return self._run.matches(args[0], self.text)
        if name == "starts_with":
            return bool(_fold(args[0]).strip()) and folded.strip().startswith(_fold(args[0]).strip())
        if name == "ends_with":
            return bool(_fold(args[0]).strip()) and folded.strip().endswith(_fold(args[0]).strip())
        raise ConditionError(f"Unknown function {name!r}.")


def _shown(value: float | bool) -> str:
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, float) and not value.is_integer():
        return f"{value:.3g}" if abs(value) < 1 else f"{round(value, 2):g}"
    return str(int(value))


@dataclass(slots=True)
class _Run:
    """One evaluation: its inputs, its scopes, the values it read, and the regex deadline every call shares."""

    src: str
    inputs: ConditionInputs
    expand: Expand | None
    deadline: float
    values: list[tuple[str, str]] = field(default_factory=list)
    scopes: dict[str, _Scope] = field(default_factory=dict)

    def scope(self, name: str) -> _Scope:
        found = self.scopes.get(name)
        if found is not None:
            return found
        if name == "draft":
            text = self.inputs.draft
        elif name == "prev":
            text = self.inputs.previous
        elif name == "user":
            text = self.inputs.user
        else:
            mask = narration_mask(self.inputs.draft)
            for scope in ("dialogue", "narration"):
                self.scopes[scope] = _Scope(_part(self.inputs.draft, mask, keep=scope == "narration"), self)
            return self.scopes[name]
        found = self.scopes[name] = _Scope(text, self)
        return found

    def record(self, node: ast.AST, shown: str) -> None:
        label = _segment(self.src, node)
        if all(label != seen for seen, _ in self.values):
            self.values.append((label, shown))

    def remaining(self) -> float:
        left = self.deadline - monotonic()
        if left <= 0:
            raise TimeoutError
        return left

    def count(self, folded: str, needle: str) -> int:
        target = _fold(needle)
        if not target:
            return 0
        pattern = regex.escape(target)
        if regex.match(r"\w", target[0]):
            pattern = r"(?<!\w)" + pattern
        if regex.match(r"\w", target[-1]):
            pattern += r"(?!\w)"
        return sum(1 for _ in regex.finditer(pattern, folded, timeout=self.remaining()))

    def matches(self, pattern: str, text: str) -> int:
        return sum(1 for _ in regex.finditer(pattern, text, timeout=self.remaining()))

    def text_arg(self, raw: str, *, pattern: bool) -> str:
        if self.expand is None or "{{" not in raw:
            return raw
        if not pattern:
            return self.expand(raw)
        # Each macro in a pattern stands for its text, escaped: a name cannot change what the pattern means.
        return _MACRO.sub(lambda match: regex.escape(self.expand(match.group(0)) if self.expand else ""), raw)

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
            operand = self.eval(node.operand)
            if isinstance(node.op, ast.Not):
                return not operand
            return -operand if isinstance(node.op, ast.USub) else +operand
        if isinstance(node, ast.Compare):
            left = self.eval(node.left)
            for op, comparator in zip(node.ops, node.comparators, strict=True):
                right = self.eval(comparator)
                if not _COMPARE[type(op)](left, right):
                    return False
                left = right
            return True
        if isinstance(node, ast.BinOp):
            left, right = self.eval(node.left), self.eval(node.right)
            if isinstance(node.op, ast.Add):
                return left + right
            if isinstance(node.op, ast.Sub):
                return left - right
            if isinstance(node.op, ast.Mult):
                return left * right
            # Dividing by zero gives 0: a ratio to an empty text never fires.
            return left / right if right else 0
        if isinstance(node, ast.Constant):
            return node.value
        if isinstance(node, ast.Name):
            return self._read(node, self._draft_metric(node.id))
        if isinstance(node, ast.Attribute):
            assert isinstance(node.value, ast.Name)
            return self._read(node, self.scope(node.value.id).metric(node.attr))
        if isinstance(node, ast.Call):
            if isinstance(node.func, ast.Attribute):
                assert isinstance(node.func.value, ast.Name)
                scope, name = self.scope(node.func.value.id), node.func.attr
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

    def _draft_metric(self, name: str) -> tuple[float, str]:
        if name not in _DRAFT_METRICS:
            return self.scope("draft").metric(name)
        dialogue = count_words(self.scope("dialogue").text)
        if name == "dialogue_words":
            return dialogue, str(dialogue)
        narration = count_words(self.scope("narration").text)
        if name == "narration_words":
            return narration, str(narration)
        ratio = dialogue / (dialogue + narration) if dialogue + narration else 0.0
        return ratio, _shown(ratio)


def evaluate(src: str, inputs: ConditionInputs, *, expand: Expand | None = None) -> ConditionResult:
    """Run condition *src* over *inputs*. *expand* fills the macros in its text arguments.

    A blank script passes. A script that does not validate, a regex that runs past the shared deadline, or a failed macro
    expansion does not pass, and ``error`` says why.
    """
    if not src.strip():
        return ConditionResult(passed=True)
    run = _Run(src.strip(), inputs, expand, monotonic() + REGEX_DEADLINE_SECONDS)
    try:
        passed = bool(run.eval(_parsed(src)))
    except ConditionError as exc:
        return ConditionResult(passed=False, values=tuple(run.values), error=str(exc))
    except TimeoutError:
        error = f"A pattern ran past {int(REGEX_DEADLINE_SECONDS * 1000)} ms."
        return ConditionResult(passed=False, values=tuple(run.values), error=error)
    except Exception as exc:  # A macro expansion or a metric that failed: the condition does not hold.
        return ConditionResult(passed=False, values=tuple(run.values), error=f"{type(exc).__name__}: {exc}")
    return ConditionResult(passed=passed, values=tuple(run.values))


def condition_report(src: str, result: ConditionResult) -> str:
    """What ``{{condition}}`` stands for: the script, then the values it read, as ``words > 240 (words = 312)``."""
    script = " ".join(src.split())
    if not script:
        return ""
    if not result.values:
        return script
    return f"{script} ({', '.join(f'{label} = {shown}' for label, shown in result.values)})"
