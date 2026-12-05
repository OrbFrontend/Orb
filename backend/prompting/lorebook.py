"""Select and render effective lorebook entries for prompts."""

from __future__ import annotations

import random
import re
from collections.abc import Callable, Mapping, Sequence
from typing import Any, NamedTuple

from ..core import Macros

LOREBOOK_SCAN_DEPTH = 6
LOREBOOK_HEADING = "**Lorebook**"

# The heading the World-change catalog lists Agent-managed lore under, apart from authored lore, since only it can be rewritten.
# The prompt's lorebook blocks render both layers in one section.
DYNAMIC_SECTION_TITLE = "Dynamic World State"


def is_dynamic(entry: Mapping[str, Any]) -> bool:
    """True when *entry* is an Agent-managed overlay row rather than authored lore."""
    return entry.get("entry_layer") == "dynamic"


def select_effective_entries(entries: Sequence[Mapping[str, Any]]) -> list[Mapping[str, Any]]:
    """Resolve the authored + dynamic pool into the lore actually in effect.

    A disabled or archived row is inert, so disabling an overlay re-exposes the authored entry it was hiding. Returns entries in
    input order (authored and dynamic interleaved as they came); ordering into sections is :func:`render_lorebook_block`'s job.
    Rows without the overlay columns -- a hand-built dict in a test, a pre-migration row -- read as authored, so this is a no-op
    on a World that has never used the feature.
    """
    live = [e for e in entries if bool(e.get("enabled", 1)) and not e.get("archived")]
    hidden: set[int] = set()
    for e in live:
        if is_dynamic(e) and e.get("overlay_action") in ("replace", "suppress"):
            target = e.get("supersedes_entry_id")
            if target is not None:
                hidden.add(int(target))
    return [e for e in live if not (is_dynamic(e) and e.get("overlay_action") == "suppress") and e.get("id") not in hidden]


def build_lorebook_catalog(entries: Sequence[Mapping[str, Any]]) -> str:
    """Render effective non-constant entries grouped by World, with up to three
    non-name keywords. Return empty when none remain.

    Projection removes suppressed/superseded entries; constants use the cached prefix.
    """
    candidates = [e for e in select_effective_entries(entries) if not e.get("constant")]
    if not candidates:
        return ""

    groups: dict[str, list[Mapping[str, Any]]] = {}
    for e in candidates:
        groups.setdefault(e.get("world_name") or "", []).append(e)

    parts = [
        "**Available Lorebook Entries** — activate the ones relevant to the scene via `selected_lorebook_entries`. Possible values are wrapped in square brackets."
    ]
    for world, items in groups.items():
        if world:
            parts.append(f"### {world}")
        for e in items:
            name = e.get("name", "")
            name_fold = name.casefold()
            keywords = [kw for kw in (e.get("keywords", []) or []) if kw.casefold() != name_fold]
            kws = ", ".join(keywords[:3])
            parts.append(f"- [{name}] — {kws}" if kws else f"- [{name}]")
    return "\n".join(parts)


def _any_keyword_hit(keywords: Sequence[str], scan_text: str, lowered: str, *, use_regex: bool, case_insensitive: bool) -> bool:
    """True when any of *keywords* hits *scan_text* (substring, or regex under V3's ``use_regex``)."""
    flags = re.IGNORECASE if case_insensitive else 0
    for kw in keywords:
        if use_regex:
            # `re` caches compiled patterns internally -- no manual cache for a ~55-entry scan. A literal key that happens to be
            # valid regex (`C++`, `(H)`) is *reinterpreted*, which is what a spec-compliant reader does; the except only nets
            # syntactically invalid patterns (`*star`), which degrade to the substring path below.
            try:
                if re.search(kw, scan_text, flags):
                    return True
                continue
            except re.error:
                pass
        if (kw.lower() if case_insensitive else kw) in (lowered if case_insensitive else scan_text):
            return True
    return False


def _entry_hits(entry: Mapping[str, Any], scan_text: str, lowered: str) -> bool:
    """True when *entry*'s keywords (and, for a ``selective`` entry, one secondary key) hit *scan_text*."""
    keywords = entry.get("keywords", [])
    if not keywords or not scan_text:
        return False
    rx = bool(entry.get("use_regex"))
    ci = bool(entry.get("case_insensitive", True))
    if not _any_keyword_hit(keywords, scan_text, lowered, use_regex=rx, case_insensitive=ci):
        return False
    # The importer only sets `selective` when secondary_keys is non-empty (blanket-selective cards would otherwise match
    # nothing), so the emptiness check here is belt-and-braces for hand-edited rows.
    secondary = entry.get("secondary_keys") or []
    return not (
        entry.get("selective")
        and secondary
        and not _any_keyword_hit(secondary, scan_text, lowered, use_regex=rx, case_insensitive=ci)
    )


