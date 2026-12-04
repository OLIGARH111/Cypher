"""Common provider interface and error classification."""

from __future__ import annotations

import abc
import ipaddress
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from urllib.parse import urlparse


class ProviderError(Exception):
    """A provider failure with a stable machine-readable code.

    Codes: not_configured, auth, rate_limit, model_not_found, unavailable, timeout,
    bad_response, consent_required, server_error.
    """

    RETRYABLE = {"unavailable", "timeout", "server_error", "rate_limit"}

    def __init__(self, code: str, message: str, status: int | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status

    @property
    def retryable(self) -> bool:
        return self.code in self.RETRYABLE


@dataclass
class ChatMessage:
    role: str
    content: str

    def as_dict(self) -> dict[str, str]:
        return {"role": self.role, "content": self.content}


@dataclass
class ToolCall:
    """A single tool call returned by the model."""
    id: str
    name: str
    args: dict
    raw_entry: dict  # original API entry, fed back as context

    def tool_message(self, result: str) -> dict:
        return {"role": "tool", "tool_call_id": self.id, "content": result}


@dataclass
class CompletionResult:
    """Result of a non-streaming complete_once() call."""
    content: str
    tool_calls: list[ToolCall]
    finish_reason: str  # "stop" | "tool_calls" | ...
    assistant_message: dict  # assistant turn to add to context

    @property
    def has_tools(self) -> bool:
        return bool(self.tool_calls)


def is_local_url(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    if host in {"localhost", "host.docker.internal"} or host.endswith(".localhost"):
        return True
    try:
        addr = ipaddress.ip_address(host)
    except ValueError:
        return False
    return addr.is_loopback or addr.is_private or addr.is_link_local


def error_from_status(status: int, detail: str) -> ProviderError:
    detail = detail.strip()[:500] or f"HTTP {status}"
    if status in (401, 403):
        return ProviderError("auth", detail, status)
    if status == 404:
        return ProviderError("model_not_found", detail, status)
    if status == 429:
        return ProviderError("rate_limit", detail, status)
    if status >= 500:
        return ProviderError("server_error", detail, status)
    return ProviderError("bad_response", detail, status)


class Provider(abc.ABC):
    id: str
    label: str

    @property
    @abc.abstractmethod
    def is_local(self) -> bool: ...

    @property
    @abc.abstractmethod
    def model(self) -> str: ...

    @abc.abstractmethod
    def configured(self) -> tuple[bool, str | None]:
        """Whether the provider has everything it needs; second item explains what is missing."""

    @abc.abstractmethod
    async def list_models(self) -> list[str]: ...

    @abc.abstractmethod
    def stream_chat(
        self, messages: list[ChatMessage | dict], temperature: float, max_tokens: int
    ) -> AsyncIterator[str]: ...
