"""User settings persisted as JSON and validated with pydantic."""

from __future__ import annotations

import json
import threading
from pathlib import Path
from typing import Any, Literal

from pydantic import BaseModel, Field, ValidationError, field_validator

ProviderId = Literal["groq", "ollama", "openai_compat"]


class GroqSettings(BaseModel):
    base_url: str = "https://api.groq.com/openai/v1"
    model: str = "llama-3.3-70b-versatile"


class OllamaSettings(BaseModel):
    base_url: str = "http://127.0.0.1:11434"
    model: str = ""


class OpenAICompatSettings(BaseModel):
    name: str = "OpenAI-compatible"
    base_url: str = ""
    model: str = ""


class ProvidersSettings(BaseModel):
    groq: GroqSettings = GroqSettings()
    ollama: OllamaSettings = OllamaSettings()
    openai_compat: OpenAICompatSettings = OpenAICompatSettings()


class AssistantSettings(BaseModel):
    temperature: float = Field(0.6, ge=0.0, le=2.0)
    max_context_messages: int = Field(30, ge=2, le=200)
    max_output_tokens: int = Field(2048, ge=64, le=32768)
    extra_instructions: str = Field("", max_length=4000)
    address_user_as: str = Field("", max_length=80)


class VoiceSettings(BaseModel):
    # Microphone access is off until the user explicitly enables voice.
    enabled: bool = False
    wake_word: bool = True
    noise_reduction: bool = True
    neural_wake_threshold: float = Field(0.25, ge=0.1, le=0.9)
    stt_model: Literal["tiny", "base", "small", "medium"] = "small"
    stt_language: Literal["auto", "ru", "en"] = "auto"
    tts_engine: Literal["system", "piper", "off"] = "system"
    piper_voice_ru: str = "ru_RU-dmitri-medium"
    piper_voice_en: str = "en_GB-alan-medium"
    system_voice_ru: str = ""
    system_voice_en: str = ""
    rate: float = Field(1.0, ge=0.5, le=2.0)
    volume: float = Field(1.0, ge=0.1, le=1.5)
    input_device: str = ""
    output_device: str = ""
    sensitivity: float = Field(0.5, ge=0.0, le=1.0)
    barge_in: bool = True
    follow_up_seconds: int = Field(8, ge=0, le=60)
    model_source: Literal["huggingface", "hf-mirror"] = "huggingface"


class UiSettings(BaseModel):
    opacity: float = Field(0.92, ge=0.4, le=1.0)
    # Appearance from the "Interface" page (colours, fonts, sizes); free-form but size-limited.
    theme: dict[str, Any] = Field(default_factory=dict)
    power_saver: bool = False
    animations: bool = True
    minimize_to_tray: bool = True
    notifications: bool = True
    floating_orb: bool = True

    @field_validator("theme")
    @classmethod
    def _small_theme(cls, value: dict[str, Any]) -> dict[str, Any]:
        if len(json.dumps(value)) > 8000:
            raise ValueError("theme is too large")
        return value


class VisionSettings(BaseModel):
    # "active" = the provider selected for chat; the model must understand images.
    provider: Literal["active", "groq", "ollama", "openai_compat"] = "active"
    model: str = Field("", max_length=200)


class MemorySettings(BaseModel):
    enabled: bool = True
    # Let the model save facts on its own when the user shares something lasting.
    auto_save: bool = True
    # Ollama embedding model for search by meaning; empty = detect automatically (nomic-embed-text, bge-m3, ...).
    embed_model: str = Field("", max_length=200)


class SmartHomeSettings(BaseModel):
    # Home Assistant address, e.g. http://homeassistant.local:8123 (the token is kept in the secret store).
    url: str = Field("", max_length=300)


class CipherionSettings(BaseModel):
    # 1.0.7: Cypher linked to the Cipherion messenger (cipherion.py).
    remote: bool = True          # commands from the «Cypher · ПК» chat
    notify: bool = True          # new messages in Cipherion
    notify_voice: bool = True    # announce them aloud
    notify_text: bool = False    # also read the text (only messages without end-to-end encryption have it)
    memory_sync: bool = True     # shared AI memory


class Settings(BaseModel):
    language: Literal["auto", "ru", "en"] = "auto"
    active_provider: ProviderId = "groq"
    providers: ProvidersSettings = ProvidersSettings()
    # Permission to send conversation content to cloud (non-local) AI providers.
    cloud_consent: bool = False
    # Automatically switch to another configured provider when the active one fails.
    fallback_enabled: bool = False
    fallback_order: list[ProviderId] = ["ollama", "groq", "openai_compat"]
    assistant: AssistantSettings = AssistantSettings()
    ui: UiSettings = UiSettings()
    voice: VoiceSettings = VoiceSettings()
    vision: VisionSettings = VisionSettings()
    memory: MemorySettings = MemorySettings()
    smarthome: SmartHomeSettings = SmartHomeSettings()
    cipherion: CipherionSettings = CipherionSettings()
    onboarding_done: bool = False
    # Allow JARVIS to execute Windows control tools (volume, apps, windows, files).
    tools_enabled: bool = True

    @field_validator("fallback_order")
    @classmethod
    def _unique(cls, value: list[str]) -> list[str]:
        seen: list[str] = []
        for item in value:
            if item not in seen:
                seen.append(item)
        return seen


def _deep_merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = _deep_merge(out[key], value)
        else:
            out[key] = value
    return out


class SettingsStore:
    def __init__(self, data_dir: Path):
        self._path = data_dir / "settings.json"
        self._lock = threading.Lock()
        self._settings = self._load()

    def _load(self) -> Settings:
        if not self._path.exists():
            return Settings()
        try:
            return Settings.model_validate(json.loads(self._path.read_text("utf-8")))
        except (ValidationError, json.JSONDecodeError):
            # Keep the broken file for inspection and start from defaults.
            self._path.replace(self._path.with_suffix(".json.broken"))
            return Settings()

    def _save(self) -> None:
        tmp = self._path.with_suffix(".json.tmp")
        tmp.write_text(self._settings.model_dump_json(indent=2), "utf-8")
        tmp.replace(self._path)

    def get(self) -> Settings:
        with self._lock:
            return self._settings.model_copy(deep=True)

    def update(self, patch: dict[str, Any]) -> Settings:
        with self._lock:
            merged = _deep_merge(self._settings.model_dump(), patch)
            self._settings = Settings.model_validate(merged)
            self._save()
            return self._settings.model_copy(deep=True)

    def reset(self) -> Settings:
        with self._lock:
            self._settings = Settings()
            if self._path.exists():
                self._path.unlink()
            return self._settings.model_copy(deep=True)
