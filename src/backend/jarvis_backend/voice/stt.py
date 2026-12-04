"""Speech recognition with faster-whisper (CTranslate2, CPU int8)."""

from __future__ import annotations

import logging
import os
import threading
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING

if TYPE_CHECKING:
    import numpy as np

log = logging.getLogger("jarvis.voice.stt")

# Helps Whisper spell the assistant's name correctly in both languages.
NAME_PROMPT = "Сайфер, Сайф, Cypher."


class SttUnavailable(RuntimeError):
    pass


@dataclass
class Transcript:
    text: str
    language: str
    language_probability: float
    duration: float


class SpeechRecognizer:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._model = None
        self._model_dir: Path | None = None

    @property
    def loaded_model(self) -> str | None:
        return self._model_dir.name if self._model_dir else None

    def _load(self, model_dir: Path):
        if self._model is not None and self._model_dir == model_dir:
            return self._model
        try:
            from faster_whisper import WhisperModel
        except Exception as exc:  # noqa: BLE001 - missing native libraries
            raise SttUnavailable(f"faster-whisper is not available: {exc}") from exc
        threads = max(1, min(8, (os.cpu_count() or 4) - 1))
        log.info("loading whisper model %s (%s threads)", model_dir, threads)
        self._model = WhisperModel(str(model_dir), device="cpu", compute_type="int8", cpu_threads=threads)
        self._model_dir = model_dir
        return self._model

    def unload(self) -> None:
        with self._lock:
            self._model = None
            self._model_dir = None

    def transcribe(self, model_dir: Path, audio: "np.ndarray", language: str | None, fast: bool) -> Transcript:
        with self._lock:
            model = self._load(model_dir)
            if language is None:
                language = self._detect_ru_en(model, audio)
            segments, info = model.transcribe(
                audio,
                language=language,
                # 1.0.9: greedy decoding for commands too — several times faster, the answer starts sooner
                beam_size=1,
                condition_on_previous_text=False,
                initial_prompt=NAME_PROMPT,
                vad_filter=False,
                without_timestamps=True,
            )
            text = " ".join(s.text.strip() for s in segments).strip()
            return Transcript(text, info.language, float(info.language_probability or 0.0), float(info.duration))

    @staticmethod
    def _detect_ru_en(model, audio: "np.ndarray") -> str:
        """Pick Russian or English (the languages JARVIS supports) from Whisper's language scores."""
        try:
            _lang, _prob, all_probs = model.detect_language(audio)
        except Exception:  # noqa: BLE001 - older API or too short audio
            return "ru"
        scores = dict(all_probs or [])
        return "en" if scores.get("en", 0.0) > scores.get("ru", 0.0) else "ru"
