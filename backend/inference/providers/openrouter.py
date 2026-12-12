"""OpenRouter, which routes each model to one of several upstream providers."""

from __future__ import annotations

from .base import Dialect


class OpenRouter(Dialect):
    # Its "No endpoints found that support the provided 'tool_choice' value." is handled by the shared tool_choice recovery.
    name = "openrouter"

    def matches(self, url: str) -> bool:
        return "openrouter.ai" in url.lower()
