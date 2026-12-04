"""Neural speech synthesis with Piper (ONNX, offline)."""

from __future__ import annotations

import logging
import re
import threading
from pathlib import Path

from .audio import encode_wav

log = logging.getLogger("jarvis.voice.tts")


class TtsUnavailable(RuntimeError):
    pass


def clean_for_speech(text: str) -> str:
    """Removes Markdown and other symbols that should not be read aloud."""
    text = re.sub(r"```.*?```", " ", text, flags=re.S)
    text = re.sub(r"`([^`]*)`", r"\1", text)
    text = re.sub(r"!?\[([^\]]*)\]\([^)]*\)", r"\1", text)
    text = re.sub(r"https?://\S+", " ", text)
    text = re.sub(r"[*_#>|~]+", " ", text)
    return re.sub(r"\s+", " ", text).strip()


class Synthesizer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._voices: dict[Path, object] = {}

    def synthesize(self, voice_dir: Path, voice_id: str, text: str, rate: float, volume: float) -> bytes:
        text = clean_for_speech(text)
        if not text:
            raise ValueError("nothing to say")
        with self._lock:
            voice = self._load(voice_dir, voice_id)
            from piper import SynthesisConfig

            config = SynthesisConfig(length_scale=1.0 / max(0.5, min(rate, 2.0)), volume=max(0.1, min(volume, 1.5)))
            import numpy as np
            sentences = re.split(r'(?<=[.!?…])\s+(?=[A-ZА-ЯЁ0-9«“])', text)
            pieces = []
            rate_hz = None
            for index, sentence in enumerate(sentences):
                chunks = list(voice.synthesize(sentence, syn_config=config))
                for chunk in chunks:
                    if rate_hz is not None and rate_hz != chunk.sample_rate:
                        raise ValueError("inconsistent voice sample rate")
                    rate_hz = chunk.sample_rate
                    pieces.append(chunk.audio_int16_array)
                if chunks and index < len(sentences)-1:
                    pieces.append(np.zeros(int(rate_hz * 0.12), dtype=np.int16))
        if not pieces or rate_hz is None:
            raise ValueError("nothing to say")
        audio = np.concatenate(pieces)
        return encode_wav(audio.astype("<i2").tobytes(), rate_hz)

    def _load(self, voice_dir: Path, voice_id: str):
        model = voice_dir / f"{voice_id}.onnx"
        if model in self._voices:
            return self._voices[model]
        try:
            from piper import PiperVoice
        except Exception as exc:  # noqa: BLE001
            raise TtsUnavailable(f"Piper is not available: {exc}") from exc
        log.info("loading piper voice %s", model)
        voice = PiperVoice.load(model)
        self._voices[model] = voice
        return voice
