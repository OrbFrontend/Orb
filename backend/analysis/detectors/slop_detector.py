"""Detect overused phrases against the configured phrase bank."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, NamedTuple

from ..text.lexical import TOKEN_RE, ngrams, tokenize
from ..text.roleplay_segmentation import split_segment_sentences

if TYPE_CHECKING:
    from ...database.models import PhraseGroup

_N = 3
_EXACT_MATCH_MAX_LEN = 3
_DEFAULT_THRESHOLD = 0.4
_WINDOW_PADDING = 2


@dataclass(slots=True)
class ClicheHit:
    phrase: str
    score: float
    # The matched group's own edit instruction; "" for the default banned-phrase rule.
    instruction: str = ""


@dataclass(slots=True)
class FlaggedSentence:
    sentence: str
    cliches: list[ClicheHit] = field(default_factory=list)


@dataclass(slots=True)
class DetectionResult:
    flagged_sentences: list[FlaggedSentence]
    unique_cliches: list[str]
    total_sentences: int
    flagged_count: int


def _gram_set(tokens: list[str], n: int) -> set[tuple[str, ...]]:
    """Distinct n-grams of tokens, for set-containment scoring."""
    return set(ngrams(tokens, n))


def _containment(phrase_grams: set, window_grams: set) -> float:
    """Fraction of the phrase's n-grams that appear in the window."""
    if not phrase_grams:
        return 0.0
    return len(phrase_grams & window_grams) / len(phrase_grams)


_split_sentences = split_segment_sentences


def _group_kind(group: PhraseGroup) -> str:
    """Return 'regex' or 'literal' for a phrase-bank group of either shape."""
    if isinstance(group, dict):
        return "regex" if group.get("kind") == "regex" else "literal"
    return "literal"


def _group_variants(group: PhraseGroup) -> list[str]:
    """Literal variants for a group (empty for regex groups)."""
    if isinstance(group, dict):
        return [v for v in (group.get("variants") or []) if isinstance(v, str)]
    return [v for v in group if isinstance(v, str)]


def _group_pattern(group: PhraseGroup) -> str:
    """Regex pattern string for a group ('' when not a regex group)."""
    if isinstance(group, dict):
        pat = group.get("pattern")
        return pat if isinstance(pat, str) else ""
    return ""


def _group_instruction(group: PhraseGroup) -> str:
    """The group's own edit instruction ('' when it has none)."""
    if isinstance(group, dict):
        instruction = group.get("instruction")
        return instruction.strip() if isinstance(instruction, str) else ""
    return ""


def _group_min_occurrences(group: PhraseGroup) -> int:
    """How many matches of the group one text holds before they count as slop (1 when unset)."""
    value = group.get("min_occurrences") if isinstance(group, dict) else None
    return value if type(value) is int and value > 1 else 1


class _Group(NamedTuple):
    """A compiled phrase-bank group: a regex, or its literal variants."""

    payload: re.Pattern | list[str]
    instruction: str
    min_occurrences: int


def _compile_phrase_bank(phrase_bank: list[PhraseGroup]) -> list[_Group]:
    """Normalize and compile phrase-bank groups, dropping empty ones and regexes that do not compile."""
    compiled: list[_Group] = []
    for group in phrase_bank:
        payload: re.Pattern | list[str]
        if _group_kind(group) == "regex":
            try:
                payload = re.compile(_group_pattern(group).strip(), re.IGNORECASE)
            except re.error:
                continue
            if not payload.pattern:
                continue
        else:
            payload = _group_variants(group)
            if not payload:
                continue
        compiled.append(_Group(payload, _group_instruction(group), _group_min_occurrences(group)))
    return compiled


def _find_all(haystack: str, needle: str) -> list[int]:
    """Every non-overlapping start of *needle* in *haystack*."""
    starts: list[int] = []
    at = haystack.find(needle) if needle else -1
    while at >= 0:
        starts.append(at)
        at = haystack.find(needle, at + len(needle))
    return starts


