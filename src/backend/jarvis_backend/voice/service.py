"""Voice service: ties settings, model files, recognizer and synthesizer together."""

from __future__ import annotations

from dataclasses import asdict
from functools import partial
from pathlib import Path
from typing import Any

from ..settings import SettingsStore
from .catalog import STT_MODELS, TTS_VOICES, find
from .downloads import DownloadManager
from .pack import VoicePack
from .wake import detect, is_noise
from .worker import VoiceWorker, WorkerCrashed, synth_job, transcribe_job, wake_transcribe_job


class VoiceError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


class VoiceService:
    def __init__(self, data_dir: Path, settings: SettingsStore, recognizer=None, synthesizer=None):
        self.settings = settings
        self.downloads = DownloadManager(data_dir / "models")
        # Injected engines (tests) run in a thread; real ones in a separate process.
        self.recognizer = recognizer
        self.synthesizer = synthesizer
        self.pack = VoicePack(data_dir)
        self.worker = VoiceWorker(use_process=recognizer is None and synthesizer is None, site_path=self.pack.site_path)
        # Microphone/wake jobs must not queue ahead of the first spoken answer.
        # Keep a single synthesis worker so its loaded Piper model is reused.
        self.speech_worker = VoiceWorker(use_process=synthesizer is None, site_path=self.pack.site_path)

    def shutdown(self) -> None:
        self.worker.shutdown()
        self.speech_worker.shutdown()

    def status(self) -> dict[str, Any]:
        voice = self.settings.get().voice
        return {
            "engine_version": "2.0",
            "wake_engine": "sherpa-onnx-acoustic",
            "libraries": {"stt": self._libs_ready(), "tts": self._libs_ready()},
            "pack": self.pack.status(),
            "stt_models": [
                {**asdict(m), "installed": self.downloads.installed(m)} for m in STT_MODELS.values()
            ],
            "tts_voices": [
                {**asdict(v), "installed": self.downloads.installed(v)} for v in TTS_VOICES.values()
            ],
            "downloads": self.downloads.status(),
            "ready": {
                "stt": self.downloads.installed(STT_MODELS[voice.stt_model]),
                "tts_ru": self._voice_ready(voice.piper_voice_ru),
                "tts_en": self._voice_ready(voice.piper_voice_en),
            },
        }

    def _libs_ready(self) -> bool:
        return self.recognizer is not None or self.pack.available()

    def _require_libs(self) -> None:
        if not self._libs_ready():
            raise VoiceError("pack_missing", "Голосовой пакет не загружен", 409)

    def install_pack(self) -> dict[str, Any]:
        progress = self.pack.start()
        return asdict(progress)

    async def on_pack_installed(self) -> None:
        await self.pack.wait()
        # Restart the worker so it picks up the new import path.
        self.shutdown()

    def remove_pack(self) -> None:
        self.shutdown()
        self.pack.remove()

    def _voice_ready(self, voice_id: str) -> bool:
        spec = TTS_VOICES.get(voice_id)
        return bool(spec and self.downloads.installed(spec))

    def download(self, kind: str, model_id: str):
        spec = find(kind, model_id)
        if spec is None:
            raise VoiceError("unknown_model", f"Unknown model {kind}/{model_id}", 404)
        return asdict(self.downloads.start(spec, self.settings.get().voice.model_source))

    def remove(self, kind: str, model_id: str) -> bool:
        spec = find(kind, model_id)
        if spec is None:
            raise VoiceError("unknown_model", f"Unknown model {kind}/{model_id}", 404)
        if kind == "stt":
            # Release the model files before deleting them (Windows locks open files).
            self.worker.shutdown()
        elif kind == "tts":
            self.speech_worker.shutdown()
        return self.downloads.remove(spec)

    async def transcribe(self, wav: bytes, purpose: str) -> dict[str, Any]:
        voice = self.settings.get().voice
        if not voice.enabled:
            raise VoiceError("voice_disabled", "Голосовой режим выключен в настройках", 403)
        self._require_libs()
        spec = STT_MODELS[voice.stt_model]
        if not self.downloads.installed(spec):
            raise VoiceError("model_missing", f"Модель распознавания {spec.id} не загружена", 409)
        language = None if voice.stt_language == "auto" else voice.stt_language
        job = partial(transcribe_job, recognizer=self.recognizer) if self.recognizer else transcribe_job
        try:
            if purpose == "wake" and self.recognizer is None:
                result = await self.worker.run(wake_transcribe_job, str(self.downloads.model_dir(spec)), wav,
                                               language, voice.neural_wake_threshold, voice.noise_reduction)
            else:
                job = partial(job, noise_reduction=voice.noise_reduction)
                result = await self.worker.run(job, str(self.downloads.model_dir(spec)), wav, language, purpose == "wake")
        except ValueError as exc:
            raise VoiceError("bad_audio", str(exc)) from exc
        except WorkerCrashed as exc:
            raise VoiceError("voice_crashed", str(exc), 500) from exc
        except (RuntimeError, ImportError, OSError) as exc:
            raise VoiceError("stt_failed", str(exc), 500) from exc
        text = result["text"]
        noise = not text or is_noise(text)
        wake = detect(text) if not noise else None
        # Acoustic activation is independent of Whisper's output. A name-only
        # utterance may produce no transcript; hallucinations must never become commands.
        woke = bool(result["neural_wake"]) if "neural_wake" in result else bool(wake and wake.woke)
        return {
            **result,
            "noise": bool(noise and not woke),
            "wake": woke,
            "command": (wake.command if wake and wake.woke else text.strip()) if not noise else "",
        }

    async def speak(self, text: str, lang: str | None) -> bytes:
        voice = self.settings.get().voice
        if self.synthesizer is None:
            self._require_libs()
        lang = lang or ("ru" if any("а" <= ch.lower() <= "я" for ch in text) else "en")
        voice_id = voice.piper_voice_ru if lang == "ru" else voice.piper_voice_en
        spec = TTS_VOICES.get(voice_id)
        if spec is None or not self.downloads.installed(spec):
            raise VoiceError("model_missing", f"Голос {voice_id} не загружен", 409)
        job = partial(synth_job, synthesizer=self.synthesizer) if self.synthesizer else synth_job
        try:
            return await self.speech_worker.run(job, str(self.downloads.model_dir(spec)), voice_id, text, voice.rate, voice.volume)
        except ValueError as exc:
            raise VoiceError("nothing_to_say", str(exc)) from exc
        except WorkerCrashed as exc:
            raise VoiceError("voice_crashed", str(exc), 500) from exc
        except (RuntimeError, ImportError, OSError) as exc:
            raise VoiceError("tts_failed", str(exc), 500) from exc
