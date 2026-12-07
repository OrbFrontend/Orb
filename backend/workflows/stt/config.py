"""Global configuration contract for the speech-to-text workflow."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

CONFIG_DEFAULTS: dict[str, Any] = {"language": "", "auto_send": False}

CONFIG_SCHEMA = {
    "type": "object",
    "properties": {
        "language": {"type": "string", "title": "Language code; empty detects it"},
        "auto_send": {"type": "boolean", "title": "Send the message once dictation is transcribed"},
    },
}

_CODE = re.compile(r"[a-z]{2,3}")


def normalize_config(raw: Mapping[str, Any] | None) -> dict:
    """Return the complete configuration shape used by UI and hooks."""
    source = raw if isinstance(raw, Mapping) else {}
    language = source.get("language")
    language = language.strip().lower() if isinstance(language, str) else ""
    return {"language": language if _CODE.fullmatch(language) else "", "auto_send": source.get("auto_send") is True}