def _distinct_spans(spans: list[tuple[int, int]]) -> int:
    """How many of the inclusive token *spans* do not overlap an earlier kept one, so nested variants count once."""
    kept, end = 0, -1
    for first, last in sorted(spans):
        if first > end:
            kept += 1
            end = last
    return kept


def _token_text(sentence: str, spans: list[tuple[int, int]] | None, first: int, last: int, fallback: str) -> str:
    """The sentence's own text from token *first* through token *last*; *fallback* when the tokens cannot be located."""
    if spans is None or not 0 <= first <= last < len(spans):
        return fallback
    return sentence[spans[first][0] : spans[last][1]]


class _Sentence(NamedTuple):
    text: str
    lower: str
    tokens: list[str]
    # The tokens joined by single spaces, for comma-insensitive short matches.
    normalised: str
    # Where each token sits in the text, so a literal hit reports the draft's own words; None when they cannot be located.
    spans: list[tuple[int, int]] | None


# A literal variant's match: its score, its inclusive token span (None for a variant with no words), and the draft's text.
_Match = tuple[float, tuple[int, int] | None, str]


def _variant_matches(variant: str, sent: _Sentence, threshold: float) -> list[_Match]:
    """Every match of one literal variant in a sentence; a long, fuzzily matched variant yields at most its best window."""
    var_tokens = tokenize(variant)

    if not var_tokens:
        needle = variant.strip().lower()
        same_length = len(sent.lower) == len(sent.text)
        return [
            (1.0, None, sent.text[at : at + len(needle)] if same_length else variant) for at in _find_all(sent.lower, needle)
        ]

    if len(var_tokens) <= _EXACT_MATCH_MAX_LEN:
        # Whole words in order, punctuation between them ignored: "he said" is not in "she said", nor void in avoid.
        width = len(var_tokens) - 1
        firsts = [sent.normalised.count(" ", 0, at) for at in _find_all(f" {sent.normalised} ", f" {' '.join(var_tokens)} ")]
        return [(1.0, (f, f + width), _token_text(sent.text, sent.spans, f, f + width, variant)) for f in firsts]

    var_grams = _gram_set(var_tokens, _N)
    window_len = min(len(var_tokens) + _WINDOW_PADDING, len(sent.tokens))
    best: _Match | None = None
    for start in range(len(sent.tokens) - window_len + 1):
        window = sent.tokens[start : start + window_len]
        score = _containment(var_grams, _gram_set(window, _N))
        if score >= threshold and (best is None or score > best[0]):
            # From the first matching n-gram to the end of the last, not the padded window.
            starts = [i for i in range(len(window) - _N + 1) if tuple(window[i : i + _N]) in var_grams]
            first, last = start + starts[0], start + starts[-1] + _N - 1
            best = (score, (first, last), _token_text(sent.text, sent.spans, first, last, variant))
    return [best] if best else []


def _match_group(group: _Group, sent: _Sentence, threshold: float) -> tuple[int, ClicheHit] | None:
    """How many times *group* occurs in the sentence, all its variants together, and its best hit; None when absent."""
    if isinstance(group.payload, re.Pattern):
        found = [text for m in group.payload.finditer(sent.text) if (text := m.group(0).strip())]
        return (len(found), ClicheHit(found[0], 1.0, group.instruction)) if found else None

    matches = [match for variant in group.payload for match in _variant_matches(variant, sent, threshold)]
    if not matches:
        return None
    score, _span, phrase = max(matches, key=lambda match: match[0])
    count = _distinct_spans([span for _, span, _ in matches if span]) + sum(1 for _, span, _ in matches if span is None)
    return count, ClicheHit(phrase, round(score, 4), group.instruction)


def _rank_hits(hits: list[ClicheHit]) -> list[ClicheHit]:
    # A hit from a group with its own edit instruction outranks any overlapping hit, so every match of the group reports it.
    hits.sort(key=lambda h: (bool(h.instruction), h.score), reverse=True)
    return _deduplicate_hits(hits)


