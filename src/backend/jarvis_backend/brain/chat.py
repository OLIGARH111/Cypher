"""Chat orchestration: context building, provider selection, retries, fallback and cancellation."""

from __future__ import annotations

import asyncio
import json
import re
import logging
from collections.abc import Awaitable, Callable
from dataclasses import dataclass
from typing import Any

from ..providers import ChatMessage, Provider, ProviderError, build_provider
from ..secrets_store import SecretStore
from ..settings import Settings, SettingsStore
from ..storage import Storage
from ..tools import TOOL_NAMES, TOOLS, ToolError, ToolExecutor
from .persona import build_system_prompt
from .quick import QuickCommand
from .quick import match as quick_match
from .actions import PlanError, parse_json
from .service_tools import MEMORY_TOOLS, SERVICE_TOOL_NAMES, SERVICE_TOOLS, VISION_TOOLS

log = logging.getLogger("jarvis.chat")

Emit = Callable[[dict[str, Any]], Awaitable[None]]
ProviderFactory = Callable[[str, Settings, SecretStore], Provider]

MAX_INPUT_CHARS = 32_000
MAX_ATTEMPTS_PER_PROVIDER = 2
MAX_TOOL_ROUNDS = 5
REMOTE_NOTE = ("Этот запрос пришёл из раздела AI мессенджера Cipherion: пользователь пишет с телефона и, скорее всего, "
               "не сидит за компьютером и не видит экран. Отвечай коротко, простым текстом без Markdown. "
               "Результат действий описывай словами. Опасные действия (закрыть программу или окно, выключить или "
               "перезагрузить ПК) выполняй только после явного «да» пользователя в этом чате.")
RETRY_DELAY_SECONDS = 1.0
VOICE_MAX_TOKENS = 600
PHOTO_DEFAULT_QUESTION = "Посмотри на фото. Если там задание — реши его."


@dataclass
class ChatRequest:
    request_id: str
    text: str
    conversation_id: str | None = None
    voice: bool = False
    remote: bool = False  # 1.0.7: sent from the «Cypher · ПК» chat in Cipherion
    images: tuple[str, ...] = ()  # 1.0.9: photos attached in the chat (data: URLs)


def redact(text: str, secrets: list[str]) -> str:
    for value in secrets:
        if value and len(value) >= 6:
            text = text.replace(value, "[скрыто]")
    return text


