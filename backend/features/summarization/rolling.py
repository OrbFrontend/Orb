"""Choose whole exchanges to roll into the recap, leaving room to grow between calls."""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from ...core import ChatMessage
from ...prompting.layout import TOOL_NOTICE
from .summarizer import summary_request


def roll_end(history: Sequence[Mapping[str, Any]], sizes: Sequence[int], *, available: int, recap: int) -> int:
    """Exclusive end in the unsummarized tail, or zero. All sizes are estimated text tokens.

    Aim to keep half the available space verbatim. Keep the last two rows and their exchange even with a huge prompt.
    On first enabling in an old chat, limit each read to a window (or one indivisible exchange).
    """
    total = sum(sizes)
    target = available // 2
    if total <= target:
        return 0
    minimum = min(512, available // 4)
    window = max(1024, available - recap - 256)
    consumed = end = batch_size = 0
    for i in range(1, len(history) - 1):
        consumed += sizes[i - 1]
        prev, following = history[i - 1], history[i]
        if prev["role"] != "assistant":
            continue
        if prev.get("exchange_id") and prev["exchange_id"] == following.get("exchange_id"):
            continue
        if consumed > window and batch_size >= minimum:
            break
        end, batch_size = i, consumed
        if total - consumed <= target:
            break
    # A big card or recent message alone shouldn't trigger rewrites of a few lines on every turn.
    return end if batch_size >= minimum else 0


def rolling_request(*, consolidate: bool, available: int, tool_notice: bool) -> list[ChatMessage]:
    """Usually write only a new paragraph. Occasionally fold the complete recap and new events in one call."""
    continuity = (
        "Keep commitments, motives, relationship changes, and details that pay off later. Track who knows what. "
        "Preserve uncertainty. Distinguish out-of-character directions from events. Do not invent the next beat."
    )
    if consolidate:
        words = min(700, available // 16)
        return summary_request(
            f"Condense the previous recap and new events together in under {words} words. {continuity}",
            tool_notice=tool_notice,
        )
    words = min(220, available // 24)
    prompt = (
        "[OOC: Pause the roleplay. Write only the next paragraph of a chronological story recap, covering the "
        "exchange(s) after the existing recap, or from the beginning if there is none. Do not repeat prior recap text. "
        f"Use names and concrete actions. {continuity} Write plain narrative prose in under {words} words. "
        "No headings, preamble, lists, or commentary.]"
    )
    return [{"role": "user", "content": f"{TOOL_NOTICE}\n\n{prompt}" if tool_notice else prompt}]