def _hit_tokens(phrase: str) -> set[str]:
    return set(tokenize(phrase)) or {phrase.strip().lower()}


def _deduplicate_hits(hits: list[ClicheHit]) -> list[ClicheHit]:
    """Drop lower-scored hits that substantially overlap a better hit."""
    if len(hits) <= 1:
        return hits
    kept: list[ClicheHit] = []
    for hit in hits:
        hit_toks = _hit_tokens(hit.phrase)
        dominated = any(
            len(hit_toks & (better_toks := _hit_tokens(better.phrase))) / len(hit_toks | better_toks) >= 0.5 for better in kept
        )
        if not dominated:
            kept.append(hit)
    return kept


def detect_cliches(
    text: str, phrase_bank: list[PhraseGroup], threshold: float = _DEFAULT_THRESHOLD, *, count_occurrences: bool = True
) -> DetectionResult:
    """Flag the sentences of *text* that use phrase-bank groups.

    A group with ``min_occurrences`` N is slop only from its Nth match in the text, all its variants counted together: the
    sentence that brings the count to N is flagged, and every later one that matches, so the earlier uses stand. Without
    *count_occurrences* every match is flagged, for callers asking whether the bank covers a phrase at all.
    """
    sentences = _split_sentences(text)
    compiled_groups = _compile_phrase_bank(phrase_bank)
    seen = [0] * len(compiled_groups)
    flagged: list[FlaggedSentence] = []
    all_phrases: set[str] = set()

    for sentence in sentences:
        tokens = tokenize(sentence)
        token_spans = [m.span() for m in TOKEN_RE.finditer(sentence)]
        sent = _Sentence(
            sentence, sentence.lower(), tokens, " ".join(tokens), token_spans if len(token_spans) == len(tokens) else None
        )
        hits: list[ClicheHit] = []
        for index, group in enumerate(compiled_groups):
            matched = _match_group(group, sent, threshold)
            if matched is None:
                continue
            seen[index] += matched[0]
            if not count_occurrences or seen[index] >= group.min_occurrences:
                hits.append(matched[1])
        hits = _rank_hits(hits)
        if hits:
            flagged.append(FlaggedSentence(sentence=sentence, cliches=hits))
            all_phrases.update(h.phrase for h in hits)

    return DetectionResult(
        flagged_sentences=flagged,
        unique_cliches=sorted(all_phrases),
        total_sentences=len(sentences),
        flagged_count=len(flagged),
    )


# Ordinary prose with no stock phrasing, in the shapes replies take: narration, dialogue, first and second person.
_PLAIN_PROSE = (
    "She set her cup down and looked out at the rain. "
    '"We leave at dawn," he said quietly. '
    "The market was unusually quiet for a Tuesday. "
    "I counted the coins twice before paying. "
    "You hear the door open slowly behind you. "
    "Mara folded the map and tucked it into her coat. "
    '"Is the bridge still out?" '
    "The dog trotted ahead, nose low to the ground. "
    "Nobody answered his second knock. "
    "They ate bread and cheese by the fire. "
    "The letter in her hand was dated three weeks ago. "
    "He laughed briefly and shook his head."
)
# The most of that prose a phrase-bank regex may catch before it counts as too broad to use.
_BROAD_SHARE = 0.25


def regex_breadth_problem(pattern: str) -> str | None:
    """Why a compiling phrase-bank regex would catch ordinary prose rather than a phrase, or None when it would not."""
    if re.compile(pattern, re.IGNORECASE).search("") is not None:
        return "it matches empty text, so it can match anywhere"
    result = detect_cliches(_PLAIN_PROSE, [{"kind": "regex", "pattern": pattern}])
    if result.flagged_count > result.total_sentences * _BROAD_SHARE:
        return f"it matches {result.flagged_count} of {result.total_sentences} sentences of ordinary prose"
    return None
