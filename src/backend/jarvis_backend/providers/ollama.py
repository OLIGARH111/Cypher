"""Ollama provider (local models via the native /api/chat endpoint)."""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator

from .base import ChatMessage, CompletionResult, Provider, ProviderError, ToolCall, is_local_url
from .http import make_client, raise_for_response, translate_transport_error


def _msg_dict(m: ChatMessage | dict) -> dict:
    return m.as_dict() if isinstance(m, ChatMessage) else m


# 1.0.5: "thinking" models (Qwen3, DeepSeek-R1, gpt-oss, ...) first write a long hidden reasoning. On an ordinary PC
# that takes minutes and can use up the whole answer length, so the user sees no reply. Cypher turns it off.
_THINK_OPEN, _THINK_CLOSE = "<think>", "</think>"


def _strip_think(text: str) -> str:
    """Remove <think>...</think> blocks (older Ollama versions put the reasoning into the answer text)."""
    while _THINK_OPEN in text:
        start = text.index(_THINK_OPEN)
        end = text.find(_THINK_CLOSE, start)
        if end < 0:
            return text[:start].rstrip()
        text = text[:start] + text[end + len(_THINK_CLOSE):]
    if _THINK_CLOSE in text:  # reasoning without an opening tag: drop everything before </think>
        text = text[text.rindex(_THINK_CLOSE) + len(_THINK_CLOSE):]
    return text.lstrip()


class _ThinkFilter:
    """Streaming version of _strip_think: hides everything between <think> and </think>."""

    def __init__(self) -> None:
        self._buf = ""
        self._inside = False
        self._started = False

    def feed(self, chunk: str) -> str:
        self._buf += chunk
        out = ""
        while self._buf:
            if self._inside:
                end = self._buf.find(_THINK_CLOSE)
                if end < 0:
                    self._buf = self._buf[-len(_THINK_CLOSE):]
                    return out
                self._buf = self._buf[end + len(_THINK_CLOSE):].lstrip()
                self._inside = False
                continue
            start = self._buf.find(_THINK_OPEN)
            if start >= 0:
                out += self._buf[:start]
                self._buf = self._buf[start + len(_THINK_OPEN):]
                self._inside = True
                continue
            # keep a possible partial "<think" at the end for the next chunk
            keep = 0
            for k in range(1, len(_THINK_OPEN)):
                if self._buf.endswith(_THINK_OPEN[:k]):
                    keep = k
            out += self._buf[: len(self._buf) - keep]
            self._buf = self._buf[len(self._buf) - keep:]
            break
        if out and not self._started:
            out = out.lstrip()
            self._started = bool(out)
        return out

    def flush(self) -> str:
        rest, self._buf = ("" if self._inside else self._buf), ""
        return rest


def _no_think_messages(model: str, messages: list[dict]) -> list[dict]:
    """Qwen3 also understands the /no_think switch: add it to the system prompt (helps with older Ollama)."""
    if "qwen3" not in model.lower() or not messages or messages[0].get("role") != "system":
        return messages
    first = dict(messages[0])
    first["content"] = (first.get("content") or "") + "\n\n/no_think"
    return [first, *messages[1:]]


def _think_unsupported(exc: Exception) -> bool:
    return "think" in str(getattr(exc, "message", "") or exc).lower()


