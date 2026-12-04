"""WAV decoding / encoding helpers (no ffmpeg needed)."""

from __future__ import annotations

import io
import wave
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

TARGET_RATE = 16_000
MAX_SECONDS = 30


class AudioError(ValueError):
    pass


def decode_wav(data: bytes) -> "np.ndarray":
    """PCM16 WAV (mono or stereo, any rate) -> float32 mono 16 kHz in [-1, 1]."""
    import numpy as np  # imported lazily so the core starts even if native libraries fail

    try:
        with wave.open(io.BytesIO(data), "rb") as wav:
            channels, width, rate, frames = wav.getnchannels(), wav.getsampwidth(), wav.getframerate(), wav.getnframes()
            if channels not in (1, 2) or not 8000 <= rate <= 192000:
                raise AudioError("unsupported channels or sample rate")
            if width != 2:
                raise AudioError("only 16-bit PCM WAV is supported")
            if frames > rate * MAX_SECONDS:
                raise AudioError(f"audio longer than {MAX_SECONDS} s")
            raw = wav.readframes(frames)
            if len(raw) != frames * channels * width:
                raise AudioError("truncated WAV")
    except (wave.Error, EOFError) as exc:
        raise AudioError(f"invalid WAV: {exc}") from exc
    samples = np.frombuffer(raw, dtype="<i2").astype(np.float32) / 32768.0
    if channels > 1:
        samples = samples.reshape(-1, channels).mean(axis=1)
    if rate != TARGET_RATE and len(samples):
        duration = len(samples) / rate
        new_len = int(round(duration * TARGET_RATE))
        samples = np.interp(np.linspace(0, len(samples) - 1, new_len), np.arange(len(samples)), samples)
    return samples.astype(np.float32)


def encode_wav(samples_int16: bytes, rate: int, channels: int = 1) -> bytes:
    buf = io.BytesIO()
    with wave.open(buf, "wb") as wav:
        wav.setnchannels(channels)
        wav.setsampwidth(2)
        wav.setframerate(rate)
        wav.writeframes(samples_int16)
    return buf.getvalue()
