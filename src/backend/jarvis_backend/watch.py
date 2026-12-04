"""One-shot window watch: tell the user when a foreground window changes.

Read-only. The window text is data, never a command. Passwords are not read:
that filter lives in the Operator bridge. Only one watch is active.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import threading
import time
import uuid
from pathlib import Path

from .tools.errors import ToolError

POLL_SECONDS = 4
DEFAULT_SECONDS = 30 * 60
MIN_SECONDS = 30
MAX_SECONDS = 2 * 3600
_ERROR_MARKERS = ("ошибк", "error", "failed", "сбой", "exception")


def _fold(text: str) -> str:
    return text.casefold().replace("ё", "е")


def _needle(text: str) -> str:
    cleaned = re.sub(r"\s+", " ", str(text or "").strip().strip("\"'«»"))
    if not cleaned or len(cleaned) > 80:
        raise ToolError("Назовите короткое слово или фразу, до 80 символов.")
    return cleaned


def _seconds(value) -> int:
    if value in (None, ""):
        return DEFAULT_SECONDS
    try:
        seconds = int(value)
    except (TypeError, ValueError) as exc:
        raise ToolError("Срок ожидания должен быть числом секунд.") from exc
    if seconds < MIN_SECONDS or seconds > MAX_SECONDS:
        raise ToolError(f"Срок ожидания — от {MIN_SECONDS} секунд до {MAX_SECONDS // 60} минут.")
    return seconds


def _has(haystack: str, needle: str) -> bool:
    return _fold(needle) in _fold(haystack or "")


def _fresh_error(baseline: str, current: str) -> str | None:
    base, cur = _fold(baseline or ""), _fold(current or "")
    for marker in _ERROR_MARKERS:
        if marker in cur and marker not in base:
            return marker
    return None


def judge(watch: dict, obs: dict, now: float) -> tuple[str, str]:
    """Return (waiting|hit|gone|expired, message). Does not touch the disk."""
    title = watch.get("title") or "окно"
    if now >= float(watch["deadline"]):
        return "expired", f"Не дождался в окне «{title}». Ожидание снято."
    if not obs.get("found"):
        if watch["kind"] == "closed":
            return "hit", f"Окно «{title}» закрылось."
        return "gone", f"Окно «{title}» закрылось раньше, чем выполнилось условие."
    same = int(obs.get("pid") or 0) == int(watch.get("pid") or 0) and obs.get("title") == watch.get("title")
    if not same:
        if watch["kind"] == "closed":
            return "hit", f"Окно «{title}» закрылось."
        return "gone", f"Окно «{title}» больше не на месте. Ожидание снято."
    text = str(obs.get("text") or "")
    if watch["kind"] == "closed":
        return "waiting", ""
    if watch["kind"] == "text":
        needle = watch["needle"]
        if _has(text, needle) and not _has(watch.get("baseline") or "", needle):
            return "hit", f"В окне «{title}» появилось: {needle}."
        return "waiting", ""
    marker = _fresh_error(watch.get("baseline") or "", text)
    if marker:
        return "hit", f"В окне «{title}» появилась ошибка."
    return "waiting", ""


class WindowWatch:
    def __init__(self, path: Path, operator, storage=None, cipherion=None, *,
                 tools_enabled=lambda: True, clock=time.time):
        self._path = Path(path)
        self._operator = operator
        self._storage = storage
        self._cipherion = cipherion
        self._tools_enabled = tools_enabled
        self._clock = clock
        self._lock = threading.Lock()
        self._task = None
        self._failures = 0

    def start_background(self) -> None:
        import asyncio
        if self._task is None or self._task.done():
            self._task = asyncio.create_task(self._loop())

    def shutdown(self) -> None:
        if self._task is not None and not self._task.done():
            self._task.cancel()

    async def _loop(self) -> None:
        import asyncio
        while True:
            try:
                if self._load().get("active"):
                    await asyncio.to_thread(self.poll_once)
            except Exception:
                # A bad poll must not kill the backend loop.
                pass
            await asyncio.sleep(POLL_SECONDS)

    def command(self, args: dict, conversation_id: str | None = None) -> str:
        if not self._tools_enabled():
            raise ToolError("Управление компьютером выключено в настройках.")
        action = str(args.get("action") or "start")
        if action == "cancel":
            return self._cancel()
        if action == "status":
            return self._status()
        if action != "start":
            raise ToolError("Неизвестная команда дозора.")
        kind = str(args.get("kind") or "")
        if kind not in ("text", "closed", "error"):
            raise ToolError("Дозор умеет ждать текст, ошибку или закрытие окна.")
        needle = _needle(args.get("text")) if kind == "text" else ""
        seconds = _seconds(args.get("seconds"))
        obs = self._observe()
        if not obs.get("found"):
            raise ToolError("Нет активного окна, за которым можно следить.")
        title = str(obs.get("title") or "").strip()
        if not title:
            raise ToolError("У активного окна нет заголовка.")
        baseline = str(obs.get("text") or "")
        if kind == "text" and _has(baseline, needle):
            raise ToolError(f"В окне «{title}» это уже видно.")
        if kind == "error" and _fresh_error("", baseline):
            raise ToolError(f"В окне «{title}» ошибка уже есть.")
        now = float(self._clock())
        watch = {
            "id": uuid.uuid4().hex[:12],
            "kind": kind,
            "needle": needle,
            "title": title,
            "pid": int(obs.get("pid") or 0),
            "handle": int(obs.get("handle") or 0),
            "baseline": baseline[:6000],
            "started": now,
            "deadline": now + seconds,
            "conversation_id": conversation_id,
        }
        self._save({"active": watch})
        self._failures = 0
        if kind == "closed":
            return f"Слежу за окном «{title}». Скажу, когда оно закроется."
        if kind == "error":
            return f"Слежу за окном «{title}». Скажу, когда появится ошибка."
        return f"Слежу за окном «{title}». Скажу, когда появится «{needle}»."

    def poll_once(self) -> str | None:
        watch = self._load().get("active")
        if not watch:
            return None
        try:
            obs = self._observe(watch["title"], watch["pid"])
        except ToolError:
            self._failures += 1
            if self._failures < 5:
                return None
            self._save({"active": None})
            message = f"Не удалось читать окно «{watch['title']}». Ожидание снято."
            self._announce(message, watch)
            return message
        self._failures = 0
        status, message = judge(watch, obs, float(self._clock()))
        if status == "waiting":
            return None
        self._save({"active": None})
        self._announce(message, watch)
        return message

    def _observe(self, window: str = "", pid: int = 0) -> dict:
        data = self._operator.observe(window, pid)
        if not isinstance(data, dict):
            raise ToolError("Не удалось прочитать окно.")
        return data

    def _cancel(self) -> str:
        watch = self._load().get("active")
        self._save({"active": None})
        if not watch:
            return "Я ничего не жду."
        return f"Больше не жду окно «{watch['title']}»."

    def _status(self) -> str:
        watch = self._load().get("active")
        if not watch:
            return "Я ничего не жду. Скажите: «скажи, когда появится …»."
        left = max(0, int(float(watch["deadline"]) - float(self._clock())))
        if watch["kind"] == "closed":
            what = "когда оно закроется"
        elif watch["kind"] == "error":
            what = "когда появится ошибка"
        else:
            what = f"когда появится «{watch['needle']}»"
        return f"Жду окно «{watch['title']}»: {what}. Осталось около {max(1, left // 60)} мин."

    def _announce(self, message: str, watch: dict) -> None:
        if self._cipherion is not None:
            self._cipherion.push_local(message)
        if self._storage is None:
            return
        conversation_id = watch.get("conversation_id")
        if not conversation_id or self._storage.get_conversation(conversation_id) is None:
            existing = self._storage.list_conversations(1)
            conversation_id = existing[0]["id"] if existing else self._storage.create_conversation("Дозор")["id"]
        self._storage.add_message(conversation_id, "assistant", message, provider="jarvis", model="дозор")

    def _load(self) -> dict:
        try:
            data = json.loads(self._path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return {"active": None}
        return data if isinstance(data, dict) else {"active": None}

    def _save(self, data: dict) -> None:
        self._path.parent.mkdir(parents=True, exist_ok=True)
        fd, name = tempfile.mkstemp(prefix=".watch-", dir=self._path.parent)
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as stream:
                json.dump(data, stream, ensure_ascii=False)
                stream.flush()
                os.fsync(stream.fileno())
            os.replace(name, self._path)
        finally:
            if os.path.exists(name):
                os.unlink(name)
