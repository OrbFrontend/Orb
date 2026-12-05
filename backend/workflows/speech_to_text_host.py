"""Bridge the Speech-to-Text workflow to the built-in Whisper slice."""

from __future__ import annotations

import asyncio
from collections.abc import Mapping

from ..core.settings import Settings
from ..inference.local_models import whisper
from .errors import WorkflowInputError, WorkflowUnavailableError, WorkflowUserFacingError

FEATURE = whisper.FEATURE
SAMPLE_RATE = whisper.SAMPLE_RATE
MAX_SECONDS = whisper.MAX_SECONDS

# Whisper writes "you" over silence with confidence, or loops over noise; its no-speech reading alone tells those from speech.
_NO_SPEECH = 0.6
_IDLE_RELEASE_SECONDS = 300

_lock = asyncio.Lock()
_idle: asyncio.TimerHandle | None = None


def ready(settings: Settings) -> tuple[bool, str]:
    """Whether a clip can be transcribed right now, and why not."""
    raw = settings.get("local_ml_enabled")
    if isinstance(raw, Mapping) and raw.get(FEATURE, True) is False:
        return False, "The speech recognizer is switched off. Turn it on from the Speech-to-Text card."
    return whisper.ready()


def languages() -> list[str]:
    """The language codes the downloaded recognizer knows, or ``[]`` before it is downloaded."""
    ok, _ = whisper.ready()
    return whisper.languages(whisper.files()) if ok else []


def _release_now() -> None:
    global _idle
    _idle = None
    whisper.release(whisper.files())


def _schedule_release() -> None:
    global _idle
    if _idle is not None:
        _idle.cancel()
    _idle = asyncio.get_running_loop().call_later(_IDLE_RELEASE_SECONDS, _release_now)


def _run(pcm16: bytes, language: str) -> whisper.Transcript:
    import numpy as np  # noqa: PLC0415 -- deferred; numpy arrives with onnxruntime

    wav = np.frombuffer(pcm16, dtype="<i2").astype(np.float32) / 32768.0
    return whisper.transcribe(wav, whisper.files(), language=language, no_speech_cutoff=_NO_SPEECH)


async def transcribe(pcm16: bytes, settings: Settings, *, language: str = "") -> str:
    """Transcribe 16 kHz mono 16-bit little-endian PCM of at most ``MAX_SECONDS``; ``""`` when it holds no speech."""
    ok, reason = ready(settings)
    if not ok:
        raise WorkflowUnavailableError(reason)
    if len(pcm16) % 2:
        raise WorkflowInputError("The recording is not 16-bit PCM.")
    if len(pcm16) > 2 * SAMPLE_RATE * MAX_SECONDS:
        raise WorkflowInputError(f"Send at most {MAX_SECONDS} s of audio at a time.")
    if not pcm16:
        return ""
    async with _lock:
        heard = await asyncio.to_thread(_run, pcm16, language)
        _schedule_release()
    if not heard.complete:
        raise WorkflowUserFacingError("Whisper lost its place in this part of the recording.")
    return heard.text


__all__ = ["FEATURE", "MAX_SECONDS", "SAMPLE_RATE", "languages", "ready", "transcribe"]
