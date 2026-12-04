"""OpenAI-compatible chat completions provider (Groq, LM Studio, vLLM, OpenRouter, ...)."""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import AsyncIterator
from typing import TYPE_CHECKING

from .base import ChatMessage, CompletionResult, Provider, ProviderError, ToolCall, is_local_url
from .http import make_client, raise_for_response, translate_transport_error


def _msg_dict(m: ChatMessage | dict) -> dict:
    return m.as_dict() if isinstance(m, ChatMessage) else m


_THINK = re.compile(r"<think>.*?(?:</think>|$)\s*", re.S)


def strip_think(text: str) -> str:
    """Removes a reasoning block some models (Qwen3) put in front of the answer."""
    return _THINK.sub("", text or "")


class ThinkFilter:
    """Streaming counterpart of strip_think: hides <think>…</think> that arrives in pieces."""

    def __init__(self) -> None:
        self._buf = ""
        self._inside = False
        self._started = False

    def push(self, delta: str) -> str:
        self._buf += delta
        out = ""
        while self._buf:
            if self._inside:
                end = self._buf.find("</think>")
                if end < 0:
                    self._buf = self._buf[-8:]
                    return out
                self._buf = self._buf[end + 8:].lstrip()
                self._inside = False
                continue
            start = self._buf.find("<think>")
            if start >= 0:
                out += self._buf[:start]
                self._buf = self._buf[start + 7:]
                self._inside = True
                continue
            # keep a possible partial "<think" tag at the end for the next delta
            cut = self._buf.rfind("<")
            if cut >= 0 and "<think>".startswith(self._buf[cut:]):
                out += self._buf[:cut]
                self._buf = self._buf[cut:]
                return out
            out += self._buf
            self._buf = ""
        return out

    def flush(self) -> str:
        rest = "" if self._inside else self._buf
        self._buf = ""
        return rest


def reasoning_params(provider_id: str, model: str, think: bool = False) -> dict:
    """Groq's Qwen3 models think before answering unless told not to; the thoughts are never shown."""
    if provider_id == "groq" and "qwen3" in (model or "").lower():
        return {"reasoning_format": "hidden", "reasoning_effort": "default" if think else "none"}
    return {}


