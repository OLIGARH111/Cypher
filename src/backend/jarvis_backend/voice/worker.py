"""Speech jobs executed in a separate process.

Native libraries (CTranslate2, onnxruntime, numpy) can abort the whole process on
hardware/driver problems. Running them in a worker keeps the JARVIS core and the chat
alive; a crashed worker is simply restarted for the next request.
"""

from __future__ import annotations

import asyncio
import importlib.util
import logging
import multiprocessing
import sys
import types
from concurrent.futures import Executor, ProcessPoolExecutor, ThreadPoolExecutor
from concurrent.futures.process import BrokenProcessPool
from pathlib import Path
from typing import Any

log = logging.getLogger("jarvis.voice.worker")

MIN_SECONDS = 0.2

# Per-process singletons (inside the worker, or inside the core when running in thread mode).
_recognizer = None
_synthesizer = None
_wake_detector = None


def _get_recognizer():
    global _recognizer
    if _recognizer is None:
        from .stt import SpeechRecognizer

        _recognizer = SpeechRecognizer()
    return _recognizer


def _get_synthesizer():
    global _synthesizer
    if _synthesizer is None:
        from .tts import Synthesizer

        _synthesizer = Synthesizer()
    return _synthesizer


def prepare_imports(site_path: str | None) -> None:
    """Worker initializer: makes the downloaded voice pack importable."""
    if site_path and site_path not in sys.path:
        sys.path.insert(0, site_path)
        # The pack lives in the user data folder, so caching compiled modules there is safe.
        sys.dont_write_bytecode = False
    # faster-whisper imports PyAV only to decode audio files; JARVIS passes raw samples,
    # so PyAV (28 MB of FFmpeg) is not shipped and a placeholder module satisfies the import.
    if importlib.util.find_spec("av") is None:
        sys.modules.setdefault("av", types.ModuleType("av"))


def transcribe_job(model_dir: str, wav: bytes, language: str | None, fast: bool, recognizer=None, noise_reduction=True) -> dict[str, Any]:
    from .audio import decode_wav

    audio = decode_wav(wav)
    if noise_reduction:
        from .denoise import denoise
        audio = denoise(audio)
    duration = len(audio) / 16000
    if duration < MIN_SECONDS:
        return {"text": "", "language": None, "language_probability": 0.0, "duration": duration}
    result = (recognizer or _get_recognizer()).transcribe(Path(model_dir), audio, language, fast)
    return {"text": result.text, "language": result.language,
            "language_probability": result.language_probability, "duration": result.duration}


def synth_job(voice_dir: str, voice_id: str, text: str, rate: float, volume: float, synthesizer=None) -> bytes:
    return (synthesizer or _get_synthesizer()).synthesize(Path(voice_dir), voice_id, text, rate, volume)




class WorkerCrashed(RuntimeError):
    pass


class VoiceWorker:
    """Runs speech jobs in a child process (default) or in a thread (tests / injected engines)."""

    def __init__(self, use_process: bool = True, site_path=lambda: None):
        self._use_process = use_process
        self._site_path = site_path
        self._executor: Executor | None = None

    def _pool(self) -> Executor:
        if self._executor is None:
            if self._use_process:
                ctx = multiprocessing.get_context("spawn")
                self._executor = ProcessPoolExecutor(
                    max_workers=1, mp_context=ctx, initializer=prepare_imports, initargs=(self._site_path(),)
                )
            else:
                self._executor = ThreadPoolExecutor(max_workers=1, thread_name_prefix="voice")
        return self._executor

    async def run(self, fn, *args):
        loop = asyncio.get_running_loop()
        try:
            return await loop.run_in_executor(self._pool(), fn, *args)
        except BrokenProcessPool as exc:
            log.error("voice worker crashed; it will be restarted on the next request")
            self.shutdown()
            raise WorkerCrashed("голосовой модуль аварийно завершился (сбой нативной библиотеки)") from exc

    def shutdown(self) -> None:
        if self._executor is not None:
            self._executor.shutdown(wait=False, cancel_futures=True)
            self._executor = None


def wake_transcribe_job(model_dir, wav, language, threshold=0.25, noise_reduction=True):
    global _wake_detector
    from .audio import decode_wav
    from .neural_wake import NeuralWake
    audio = decode_wav(wav)
    if _wake_detector is None:
        _wake_detector = NeuralWake()
    # The acoustic detector sees the original signal; attenuation is used only for ASR.
    woke = _wake_detector.detect(audio, threshold, language)
    if not woke:
        return {"text": "", "language": language, "language_probability": 0.0,
                "duration": len(audio)/16000, "neural_wake": False}
    result = transcribe_job(model_dir, wav, language, True, noise_reduction=noise_reduction)
    return {**result, "neural_wake": True}
