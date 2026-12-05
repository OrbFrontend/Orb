"""Query hook: transcribe one recorded chunk, or list the recognizer's languages."""

from __future__ import annotations

import base64
import binascii

from ..toolkit import (
    QueryCtx,
    WorkflowInputError,
    get_workflow_config,
    speech_languages,
    transcribe_speech,
)
from .config import normalize_config

WORKFLOW_ID = "stt"


async def query(ctx: QueryCtx, body: dict) -> dict:
    action = body.get("action") if isinstance(body, dict) else None
    if action == "transcribe":
        return await _transcribe(ctx, body)
    if action == "languages":
        return {"languages": speech_languages()}
    return {"error": f"unknown action: {action!r}"}


async def _transcribe(ctx: QueryCtx, body: dict) -> dict:
    audio = body.get("audio")
    if not isinstance(audio, str):
        raise WorkflowInputError("No audio was sent.")
    try:
        pcm = base64.b64decode(audio, validate=True)
    except (binascii.Error, ValueError) as exc:
        raise WorkflowInputError("The audio is not valid base64.") from exc
    config = normalize_config(await get_workflow_config(WORKFLOW_ID))
    return {"text": await transcribe_speech(pcm, ctx.settings, language=config["language"])}