def _passes_probability(entry: Mapping[str, Any], rng: random.Random | None = None) -> bool:
    """SillyTavern's Trigger %: an activated entry stays in with ``probability`` percent chance (100 always, 0 never)."""
    chance = entry.get("probability")
    return chance is None or chance >= 100 or (rng or random).random() * 100 < chance


def _recent_text(messages: Sequence[Mapping[str, Any]], scan_depth: int) -> str:
    return " ".join(m.get("content") or "" for m in messages[-scan_depth:] if m.get("content"))


def select_keyword_entries(
    messages: Sequence[Mapping[str, Any]], entries: Sequence[Mapping[str, Any]], scan_depth: int = LOREBOOK_SCAN_DEPTH
) -> list[Mapping[str, Any]]:
    """Select lorebook entries by one keyword scan of the ``scan_depth`` most recent messages.

    A pure keyword source: entries are selected when any keyword appears (substring match, or a regex match when the entry sets
    ``use_regex``). A ``selective`` entry additionally requires one of its ``secondary_keys`` to hit. Recursion flags are not
    read. Returns matched entries in input order.
    """
    scan_text = _recent_text(messages, scan_depth)
    lowered = scan_text.lower()
    return [entry for entry in entries if _entry_hits(entry, scan_text, lowered)]


def scan_keyword_entries(
    messages: Sequence[Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]],
    scan_depth: int = LOREBOOK_SCAN_DEPTH,
    *,
    recursive: bool = False,
    sources: Sequence[str] = (),
    entry_text: Callable[[Mapping[str, Any]], str] | None = None,
) -> list[Mapping[str, Any]]:
    """Keyword activation with SillyTavern's recursion rules. Returns matched entries in input order.

    The first step scans recent messages, skipping ``delay_until_recursion`` entries. With *recursive*, each later step scans
    those messages plus the text of every entry activated so far (*sources* -- the constant entries' text -- seed it). A
    ``prevent_recursion`` entry's text is never scanned; an ``exclude_recursion`` entry activates only in the first step.
    ``delay_until_recursion`` is a level: recursion starts at the lowest one, admitting entries at or below it, and when a step
    adds no text the next level gets one more step. *entry_text* gives the text an activated entry contributes (its content by
    default). Each matched entry rolls its ``probability`` once: one that fails is out for the whole scan, adding no text.
    """
    text_of = entry_text or (lambda e: e.get("content") or "")
    chat_text = _recent_text(messages, scan_depth)
    lowered = chat_text.lower()
    remaining = list(entries)
    matched = [e for e in remaining if not e.get("delay_until_recursion") and _entry_hits(e, chat_text, lowered)]
    seen = {id(e) for e in matched}
    step = [e for e in matched if _passes_probability(e)]
    activated = {id(e) for e in step}
    if not recursive:
        return step
    levels = sorted({int(e["delay_until_recursion"]) for e in entries if e.get("delay_until_recursion")})
    level = levels.pop(0) if levels else 0
    buffer = [text for text in sources if text]
    seeded = bool(buffer)  # constant text alone opens a recursion step, as SillyTavern's always-active entries do
    while True:
        added = [text for e in step if not e.get("prevent_recursion") and (text := text_of(e))]
        if not added and not seeded:
            if not levels:
                break
            level = levels.pop(0)
        seeded = False
        buffer += added
        remaining = [e for e in remaining if id(e) not in seen and not e.get("exclude_recursion")]
        # Newlines keep a keyword phrase from matching across the end of one text and the start of the next.
        scan_text = "\n".join([chat_text, *buffer])
        matched = [
            e
            for e in remaining
            if int(e.get("delay_until_recursion") or 0) <= level and _entry_hits(e, scan_text, scan_text.lower())
        ]
        seen.update(id(e) for e in matched)
        step = [e for e in matched if _passes_probability(e)]
        activated.update(id(e) for e in step)
    return [e for e in entries if id(e) in activated]


def _unwrap_catalog_delimiters(text: str) -> str | None:
    """The inside of *text*'s outer ``[...]`` pair, or ``None`` when it has none.

    "Outer pair" is literal: the leading ``[`` must be closed by the *final* ``]``. ``[A] and [B]`` therefore unwraps to nothing
    -- its first bracket closes early, so the string is two delimited names rather than one wrapped one -- while ``[Name [with]
    brackets]`` unwraps to its inner text.
    """
    if len(text) < 2 or not (text.startswith("[") and text.endswith("]")):
        return None
    depth = 0
    for i, ch in enumerate(text):
        if ch == "[":
            depth += 1
        elif ch == "]":
            depth -= 1
            if depth == 0 and i != len(text) - 1:
                return None
    return text[1:-1] if depth == 0 else None


