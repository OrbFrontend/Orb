"""Decode Spark-TTS semantic tokens into PCM audio."""

from __future__ import annotations

from collections.abc import Sequence
from typing import TYPE_CHECKING

from .. import onnx_runtime
from . import catalog, silence
from .tokens import SEMANTIC_COUNT, validate_speaker_tokens

if TYPE_CHECKING:
    from numpy.typing import ArrayLike

SAMPLE_RATE = 16000


@onnx_runtime.using
def decode(semantic: Sequence[int], speaker_tokens: Sequence[int], *, trim: bool = True) -> bytes:
    """Decode semantic and speaker tokens to 16-bit mono PCM."""
    import numpy as np  # noqa: PLC0415 -- deferred; numpy arrives with onnxruntime

    if not semantic:
        raise ValueError("Spark-TTS produced no audio tokens for this line.")
    speaker = validate_speaker_tokens(list(speaker_tokens))
    indices = np.asarray(semantic, dtype=np.int64)
    if indices.min() < 0 or indices.max() >= SEMANTIC_COUNT:  # a caller that skipped the range filter
        raise ValueError("semantic token indices are outside the codebook")
    session = onnx_runtime.load(catalog.decoder_path())
    audio = session.run(
        ["audio"],
        {
            "semantic_tokens": indices[None, :],
            # The decoder expects speaker tokens with an extra axis.
            "global_tokens": np.asarray(speaker, dtype=np.int64)[None, None, :],
        },
    )[0]
    waveform = np.asarray(audio).reshape(-1)
    if trim:
        # Cut the dead air but keep the release, then end on a short silence so
        # the line does not stop dead on its last audible sample.
        waveform = silence.pad_tail(silence.trim_silence_edges(waveform))
    return to_pcm16(waveform)


def to_pcm16(audio: ArrayLike) -> bytes:
    """Encode a float waveform as 16-bit little-endian PCM."""
    import numpy as np  # noqa: PLC0415 -- deferred; numpy arrives with onnxruntime

    samples = np.nan_to_num(np.asarray(audio, dtype=np.float32).reshape(-1), copy=False)
    if samples.size == 0:
        return b""
    peak = float(np.max(np.abs(samples)))
    if peak > 1.0:
        samples = samples / peak
    return (np.clip(samples, -1.0, 1.0) * 32767.0).astype("<i2").tobytes()


__all__ = ["SAMPLE_RATE", "decode", "to_pcm16"]
