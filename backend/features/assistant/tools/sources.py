"""What one run's tools returned, as the Inspector and the prompts name it."""

from __future__ import annotations

import re
from collections.abc import Mapping, Sequence
from typing import Any

MAX_SOURCES = 12
_ADDRESS = re.compile(r"https?://[^\s<>\"'`]+")
# What may follow an address in a sentence, or end the address itself, as in ``/Mercury_(planet)``.
_TRAILING = ".,;:!?)]}*_"


def addresses(text: str) -> frozenset[str]:
    """The web addresses written out in *text*, each with the punctuation that follows it."""
    return frozenset(_ADDRESS.findall(text))


class Sources:
    """The messages and pages a run's tools returned, by message id or page address, and which of them it read whole or in part
    beyond a search result. *allowed* are the ``addresses`` the user wrote, which may be read without a search."""

    def __init__(self, allowed: frozenset[str] = frozenset()) -> None:
        self._allowed = allowed
        self._known: dict[str, dict[str, Any]] = {}
        self._opened: dict[str, None] = {}

    def add(self, key: int | str, source: Mapping[str, Any], *, opened: bool = False) -> None:
        self._known[str(key)] = dict(source)
        if opened:
            # The last read goes last.
            self._opened.pop(str(key), None)
            self._opened[str(key)] = None

    def may_open(self, url: str) -> bool:
        return url in self._known or any(
            written.startswith(url) and not written[len(url) :].strip(_TRAILING) for written in self._allowed
        )

    def get(self, key: int | str) -> dict[str, Any] | None:
        return self._known.get(str(key))

    def named(self, keys: Sequence[str]) -> list[dict[str, Any]]:
        return [self._known[key] for key in dict.fromkeys(keys) if key in self._known][:MAX_SOURCES]

    def read(self) -> list[dict[str, Any]]:
        """What a text that names no source may rest on: what the run read last, or else what its searches returned."""
        keys = [*(self._opened or self._known)][-MAX_SOURCES:]
        return [{**self._known[key], "cited": False} for key in keys]