def normalize_director_pick(pick: str) -> str:
    """Normalize one Director lorebook pick."""
    trimmed = (pick or "").strip()
    inner = _unwrap_catalog_delimiters(trimmed)
    return (inner.strip() if inner is not None else trimmed).casefold()


def _fold_name(entry: Mapping[str, Any]) -> str:
    """The match key for an entry's own ``name``."""
    return (entry.get("name", "") or "").strip().casefold()


def _resolve_director_picks(
    picks: Sequence[str], selectable: set[str], known: set[str]
) -> tuple[set[str], list[str], list[str]]:
    """Return matched, delimiter-recovered, and unknown Director picks.

    Two numbers fall out of this and both matter. A pick counted as *recovered* would have activated nothing before delimiter
    stripping, so its rate is the per-model rate of the catalog-delimiter defect and the signal that says whether the prompt
    also needs work. A pick that names nothing at all is either a hallucinated entry or a whole catalog row copied in place of a
    name. Picks naming a *constant* entry are neither: those are excluded from the trailing block on purpose, so they stay
    silent.
    """
    matched: set[str] = set()
    recovered: list[str] = []
    unmatched: list[str] = []
    for pick in picks:
        raw = (pick or "").strip()
        key = normalize_director_pick(raw)
        if key in selectable:
            matched.add(key)
            if key != raw.casefold():
                recovered.append(raw)
        elif key not in known:
            unmatched.append(raw)
    return matched, recovered, unmatched


def director_pick_diagnostics(entries: Sequence[Mapping[str, Any]], picks: Sequence[str]) -> tuple[list[str], list[str]]:
    """Return delimiter-recovered and unknown picks for upper-layer logging."""
    effective = select_effective_entries(entries)
    candidates = [entry for entry in effective if not entry.get("constant")]
    _, recovered, unmatched = _resolve_director_picks(
        picks, {_fold_name(entry) for entry in candidates}, {_fold_name(entry) for entry in effective}
    )
    return recovered, unmatched


class ResolvedEntry(NamedTuple):
    """An entry with its name and content macro-resolved at its own places."""

    entry: Mapping[str, Any]
    name: str
    content: str


def _resolve_at(macros: Macros | None, place: str, text: str) -> str:
    return macros.at(place).resolve_message(text) if macros else text


def _place(entry: Mapping[str, Any]) -> str:
    return f"lore:{entry.get('entry_layer') or 'authored'}:{entry.get('id', '')}"


def _resolved_content(entry: Mapping[str, Any], macros: Macros | None) -> str:
    return _resolve_at(macros, f"{_place(entry)}:content", entry.get("content", ""))


def _prefix_constants(entries: Sequence[Mapping[str, Any]], macros: Macros | None) -> list[Mapping[str, Any]]:
    """Effective constant entries bound for the cached prefix.

    Their ``probability`` rolls once per conversation, seeded at the entry's place, so the prefix stays byte-stable (KV cache)
    and every builder of it agrees; without a seed it rolls fresh.
    """
    seed = macros.seed if macros else ""
    return [
        e
        for e in select_effective_entries(entries)
        if e.get("constant")
        and not e.get("at_depth")
        and _passes_probability(e, random.Random(f"{seed}|{_place(e)}:probability") if seed else None)
    ]


def resolve_entries(entries: Sequence[Mapping[str, Any]], macros: Macros | None) -> list[ResolvedEntry]:
    """Resolve *entries* in the canonical lorebook order: authored before dynamic, then priority DESC, sort_order ASC, id ASC."""
    ordered = sorted(entries, key=lambda e: (is_dynamic(e), -e.get("priority", 100), e.get("sort_order", 0), e.get("id", 0)))
    return [
        ResolvedEntry(e, _resolve_at(macros, f"{_place(e)}:name", e.get("name", "")), _resolved_content(e, macros))
        for e in ordered
    ]


def render_resolved(resolved: Sequence[ResolvedEntry]) -> str:
    """Join resolved entries into a lorebook block, skipping any whose content is blank."""
    return "\n\n".join(f"{r.name}: {r.content}" if r.name else r.content for r in resolved if r.content)


