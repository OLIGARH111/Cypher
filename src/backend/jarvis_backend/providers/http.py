"""Shared httpx client handling for providers."""

from __future__ import annotations

import json
from collections.abc import Callable

import httpx

from .base import ProviderError, error_from_status

# Tests replace this factory to inject httpx.MockTransport.
TransportFactory = Callable[[], httpx.AsyncBaseTransport | None]
_transport_factory: TransportFactory = lambda: None


def set_transport_factory(factory: TransportFactory) -> None:
    global _transport_factory
    _transport_factory = factory


def make_client(timeout: float = 60.0) -> httpx.AsyncClient:
    return httpx.AsyncClient(
        transport=_transport_factory(),
        timeout=httpx.Timeout(timeout, connect=8.0),
        follow_redirects=False,
    )


def _extract_error(body: bytes) -> str:
    try:
        data = json.loads(body)
    except (ValueError, UnicodeDecodeError):
        return body.decode("utf-8", "replace")
    if isinstance(data, dict):
        err = data.get("error")
        if isinstance(err, dict):
            return str(err.get("message") or err)
        if err:
            return str(err)
        if data.get("message"):
            return str(data["message"])
    return str(data)


async def raise_for_response(response: httpx.Response) -> None:
    if response.status_code < 400:
        return
    body = await response.aread()
    raise error_from_status(response.status_code, _extract_error(body))


def translate_transport_error(exc: Exception, label: str) -> ProviderError:
    if isinstance(exc, ProviderError):
        return exc
    if isinstance(exc, httpx.TimeoutException):
        return ProviderError("timeout", f"{label}: превышено время ожидания ответа")
    if isinstance(exc, (httpx.ConnectError, httpx.RemoteProtocolError, httpx.NetworkError)):
        return ProviderError("unavailable", f"{label}: нет соединения с сервером ({exc.__class__.__name__})")
    if isinstance(exc, httpx.HTTPError):
        return ProviderError("unavailable", f"{label}: ошибка HTTP ({exc.__class__.__name__})")
    return ProviderError("bad_response", f"{label}: {exc}")