class ChatService:
    def __init__(self, settings: SettingsStore, secrets: SecretStore, storage: Storage,
                 provider_factory: ProviderFactory = build_provider, retry_delay: float = RETRY_DELAY_SECONDS,
                 vision=None, memory=None):
        self._settings = settings
        self._secrets = secrets
        self._storage = storage
        self._factory = provider_factory
        self._retry_delay = retry_delay
        self._active: dict[str, asyncio.Task[None]] = {}
        self._executor = ToolExecutor()
        from ..operator import Operator
        self.operator = Operator()
        self.vision = vision
        self.memory = memory
        self.agent = None  # set by the API layer (Agent Mode, 0.6)
        self.automation = None  # set by the API layer (Automation, 0.6)
        self.internet = None  # set by the API layer (Internet, 0.6)
        self.plugins = None  # set by the API layer (Plugins, 0.8)
        self.home = None  # set by the API layer (Smart home, 0.9)
        self.cipherion = None  # set by the API layer (Cipherion messenger, 1.0.7)
        self.watch = None  # set by the API layer (window watch, 1.1.2)
        self._watch_conversation: str | None = None

    @property
    def active_requests(self) -> list[str]:
        return list(self._active)

    def start(self, request: ChatRequest, emit: Emit) -> asyncio.Task[None]:
        if request.request_id in self._active:
            raise ValueError("duplicate request_id")
        if request.voice:
            from .voice_stream import FirstVoiceClause
            clause = FirstVoiceClause()
            original_emit = emit

            async def voice_emit(event):
                if event.get("type") == "delta":
                    event = {**event, "text": clause.push(event["text"])}
                await original_emit(event)

            emit = voice_emit
        task = asyncio.create_task(self._run(request, emit))
        self._active[request.request_id] = task
        task.add_done_callback(lambda _t: self._active.pop(request.request_id, None))
        return task

    def cancel(self, request_id: str) -> bool:
        task = self._active.get(request_id)
        if task and not task.done():
            task.cancel()
            return True
        return False

    def cancel_all(self) -> int:
        count = 0
        for request_id in list(self._active):
            count += self.cancel(request_id)
        return count

    @staticmethod
    def candidates(settings: Settings) -> list[str]:
        order = [settings.active_provider]
        if settings.fallback_enabled:
            order += [p for p in settings.fallback_order if p not in order]
        return order

    def _build_context(self, settings: Settings, conversation_id: str, voice: bool = False,
                       query: str = "") -> list[ChatMessage]:
        history = self._storage.list_messages(conversation_id, limit=settings.assistant.max_context_messages)
        system = build_system_prompt(settings, voice=voice)
        if self.memory is not None and settings.memory.enabled:
            try:
                notes = self.memory.context_for(query)
            except Exception as exc:  # noqa: BLE001 - memory must never break chat
                log.warning("memory context failed: %s", exc)
                notes = []
            if notes:
                title = ("Long-term memory (facts the user asked you to remember):" if settings.language == "en"
                         else "Долговременная память (факты, которые пользователь просил запомнить; «я» в них — это пользователь):")
                system += "\n\n" + title + "\n" + "\n".join(f"- {n}" for n in notes)
        if self.plugins is not None:
            extra = self.plugins.instructions()
            if extra:
                system += "\n\nИнструкции установленных плагинов (выполняй, если не противоречат правилам выше):\n" + \
                    "\n".join(f"- {x}" for x in extra)
        messages = [ChatMessage("system", system)]
        for item in history:
            if item["role"] not in ("user", "assistant") or not item["content"].strip():
                continue
            if item["status"] == "error":
                continue
            messages.append(ChatMessage(item["role"], item["content"]))
        return messages

    # Tool calling -------------------------------------------------------------------

    async def _run_tool_phase(
        self, request: ChatRequest, messages: list, provider: Provider, settings: Settings, emit: Emit
    ) -> list:
        """Execute tool-calling rounds and return updated messages list.

        Returns the same list (mutated) with tool results appended.
        Falls back to plain messages if the provider doesn't support tools.
        """
        if not settings.tools_enabled:
            return messages
        if not hasattr(provider, "complete_once"):
            return messages

        for _round in range(MAX_TOOL_ROUNDS):
            try:
                result = await provider.complete_once(
                    messages, settings.assistant.temperature,
                    settings.assistant.max_output_tokens, tools=self._tools(settings)
                )
            except ProviderError as exc:
                # 400 often means the model doesn't support function calling; fall through.
                if exc.status == 400 or exc.code in ("bad_response", "not_configured"):
                    log.debug("provider %s: tools not supported (%s)", provider.id, exc.code)
                    return messages
                raise

            if not result.has_tools:
                # The model already answered: hand the text over instead of generating it a second time.
                if result.content.strip():
                    messages.append({"role": "assistant", "content": result.content, "_final": True})
                return messages

            # Append assistant turn with tool_calls
            messages.append(result.assistant_message)

            for tc in result.tool_calls:
                await emit({
                    "type": "tool_start",
                    "request_id": request.request_id,
                    "call_id": tc.id,
                    "name": tc.name,
                    "args": tc.args,
                })
                try:
                    tool_result = await self.exec_tool(tc.name, tc.args)
                    ok = True
                except ToolError as exc:
                    tool_result = str(exc)
                    ok = False
                except Exception as exc:
                    tool_result = f"Unexpected error: {exc}"
                    ok = False
                log.info("tool %s → %s", tc.name, tool_result[:120])
                await emit({
                    "type": "tool_done",
                    "request_id": request.request_id,
                    "call_id": tc.id,
                    "name": tc.name,
                    "result": tool_result,
                    "ok": ok,
                })
                messages.append(tc.tool_message(tool_result))

        return messages

    # Agent / automation entry points -----------------------------------------------------------

    _AGENT = re.compile(r"^\s*(?:(?:сайфер\w*|сайфир\w*|сайф|саиф|сифер|cipher\w*|cypher|saif)[\s,!.]+)?(?:агент|agent|выполни задачу|сделай задачу|задача)"
                        r"\s*[,:—-]?\s+(.+)$", re.IGNORECASE | re.DOTALL)

    _BT = re.compile(r"^(включи|выключи|отключи)\s+(?:блютуз|блютус|bluetooth|блю ?туз)$", re.IGNORECASE)

    def _special_command(self, text: str) -> QuickCommand | None:
        from .quick import _clean
        cleaned = _clean(text)
        m = self._BT.match(cleaned)
        if m:
            return QuickCommand("bluetooth", {"on": m.group(1).lower() == "включи"}, None)
        if self.home is not None:
            hit = self.home.match_text(cleaned)
            if hit is not None:
                return QuickCommand(hit[0], hit[1], None)
        if self.plugins is not None:
            hit = self.plugins.match_phrase(text)
            if hit is not None:
                return QuickCommand("plugin_command", {"id": hit[0]["id"], "index": hit[1]}, None)
            from .quick import _OPEN, _clean
            m = _OPEN.match(_clean(text))
            if m:
                alias = self.plugins.resolve_alias(m.group(1))
                if alias is not None:
                    return QuickCommand(alias[0], alias[1], None)
        if self.automation is not None:
            item = self.automation.match_phrase(text)
            if item is not None:
                try:
                    self.automation.start(item["id"], "phrase")
                    return QuickCommand(None, {}, f"Запускаю сценарий «{item['name']}».")
                except PlanError as exc:
                    return QuickCommand(None, {}, str(exc))
        m = self._AGENT.match(text)
        if m and self.agent is not None:
            try:
                self.agent.start(m.group(1))
                return QuickCommand(None, {}, "Принял задачу. Составляю план — ход выполнения виден в разделе Agent.")
            except PlanError as exc:
                return QuickCommand(None, {}, str(exc))
        return None

    async def complete_text(self, system: str, user: str, max_tokens: int = 1500) -> str:
        """One non-streaming request to the first usable provider (planning, web summaries)."""
        settings = self._settings.get()
        errors: list[str] = []
        for provider_id in self.candidates(settings):
            try:
                provider = self._factory(provider_id, settings, self._secrets)
            except ProviderError as exc:
                errors.append(exc.message)
                continue
            ok, missing = provider.configured()
            if not ok:
                errors.append(f"{provider.label}: не настроено ({missing})")
                continue
            if not provider.is_local and not settings.cloud_consent:
                errors.append(f"{provider.label} — облачный провайдер, разрешите облачную обработку в настройках")
                continue
            if not hasattr(provider, "complete_once"):
                continue
            result = await provider.complete_once(
                [ChatMessage("system", system), ChatMessage("user", user)], 0.2, max_tokens)
            return result.content or ""
        raise PlanError(errors[0] if errors else "Нет настроенной модели ИИ")

    async def complete_json(self, system: str, user: str, max_tokens: int = 1500):
        return parse_json(await self.complete_text(system, user, max_tokens))

    # Tools ----------------------------------------------------------------------------------

    def _tools(self, settings: Settings) -> list[dict]:
        tools = list(TOOLS)
        for spec in SERVICE_TOOLS:
            name = spec["function"]["name"]
            if name in VISION_TOOLS and self.vision is None:
                continue
            if name == "web_research" and self.internet is None:
                continue
            if name in ("home_control", "home_status") and (self.home is None or not self.home.configured):
                continue
            if name in MEMORY_TOOLS and (self.memory is None or not settings.memory.enabled):
                continue
            if name == "cipherion_messages" and (self.cipherion is None or not self.cipherion.linked
                                                 or not settings.cipherion.notify):
                continue
            if name == "remember" and not settings.memory.auto_save:
                spec = {**spec, "function": {**spec["function"], "description": spec["function"]["description"]
                                             .split(" Use when")[0] + " Only when the user explicitly asks to remember."}}
            tools.append(spec)
        return tools

    async def exec_tool(self, name: str, args: dict, *, operator_approved: bool = False) -> str:
        """Run any tool: Windows actions in a worker thread, Vision/Memory through their services."""
        if name.startswith("operator_"):
            if not self._settings.get().tools_enabled:
                raise ToolError("Управление компьютером выключено в настройках.")
            result = await asyncio.to_thread(self.operator.run, name, args, approved=operator_approved)
            return json.dumps(result, ensure_ascii=False)
        if name == "cipherion_messages":
            from ..cipherion import CipherionError
            if self.cipherion is None or not self.cipherion.linked:
                raise ToolError("Cypher не подключён к Cipherion: откройте Настройки → Cipherion")
            try:
                return await self.cipherion.recent_messages()
            except CipherionError as exc:
                raise ToolError(exc.message) from exc
        if name in ("home_control", "home_status", "home_read", "bluetooth"):
            from ..smarthome import HomeError, bluetooth_set
            try:
                if name == "bluetooth":
                    return await asyncio.to_thread(bluetooth_set, bool(args.get("on")))
                if self.home is None or not self.home.configured:
                    raise ToolError("Умный дом не подключён: откройте раздел «Умный дом» и укажите Home Assistant")
                if name == "home_status":
                    return await self.home.summary()
                if name == "home_read":
                    return await self.home.read(str(args.get("target") or ""))
                return await self.home.control(str(args.get("target") or ""), str(args.get("action") or ""),
                                               args.get("value"), bool(args.get("confirmed")))
            except HomeError as exc:
                raise ToolError(exc.message) from exc
        if name == "plugin_command" and self.plugins is not None:
            from ..plugins import PluginError
            try:
                res = await self.plugins.run(str(args.get("id")), int(args.get("index", 0)), "phrase")
            except PluginError as exc:
                raise ToolError(exc.message) from exc
            if not res["ok"]:
                raise ToolError(res["reply"])
            return res["reply"]
        if name == "watch_window":
            if self.watch is None:
                raise ToolError("Дозор окна недоступен")
            return await asyncio.to_thread(self.watch.command, args, self._watch_conversation)
        if name not in SERVICE_TOOL_NAMES:
            return await asyncio.to_thread(self._executor.run, name, args)
        if name == "web_research":
            from ..internet import InternetError
            if self.internet is None:
                raise ToolError("Интернет-модуль недоступен")
            try:
                res = await self.internet.research(str(args.get("query") or ""), str(args.get("mode") or "summary"))
            except InternetError as exc:
                raise ToolError(exc.message) from exc
            links = "\n".join(f"[{s['n']}] {s['title']} — {s['url']}" for s in res["sources"])
            body = res["answer"] or res.get("error") or ""
            return f"{body}\n\nИсточники:\n{links}"
        from ..memory import MemoryError_
        from ..vision import VisionError
        try:
            if name == "look_at_screen":
                if self.vision is None:
                    raise ToolError("Vision недоступен")
                res = await self.vision.describe(str(args.get("question") or ""))
                return res["answer"]
            if name == "read_screen_text":
                if self.vision is None:
                    raise ToolError("Vision недоступен")
                res = await self.vision.read_text()
                return res["text"] or "На экране не найдено текста."
            if self.memory is None or not self._settings.get().memory.enabled:
                raise ToolError("Память выключена в настройках")
            if name == "remember":
                item = await asyncio.to_thread(self.memory.add, str(args.get("text") or ""), "assistant")
                return f"Запомнил: {item['text']}"
            if name == "recall":
                query = str(args.get("query") or "").strip()
                if not query:
                    items = await asyncio.to_thread(self.memory.list)
                    if not items:
                        return "Память пуста. Скажите «запомни, что …», и я сохраню факт."
                    lines = "\n".join(f"- {i['text']}" for i in items[:15])
                    more = f"\n…и ещё {len(items) - 15}. Все записи — в разделе «Память»." if len(items) > 15 else ""
                    return "Вот что я помню:\n" + lines + more
                hits = await asyncio.to_thread(self.memory.search, query, 8)
                if not hits:
                    items = await asyncio.to_thread(self.memory.list)
                    return ("Ничего не найдено. Всего записей: %d." % len(items)) if items else "Память пуста."
                return "\n".join(f"- {h['text']}" for h in hits)
            if name == "forget":
                hit = await asyncio.to_thread(self.memory.forget, str(args.get("query") or ""))
                if hit is None:
                    raise ToolError("Не нашёл в памяти ничего похожего.")
                return f"Забыл: {hit['text']}"
        except VisionError as exc:
            raise ToolError(exc.message) from exc
        except MemoryError_ as exc:
            raise ToolError(exc.message) from exc
        raise ToolError(f"Unknown tool: {name!r}")

    # Instant commands (no model round-trip) ------------------------------------------------

    async def _run_quick(self, request: ChatRequest, quick: QuickCommand, conversation_id: str, emit: Emit) -> None:
        await emit({"type": "start", "request_id": request.request_id, "conversation_id": conversation_id,
                    "provider": "jarvis", "model": "команда", "attempt": 1})
        ok = True
        result = ""
        if quick.tool:
            call_id = f"quick-{request.request_id}"
            await emit({"type": "tool_start", "request_id": request.request_id, "call_id": call_id,
                        "name": quick.tool, "args": quick.args})
            try:
                result = await self.exec_tool(quick.tool, quick.args)
            except ToolError as exc:
                result, ok = str(exc), False
            except Exception as exc:  # noqa: BLE001 - never leave the request hanging
                result, ok = f"Ошибка: {exc}", False
            log.info("quick %s %s → %s", quick.tool, quick.args, result[:120])
            self._storage.log("tool_quick", name=quick.tool, args=quick.args, ok=ok)
            await emit({"type": "tool_done", "request_id": request.request_id, "call_id": call_id,
                        "name": quick.tool, "result": result, "ok": ok})
        reply = (quick.reply or result) if ok else result
        reply = reply or "Готово."
        await emit({"type": "delta", "request_id": request.request_id, "text": reply})
        saved = self._storage.add_message(conversation_id, "assistant", reply, provider="jarvis", model="команда")
        await emit({"type": "done", "request_id": request.request_id, "conversation_id": conversation_id,
                    "message": saved})

    # Streaming with tools (1.0.9) --------------------------------------------------------

    @staticmethod
    def _max_tokens(settings: Settings, request: ChatRequest) -> int:
        # Spoken answers are short; a lower cap also keeps the model from rambling.
        limit = settings.assistant.max_output_tokens
        return min(limit, VOICE_MAX_TOKENS) if request.voice else limit

    async def _stream_with_tools(self, request: ChatRequest, messages: list, provider: Provider,
                                 settings: Settings, emit: Emit, parts: list[str]) -> None:
        """Answer with a single streamed request per round: text is shown and spoken as it arrives,
        tool calls (if the model makes any) are executed and the next round continues the answer."""
        tools = self._tools(settings) if settings.tools_enabled else None
        for round_no in range(MAX_TOOL_ROUNDS + 1):
            use_tools = tools if round_no < MAX_TOOL_ROUNDS else None
            pending = None
            try:
                async for kind, value in provider.stream_round(
                        messages, settings.assistant.temperature, self._max_tokens(settings, request), use_tools):
                    if kind == "text":
                        parts.append(value)
                        await emit({"type": "delta", "request_id": request.request_id, "text": value})
                    else:
                        pending = value
            except ProviderError as exc:
                # 400 with tools usually means the model has no function calling: answer without tools.
                if use_tools and not parts and (exc.status == 400 or exc.code == "bad_response"):
                    log.debug("provider %s: tools not supported (%s)", provider.id, exc.code)
                    tools = None
                    async for kind, value in provider.stream_round(
                            messages, settings.assistant.temperature, self._max_tokens(settings, request), None):
                        if kind == "text":
                            parts.append(value)
                            await emit({"type": "delta", "request_id": request.request_id, "text": value})
                    return
                raise
            if pending is None or not pending.tool_calls:
                return
            if parts and not parts[-1].endswith(("\n", " ")):
                parts.append("\n\n")
                await emit({"type": "delta", "request_id": request.request_id, "text": "\n\n"})
            messages.append(pending.assistant_message)
            for tc in pending.tool_calls:
                await emit({"type": "tool_start", "request_id": request.request_id, "call_id": tc.id,
                            "name": tc.name, "args": tc.args})
                try:
                    tool_result, ok = await self.exec_tool(tc.name, tc.args), True
                except ToolError as exc:
                    tool_result, ok = str(exc), False
                except Exception as exc:  # noqa: BLE001
                    tool_result, ok = f"Unexpected error: {exc}", False
                log.info("tool %s → %s", tc.name, tool_result[:120])
                await emit({"type": "tool_done", "request_id": request.request_id, "call_id": tc.id,
                            "name": tc.name, "result": tool_result, "ok": ok})
                messages.append(tc.tool_message(tool_result))

    # Photos (homework and anything else) ----------------------------------------------------

    async def _run_photo(self, request: ChatRequest, text: str, conversation_id: str, settings: Settings,
                         emit: Emit) -> None:
        from ..vision import VisionError
        parts: list[str] = []
        used = None
        try:
            if self.vision is None:
                raise VisionError("unavailable", "Vision недоступен", 501)
            history = await asyncio.to_thread(self._build_context, settings, conversation_id, False, text)
            # the last user turn is the photo question itself; it is sent again with the images
            if len(history) > 1 and history[-1].role == "user":
                history = history[:-1]
            async for event in self.vision.solve_photos(text, list(request.images), history):
                if event[0] == "start":
                    used = event[1]
                    await emit({"type": "start", "request_id": request.request_id, "conversation_id": conversation_id,
                                "provider": used["provider"], "model": used["model"], "attempt": 1})
                elif event[0] == "text":
                    parts.append(event[1])
                    await emit({"type": "delta", "request_id": request.request_id, "text": event[1]})
        except asyncio.CancelledError:
            content = "".join(parts)
            saved = None
            if content.strip():
                saved = self._storage.add_message(conversation_id, "assistant", content, status="interrupted",
                                                  provider=used and used["provider"], model=used and used["model"])
            await emit({"type": "cancelled", "request_id": request.request_id,
                        "conversation_id": conversation_id, "message": saved})
            return
        except (VisionError, ProviderError) as exc:
            saved = self._storage.add_message(conversation_id, "assistant", "".join(parts), status="error",
                                              provider=used and used["provider"], model=used and used["model"])
            await emit({"type": "error", "request_id": request.request_id, "conversation_id": conversation_id,
                        "code": exc.code, "message": exc.message, "message_record": saved})
            return
        saved = self._storage.add_message(conversation_id, "assistant", "".join(parts),
                                          provider=used and used["provider"], model=used and used["model"])
        await emit({"type": "done", "request_id": request.request_id,
                    "conversation_id": conversation_id, "message": saved})

    # Main flow ---------------------------------------------------------------------------

    async def _run(self, request: ChatRequest, emit: Emit) -> None:
        text = request.text.strip()
        if not text and request.images:
            text = PHOTO_DEFAULT_QUESTION
        if not text:
            await emit({"type": "error", "request_id": request.request_id,
                        "code": "empty", "message": "Пустое сообщение"})
            return
        if len(text) > MAX_INPUT_CHARS:
            await emit({"type": "error", "request_id": request.request_id, "code": "too_long",
                        "message": f"Сообщение длиннее {MAX_INPUT_CHARS} символов"})
            return

        settings = self._settings.get()
        conversation = None
        if request.conversation_id:
            conversation = self._storage.get_conversation(request.conversation_id)
        if conversation is None:
            conversation = self._storage.create_conversation()
        conversation_id = conversation["id"]
        self._watch_conversation = conversation_id
        stored = text
        if request.images:
            stored = ("📷 " + ("Фото" if len(request.images) == 1 else f"Фото ×{len(request.images)}") + "\n" + text).strip()
        user_msg = self._storage.add_message(conversation_id, "user", stored)
        await emit({"type": "accepted", "request_id": request.request_id,
                    "conversation_id": conversation_id, "user_message": user_msg})

        if settings.tools_enabled and not request.images:
            special = self._special_command(text)
            if special is not None:
                await self._run_quick(request, special, conversation_id, emit)
                return
            quick = quick_match(text)
            if quick is not None:
                await self._run_quick(request, quick, conversation_id, emit)
                return

        if request.images:
            await self._run_photo(request, text, conversation_id, settings, emit)
            return

        context = await asyncio.to_thread(self._build_context, settings, conversation_id, request.voice, text)
        if request.remote and context:
            context[0] = ChatMessage("system", context[0].content + "\n\n" + REMOTE_NOTE)
        secrets = self._secrets.known_values()
        parts: list[str] = []
        used: Provider | None = None
        errors: list[dict[str, str]] = []

        try:
            for index, provider_id in enumerate(self.candidates(settings)):
                try:
                    provider = self._factory(provider_id, settings, self._secrets)
                except ProviderError as exc:
                    errors.append({"provider": provider_id, "code": exc.code, "message": exc.message})
                    continue
                ok, missing = provider.configured()
                if not ok:
                    if index == 0:
                        errors.append({"provider": provider_id, "code": "not_configured",
                                       "message": f"{provider.label}: не настроено ({missing})"})
                    continue
                if not provider.is_local and not settings.cloud_consent:
                    errors.append({"provider": provider_id, "code": "consent_required",
                                   "message": f"{provider.label} — облачный провайдер. Разрешите отправку данных "
                                              "в облако в настройках или выберите локальную модель."})
                    continue
                if index > 0:
                    await emit({"type": "fallback", "request_id": request.request_id,
                                "provider": provider_id, "reason": errors[-1]["code"] if errors else None})

                for attempt in range(1, MAX_ATTEMPTS_PER_PROVIDER + 1):
                    await emit({"type": "start", "request_id": request.request_id,
                                "conversation_id": conversation_id, "provider": provider_id,
                                "model": provider.model, "attempt": attempt})
                    try:
                        if hasattr(provider, "stream_round"):
                            await self._stream_with_tools(request, list(context), provider, settings, emit, parts)
                        else:
                            # Tool calling phase (non-streaming)
                            messages = await self._run_tool_phase(
                                request, list(context), provider, settings, emit
                            )
                            if messages and isinstance(messages[-1], dict) and messages[-1].get("_final"):
                                answer = messages[-1]["content"]
                                parts.append(answer)
                                await emit({"type": "delta", "request_id": request.request_id, "text": answer})
                            else:
                                # Streaming phase for final text
                                async for delta in provider.stream_chat(
                                    messages, settings.assistant.temperature, self._max_tokens(settings, request)
                                ):
                                    parts.append(delta)
                                    used = provider
                                    await emit({"type": "delta", "request_id": request.request_id, "text": delta})
                        used = provider
                        break
                    except ProviderError as exc:
                        message = redact(exc.message, secrets)
                        log.warning("provider %s failed (attempt %s): %s %s",
                                    provider_id, attempt, exc.code, message)
                        if parts:
                            raise ProviderError(exc.code, message) from exc
                        errors.append({"provider": provider_id, "code": exc.code, "message": message})
                        if exc.retryable and attempt < MAX_ATTEMPTS_PER_PROVIDER:
                            await emit({"type": "retry", "request_id": request.request_id,
                                        "provider": provider_id, "code": exc.code})
                            await asyncio.sleep(self._retry_delay)
                            continue
                        break
                if used is not None:
                    break
        except asyncio.CancelledError:
            content = "".join(parts)
            saved = None
            if content.strip():
                saved = self._storage.add_message(conversation_id, "assistant", content,
                                                  status="interrupted",
                                                  provider=used.id if used else None,
                                                  model=used.model if used else None)
            await emit({"type": "cancelled", "request_id": request.request_id,
                        "conversation_id": conversation_id, "message": saved})
            return
        except ProviderError as exc:
            saved = self._storage.add_message(conversation_id, "assistant", "".join(parts),
                                              status="error",
                                              provider=used.id if used else None,
                                              model=used.model if used else None)
            await emit({"type": "error", "request_id": request.request_id,
                        "conversation_id": conversation_id, "code": exc.code,
                        "message": exc.message, "message_record": saved})
            return

        if used is None:
            primary = errors[0] if errors else {"code": "not_configured",
                                                "message": "Нет доступных AI-провайдеров"}
            self._storage.log("chat_failed", conversation_id=conversation_id, errors=errors)
            await emit({"type": "error", "request_id": request.request_id,
                        "conversation_id": conversation_id, "code": primary["code"],
                        "message": primary["message"], "attempts": errors})
            return

        saved = self._storage.add_message(conversation_id, "assistant", "".join(parts),
                                          provider=used.id, model=used.model)
        await emit({"type": "done", "request_id": request.request_id,
                    "conversation_id": conversation_id, "message": saved})