def select_active_entries(
    entries: Sequence[Mapping[str, Any]],
    messages: Sequence[Mapping[str, Any]] | None = None,
    *,
    scan_depth: int = LOREBOOK_SCAN_DEPTH,
    director_selected: Sequence[str] | None = None,
    recursive: bool = False,
    macros: Macros | None = None,
    depth: Sequence[ResolvedEntry] = (),
) -> list[Mapping[str, Any]]:
    """Select effective non-constant entries by Director names or recent keywords.

    An explicit Director selection, including an empty one, replaces keyword activation. Otherwise scan at most scan_depth
    messages, recursing through activated text when *recursive*: constant entries' resolved content seeds the recursion, the
    ``@ Depth`` ones as *depth* rolled it this turn. Preserve input order and exclude constants already carried by the system
    prefix or depth block.
    """
    effective = select_effective_entries(entries)
    candidates = [e for e in effective if not e.get("constant")]
    if director_selected is None:
        sources: list[str] = []
        if recursive:
            constant = [*resolve_entries(_prefix_constants(entries, macros), macros), *depth]
            sources = [r.content for r in constant if not r.entry.get("prevent_recursion")]
        return scan_keyword_entries(
            messages or [],
            candidates,
            scan_depth,
            recursive=recursive,
            sources=sources,
            entry_text=lambda e: _resolved_content(e, macros),
        )

    director_named, _, _ = _resolve_director_picks(
        director_selected, {_fold_name(e) for e in candidates}, {_fold_name(e) for e in effective}
    )
    return [e for e in candidates if _fold_name(e) in director_named]


def render_lorebook_block(entries: Sequence[Mapping[str, Any]], macros: Macros | None = None) -> str:
    """Render already-selected lorebook entries, without a heading: the prompt layout's lore blocks frame them.

    The single rendering point for every activation path. Authored and Agent-managed entries share one list, authored first,
    so the model reads established lore before the state the roleplay has since produced. Within each layer entries are sorted
    by priority DESC, then sort_order ASC, id ASC (the canonical lorebook order, so the block bytes are stable across turns
    regardless of input order -- KV cache); names and content are macro-resolved. Returns ``""`` when nothing renders.
    """
    return render_resolved(resolve_entries(entries, macros))


def headed_lorebook(body: str) -> str:
    """*body* under the Lorebook heading the Director reads; nothing when *body* is empty."""
    return f"{LOREBOOK_HEADING}\n\n{body}" if body else ""


def compute_lorebook_block(
    entries: Sequence[Mapping[str, Any]],
    messages: Sequence[Mapping[str, Any]] | None = None,
    *,
    scan_depth: int = LOREBOOK_SCAN_DEPTH,
    director_selected: Sequence[str] | None = None,
    macros: Macros | None = None,
) -> str:
    """Select entries by the active mode and render them.

    The shared core behind both named entry points below.
    """
    return render_lorebook_block(
        select_active_entries(entries, messages, scan_depth=scan_depth, director_selected=director_selected), macros
    )


def compute_lorebook_injection_block(
    messages: Sequence[Mapping[str, Any]],
    entries: Sequence[Mapping[str, Any]],
    macros: Macros | None = None,
    *,
    recursive: bool = False,
    depth: Sequence[ResolvedEntry] = (),
) -> str:
    """Substring path: build the trailing lorebook block by keyword scanning.

    Entries are included when a keyword matches within the 6 most recent messages or, when *recursive*, the text of entries
    already active (see :func:`scan_keyword_entries`). Constant entries are not rendered here -- they ride the cached system
    prefix (:func:`compute_constant_lorebook_block`) or, with ``at_depth``, the depth block (*depth*, from
    :func:`resolve_depth_entries`). Sorted by priority DESC. Returns ``""`` when nothing matches.
    """
    active = select_active_entries(
        entries, messages, scan_depth=LOREBOOK_SCAN_DEPTH, recursive=recursive, macros=macros, depth=depth
    )
    return render_lorebook_block(active, macros)


def compute_agentic_lorebook_block(
    entries: Sequence[Mapping[str, Any]],
    selected_names: Sequence[str],
    macros: Macros | None = None,
) -> str:
    """Agentic path: build the trailing lorebook block from the Director's selection.

    Includes only entries whose ``name`` matches *selected_names* (case-insensitive, trimmed). Keywords never activate entries
    in this mode; an empty or unmatched selection produces an empty block.
    Constant entries are excluded -- they ride the cached system prefix (:func:`compute_constant_lorebook_block`) or, with
    ``at_depth``, the depth block (:func:`resolve_depth_entries`). Returns ``""`` when nothing matches.
    """
    return compute_lorebook_block(entries, director_selected=selected_names, macros=macros)


def compute_constant_lorebook_block(entries: Sequence[Mapping[str, Any]], macros: Macros | None = None) -> str:
    """Render constant lorebook entries for the prompt prefix."""
    return render_lorebook_block(_prefix_constants(entries, macros), macros)


def resolve_depth_entries(entries: Sequence[Mapping[str, Any]], macros: Macros | None = None) -> list[ResolvedEntry]:
    """Resolve depth-positioned lorebook entries for the prompt tail, once per turn; each rolls its ``probability`` anew."""
    depth_bound = [
        e for e in select_effective_entries(entries) if e.get("constant") and e.get("at_depth") and _passes_probability(e)
    ]
    # Read fresh every turn: random and roll roll anew, a pick stays fixed for its entry.
    fresh = macros._replace(fresh=True) if macros else None
    return resolve_entries(depth_bound, fresh)
