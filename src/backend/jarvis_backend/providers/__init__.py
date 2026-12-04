"""AI provider registry."""

from __future__ import annotations

from ..secrets_store import SecretStore
from ..settings import Settings
from .base import ChatMessage, CompletionResult, Provider, ProviderError, ToolCall, is_local_url
from .ollama import OllamaProvider
from .openai_compat import OpenAICompatProvider

PROVIDER_IDS = ("groq", "ollama", "openai_compat")


def build_provider(provider_id: str, settings: Settings, secrets: SecretStore, model: str | None = None) -> Provider:
    providers = settings.providers
    if provider_id == "groq":
        return OpenAICompatProvider(
            "groq", "Groq", providers.groq.base_url, model or providers.groq.model,
            secrets.get("groq_api_key"), key_required=True,
        )
    if provider_id == "ollama":
        return OllamaProvider(providers.ollama.base_url, model or providers.ollama.model)
    if provider_id == "openai_compat":
        cfg = providers.openai_compat
        return OpenAICompatProvider(
            "openai_compat", cfg.name or "OpenAI-compatible", cfg.base_url, model or cfg.model,
            secrets.get("openai_compat_api_key"), key_required=False,
        )
    raise ProviderError("not_configured", f"Неизвестный провайдер: {provider_id}")


__all__ = [
    "PROVIDER_IDS", "ChatMessage", "CompletionResult", "Provider", "ProviderError", "ToolCall",
    "build_provider", "is_local_url", "OllamaProvider", "OpenAICompatProvider",
]
