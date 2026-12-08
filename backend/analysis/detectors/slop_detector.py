"""Detect overused phrases against the configured phrase bank."""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import TYPE_CHECKING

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


def _compile_phrase_bank(phrase_bank: list[PhraseGroup]) -> list[tuple]:
    """Normalize and compile phrase-bank groups into ``(kind, payload, instruction)``."""
    compiled: list[tuple] = []
    for group in phrase_bank:
        instruction = _group_instruction(group)
        if _group_kind(group) == "regex":
            pattern = _group_pattern(group).strip()
            if not pattern:
                continue
            try:
                compiled.append(("regex", re.compile(pattern, re.IGNORECASE), instruction))
            except re.error:
                continue
        else:
            variants = _group_variants(group)
            if variants:
                compiled.append(("literal", variants, instruction))
    return compiled


def _match_regex_group(rx: re.Pattern, sentence: str, instruction: str) -> ClicheHit | None:
    """Return a regex hit in one sentence, if present."""
    m = rx.search(sentence)
    if not m:
        return None
    matched = m.group(0).strip()
    if not matched:
        return None
    return ClicheHit(phrase=matched, score=1.0, instruction=instruction)


def _token_text(sentence: str, spans: list[tuple[int, int]] | None, first: int, last: int, fallback: str) -> str:
    """The sentence's own text from token *first* through token *last*; *fallback* when the tokens cannot be located."""
    if spans is None or not 0 <= first <= last < len(spans):
        return fallback
    return sentence[spans[first][0] : spans[last][1]]


def _match_sentence(
    sent_tokens: list[str], sent_lower: str, sentence: str, compiled_groups: list[tuple], threshold: float
) -> list[ClicheHit]:
    hits: list[ClicheHit] = []
    # Precompute normalised sentence for comma-insensitive short matches
    sent_normalised = " ".join(sent_tokens)
    # Where each token sits in the sentence, so a literal hit reports the draft's own words rather than the bank's variant.
    token_spans = [m.span() for m in TOKEN_RE.finditer(sentence)]
    spans = token_spans if len(token_spans) == len(sent_tokens) else None

    for kind, payload, instruction in compiled_groups:
        if kind == "regex":
            hit = _match_regex_group(payload, sentence, instruction)
            if hit:
                hits.append(hit)
            continue

        variant_group = payload
        best: ClicheHit | None = None
        best_score = 0.0

        for variant in variant_group:
            var_tokens = tokenize(variant)

            if not var_tokens:
                needle = variant.strip().lower()
                at = sent_lower.find(needle)
                if at >= 0 and 1.0 > best_score:
                    best_score = 1.0
                    same_length = len(sent_lower) == len(sentence)
                    best = ClicheHit(phrase=sentence[at : at + len(needle)] if same_length else variant, score=1.0)
                continue

            if len(var_tokens) <= _EXACT_MATCH_MAX_LEN:
                # Whole words in order, punctuation between them ignored: "he said" is not in "she said", nor void in avoid.
                at = f" {sent_normalised} ".find(f" {' '.join(var_tokens)} ")
                if at >= 0 and 1.0 > best_score:
                    best_score = 1.0
                    first = sent_normalised.count(" ", 0, at)
                    best = ClicheHit(
                        phrase=_token_text(sentence, spans, first, first + len(var_tokens) - 1, variant), score=1.0
                    )
                continue

            var_grams = _gram_set(var_tokens, _N)
            if not var_grams:
                continue

            window_len = min(len(var_tokens) + _WINDOW_PADDING, len(sent_tokens))

            for start in range(len(sent_tokens) - window_len + 1):
                window = sent_tokens[start : start + window_len]
                win_grams = _gram_set(window, _N)
                score = _containment(var_grams, win_grams)

                if score >= threshold and score > best_score:
                    best_score = score
                    # From the first matching n-gram to the end of the last, not the padded window.
                    starts = [i for i in range(len(window) - _N + 1) if tuple(window[i : i + _N]) in var_grams]
                    first, last = start + starts[0], start + starts[-1] + _N - 1
                    best = ClicheHit(phrase=_token_text(sentence, spans, first, last, variant), score=round(score, 4))

        if best:
            best.instruction = instruction
            hits.append(best)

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


def detect_cliches(text: str, phrase_bank: list[PhraseGroup], threshold: float = _DEFAULT_THRESHOLD) -> DetectionResult:
    sentences = _split_sentences(text)
    compiled_groups = _compile_phrase_bank(phrase_bank)
    flagged: list[FlaggedSentence] = []
    all_phrases: set[str] = set()

    for sentence in sentences:
        tokens = tokenize(sentence)
        sent_lower = sentence.lower()
        hits = _match_sentence(tokens, sent_lower, sentence, compiled_groups, threshold)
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