class OpenAICompatProvider(Provider):
    def __init__(self, provider_id: str, label: str, base_url: str, model: str, api_key: str | None,
                 key_required: bool):
        self.id = provider_id
        self.label = label
        self._base_url = base_url.rstrip("/")
        self._model = model
        self._api_key = api_key
        self._key_required = key_required

    @property
    def is_local(self) -> bool:
        return bool(self._base_url) and is_local_url(self._base_url)

    @property
    def model(self) -> str:
        return self._model

    def configured(self) -> tuple[bool, str | None]:
        if not self._base_url:
            return False, "base_url"
        if not self._base_url.startswith(("http://", "https://")):
            return False, "base_url"
        if self._key_required and not self._api_key:
            return False, "api_key"
        if not self._model:
            return False, "model"
        return True, None

    def _headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self._api_key:
            headers["Authorization"] = f"Bearer {self._api_key}"
        return headers

    def _ensure_endpoint(self) -> None:
        ok, missing = self.configured()
        if not ok and missing != "model":
            raise ProviderError("not_configured", f"{self.label}: не задан параметр {missing}")

    async def list_models(self) -> list[str]:
        self._ensure_endpoint()
        try:
            async with make_client(20.0) as client:
                response = await client.get(f"{self._base_url}/models", headers=self._headers())
                await raise_for_response(response)
                data = response.json()
        except Exception as exc:  # noqa: BLE001
            raise translate_transport_error(exc, self.label) from exc
        items = data.get("data", []) if isinstance(data, dict) else []
        models = [str(m["id"]) for m in items if isinstance(m, dict) and m.get("id")]
        return sorted(set(models))

    async def complete_once(
        self,
        messages: list[ChatMessage | dict],
        temperature: float,
        max_tokens: int,
        tools: list[dict] | None = None,
        think: bool = False,
    ) -> CompletionResult:
        """Non-streaming completion with optional tool-calling support."""
        ok, missing = self.configured()
        if not ok:
            raise ProviderError("not_configured", f"{self.label}: не задан параметр {missing}")
        payload: dict = {
            "model": self._model,
            "messages": [_msg_dict(m) for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": False,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        extra = reasoning_params(self.id, self._model, think)
        try:
            data = await self._post({**payload, **extra})
        except ProviderError as exc:
            if not (extra and exc.code == "bad_response"):
                raise
            data = await self._post(payload)  # the model does not know the reasoning options
        choice = (data.get("choices") or [{}])[0]
        message = choice.get("message") or {}
        finish_reason = choice.get("finish_reason") or "stop"
        content = strip_think(message.get("content") or "")
        raw_tool_calls = message.get("tool_calls") or []
        parsed: list[ToolCall] = []
        for tc in raw_tool_calls:
            func = tc.get("function") or {}
            args_raw = func.get("arguments", "{}")
            try:
                args = json.loads(args_raw) if isinstance(args_raw, str) else args_raw
            except json.JSONDecodeError:
                args = {}
            parsed.append(ToolCall(
                id=tc.get("id") or str(uuid.uuid4()),
                name=func.get("name") or "",
                args=args if isinstance(args, dict) else {},
                raw_entry=tc,
            ))
        assistant_msg: dict = {"role": "assistant", "content": content or None}
        if raw_tool_calls:
            assistant_msg["tool_calls"] = raw_tool_calls
        return CompletionResult(
            content=content,
            tool_calls=parsed,
            finish_reason=finish_reason,
            assistant_message=assistant_msg,
        )

    async def _post(self, payload: dict) -> dict:
        try:
            async with make_client(90.0) as client:
                response = await client.post(
                    f"{self._base_url}/chat/completions", headers=self._headers(), json=payload
                )
                await raise_for_response(response)
                return response.json()
        except Exception as exc:  # noqa: BLE001
            raise translate_transport_error(exc, self.label) from exc

    async def stream_round(
        self,
        messages: list[ChatMessage | dict],
        temperature: float,
        max_tokens: int,
        tools: list[dict] | None = None,
        think: bool = False,
    ) -> AsyncIterator[tuple[str, object]]:
        """One streamed request. Yields ("text", delta) as soon as tokens arrive and, when the model decided
        to call tools, a final ("tools", CompletionResult). Text and tool calls come from the same request,
        so an answer is generated once and starts showing (and being spoken) immediately."""
        ok, missing = self.configured()
        if not ok:
            raise ProviderError("not_configured", f"{self.label}: не задан параметр {missing}")
        payload: dict = {
            "model": self._model,
            "messages": [_msg_dict(m) for m in messages],
            "temperature": temperature,
            "max_tokens": max_tokens,
            "stream": True,
        }
        if tools:
            payload["tools"] = tools
            payload["tool_choice"] = "auto"
        extra = reasoning_params(self.id, self._model, think)
        attempts = [{**payload, **extra}, payload] if extra else [payload]
        for index, body in enumerate(attempts):
            calls: dict[int, dict] = {}
            text_parts: list[str] = []
            think_filter = ThinkFilter()
            got_any = False
            try:
                async with make_client(120.0) as client:
                    async with client.stream(
                        "POST", f"{self._base_url}/chat/completions", headers=self._headers(), json=body
                    ) as response:
                        await raise_for_response(response)
                        async for line in response.aiter_lines():
                            line = line.strip()
                            if not line.startswith("data:"):
                                continue
                            data = line[5:].strip()
                            if data == "[DONE]":
                                break
                            try:
                                chunk = json.loads(data)
                            except ValueError:
                                continue
                            if isinstance(chunk, dict) and chunk.get("error"):
                                err = chunk["error"]
                                message = err.get("message") if isinstance(err, dict) else str(err)
                                raise ProviderError("server_error", f"{self.label}: {message}")
                            for choice in chunk.get("choices") or []:
                                delta = choice.get("delta") or {}
                                for tc in delta.get("tool_calls") or []:
                                    slot = calls.setdefault(int(tc.get("index") or 0),
                                                            {"id": "", "type": "function",
                                                             "function": {"name": "", "arguments": ""}})
                                    if tc.get("id"):
                                        slot["id"] = tc["id"]
                                    fn = tc.get("function") or {}
                                    if fn.get("name"):
                                        slot["function"]["name"] += fn["name"]
                                    if fn.get("arguments"):
                                        slot["function"]["arguments"] += fn["arguments"]
                                piece = delta.get("content")
                                if piece:
                                    piece = think_filter.push(piece)
                                    if piece:
                                        got_any = True
                                        text_parts.append(piece)
                                        yield "text", piece
            except ProviderError as exc:
                if index + 1 < len(attempts) and exc.code == "bad_response" and not got_any:
                    continue  # retry without the reasoning options
                raise
            except Exception as exc:  # noqa: BLE001
                raise translate_transport_error(exc, self.label) from exc
            rest = think_filter.flush()
            if rest:
                text_parts.append(rest)
                yield "text", rest
            if calls:
                raw = [calls[k] for k in sorted(calls)]
                parsed: list[ToolCall] = []
                for tc in raw:
                    tc["id"] = tc["id"] or f"call_{uuid.uuid4().hex[:12]}"
                    try:
                        args = json.loads(tc["function"]["arguments"] or "{}")
                    except json.JSONDecodeError:
                        args = {}
                    parsed.append(ToolCall(id=tc["id"], name=tc["function"]["name"],
                                           args=args if isinstance(args, dict) else {}, raw_entry=tc))
                content = "".join(text_parts)
                yield "tools", CompletionResult(content=content, tool_calls=parsed, finish_reason="tool_calls",
                                                assistant_message={"role": "assistant", "content": content or None,
                                                                   "tool_calls": raw})
            return

    async def stream_chat(
        self, messages: list[ChatMessage | dict], temperature: float, max_tokens: int, think: bool = False
    ) -> AsyncIterator[str]:
        async for kind, value in self.stream_round(messages, temperature, max_tokens, None, think):
            if kind == "text":
                yield value  # type: ignore[misc]