class OllamaProvider(Provider):
    id = "ollama"
    label = "Ollama"

    def __init__(self, base_url: str, model: str):
        self._base_url = base_url.rstrip("/")
        self._model = model

    @property
    def is_local(self) -> bool:
        return is_local_url(self._base_url)

    @property
    def model(self) -> str:
        return self._model

    def configured(self) -> tuple[bool, str | None]:
        if not self._base_url.startswith(("http://", "https://")):
            return False, "base_url"
        if not self._model:
            return False, "model"
        return True, None

    async def list_models(self) -> list[str]:
        try:
            async with make_client(10.0) as client:
                response = await client.get(f"{self._base_url}/api/tags")
                await raise_for_response(response)
                data = response.json()
        except Exception as exc:  # noqa: BLE001
            error = translate_transport_error(exc, self.label)
            if error.code == "unavailable":
                error.message = "Ollama не запущена или недоступна по адресу " + self._base_url
            raise error from exc
        return sorted({str(m["name"]) for m in data.get("models", []) if isinstance(m, dict) and m.get("name")})

    async def complete_once(
        self,
        messages: list[ChatMessage | dict],
        temperature: float,
        max_tokens: int,
        tools: list[dict] | None = None,
    ) -> CompletionResult:
        """Non-streaming completion. Ollama tool calls have no id and args are already a dict."""
        ok, missing = self.configured()
        if not ok:
            raise ProviderError("not_configured", f"Ollama: не задан параметр {missing}")
        payload: dict = {
            "model": self._model,
            "messages": _no_think_messages(self._model, [_msg_dict(m) for m in messages]),
            "stream": False,
            "think": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        if tools:
            payload["tools"] = tools
        try:
            data = await self._post_chat(payload)
        except ProviderError as exc:
            if not _think_unsupported(exc):
                raise
            payload.pop("think", None)  # model or Ollama version without the "think" switch
            data = await self._post_chat(payload)
        message = data.get("message") or {}
        content = _strip_think(message.get("content") or "")
        raw_tool_calls = message.get("tool_calls") or []
        parsed: list[ToolCall] = []
        for tc in raw_tool_calls:
            func = tc.get("function") or {}
            args = func.get("arguments") or {}
            if isinstance(args, str):
                try:
                    args = json.loads(args)
                except json.JSONDecodeError:
                    args = {}
            tc_id = tc.get("id") or str(uuid.uuid4())
            # Normalise to OpenAI format for feeding back as context
            normalized: dict = {
                "id": tc_id,
                "type": "function",
                "function": {"name": func.get("name") or "", "arguments": json.dumps(args)},
            }
            parsed.append(ToolCall(
                id=tc_id,
                name=func.get("name") or "",
                args=args if isinstance(args, dict) else {},
                raw_entry=normalized,
            ))
        finish_reason = "tool_calls" if raw_tool_calls else (data.get("done_reason") or "stop")
        assistant_msg: dict = {"role": "assistant", "content": content or None}
        if raw_tool_calls:
            assistant_msg["tool_calls"] = [tc.raw_entry for tc in parsed]
        return CompletionResult(
            content=content,
            tool_calls=parsed,
            finish_reason=finish_reason,
            assistant_message=assistant_msg,
        )

    async def _post_chat(self, payload: dict) -> dict:
        try:
            # Local models on an ordinary CPU can be slow: allow up to 5 minutes for one answer.
            async with make_client(300.0) as client:
                response = await client.post(f"{self._base_url}/api/chat", json=payload)
                await raise_for_response(response)
                return response.json()
        except Exception as exc:  # noqa: BLE001
            error = translate_transport_error(exc, self.label)
            if error.code == "unavailable":
                error.message = "Ollama не запущена или недоступна по адресу " + self._base_url
            raise error from exc

    async def stream_chat(
        self, messages: list[ChatMessage | dict], temperature: float, max_tokens: int
    ) -> AsyncIterator[str]:
        ok, missing = self.configured()
        if not ok:
            raise ProviderError("not_configured", f"Ollama: не задан параметр {missing}")
        payload = {
            "model": self._model,
            "messages": _no_think_messages(self._model, [_msg_dict(m) for m in messages]),
            "stream": True,
            "think": False,
            "options": {"temperature": temperature, "num_predict": max_tokens},
        }
        sent_any = False
        for attempt in range(2):
            filt = _ThinkFilter()
            try:
                async for piece in self._stream(payload, filt):
                    sent_any = True
                    yield piece
                return
            except ProviderError as exc:
                if attempt == 0 and not sent_any and _think_unsupported(exc):
                    payload.pop("think", None)
                    continue
                raise

    async def _stream(self, payload: dict, filt: "_ThinkFilter") -> AsyncIterator[str]:
        try:
            async with make_client(300.0) as client:
                async with client.stream("POST", f"{self._base_url}/api/chat", json=payload) as response:
                    await raise_for_response(response)
                    async for line in response.aiter_lines():
                        if not line.strip():
                            continue
                        try:
                            chunk = json.loads(line)
                        except ValueError:
                            continue
                        if chunk.get("error"):
                            raise ProviderError("server_error", f"Ollama: {chunk['error']}")
                        content = (chunk.get("message") or {}).get("content")
                        if content:
                            visible = filt.feed(content)
                            if visible:
                                yield visible
                        if chunk.get("done"):
                            tail = filt.flush()
                            if tail:
                                yield tail
                            return
        except ProviderError:
            raise
        except Exception as exc:  # noqa: BLE001
            error = translate_transport_error(exc, self.label)
            if error.code == "unavailable":
                error.message = "Ollama не запущена или недоступна по адресу " + self._base_url
            raise error from exc
