"""Automation (0.6): user scenarios created from a natural-language description.

A scenario is a list of steps from brain/actions.py (only the automation-safe subset). It can be started by a
button, by a voice/chat phrase ("доброе утро"), or on a schedule (time + days of week). Scenarios live in
automations.json in the user's data folder.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import re
import time
import uuid
from pathlib import Path

from ..providers import ProviderError
from ..tools import ToolError
from ..tools.catalog import normalize
from .actions import PlanError, describe, validate_step
from .offline_plan import offline_steps

log = logging.getLogger("jarvis.automation")

MAX_SCENARIOS = 100

CREATE_PROMPT = """Ты составляешь сценарий автоматизации для помощника Cypher на Windows по описанию пользователя.
Используй ТОЛЬКО эти действия (других нет — никаких команд, скриптов и нажатий клавиш):
{actions}

Если для шага нет подходящего действия — пропусти его и упомяни в "note".
Ответь ТОЛЬКО JSON: {{"name": "короткое название", "steps": [{{"title": "что делаем", "action": "...", "args": {{...}}}}],
"phrases": ["фраза для голосового запуска"], "note": "что не удалось перенести, если есть"}}"""

_TIME = re.compile(r"^([01]?\d|2[0-3]):([0-5]\d)$")


def _clean_schedule(raw) -> dict | None:
    if not raw or not isinstance(raw, dict):
        return None
    t = str(raw.get("time") or "").strip()
    m = _TIME.match(t)
    if not m:
        raise PlanError("Время расписания должно быть в формате ЧЧ:ММ")
    days = sorted({int(d) for d in (raw.get("days") or range(7)) if str(d).isdigit() and 0 <= int(d) <= 6})
    if not days:
        raise PlanError("Выберите хотя бы один день недели")
    return {"time": f"{int(m.group(1)):02d}:{m.group(2)}", "days": days}


def _clean_phrases(raw) -> list[str]:
    out = []
    for p in raw or []:
        p = " ".join(str(p).split())[:80]
        if p and normalize(p) and p.lower() not in (x.lower() for x in out):
            out.append(p)
    return out[:5]


class AutomationService:
    def __init__(self, data_dir: Path, chat, storage):
        self._path = data_dir / "automations.json"
        self._chat = chat
        self._storage = storage
        self._items: dict[str, dict] = {}
        self._fired: set[str] = set()
        self._running: dict[str, asyncio.Task] = {}
        self._scheduler: asyncio.Task | None = None
        self._load()

    # Persistence -----------------------------------------------------------------------------

    def _load(self) -> None:
        try:
            items = json.loads(self._path.read_text("utf-8"))
        except (OSError, ValueError):
            items = []
        for it in items if isinstance(items, list) else []:
            it["running"] = False
            self._items[it["id"]] = it

    def _save(self) -> None:
        tmp = self._path.with_suffix(".tmp")
        try:
            tmp.write_text(json.dumps(list(self._items.values()), ensure_ascii=False, indent=1), "utf-8")
            tmp.replace(self._path)
        except OSError as exc:
            log.warning("cannot save automations: %s", exc)

    # CRUD --------------------------------------------------------------------------------------

    def list(self) -> list[dict]:
        return sorted(self._items.values(), key=lambda s: s["created_at"])

    def _require(self, sid: str) -> dict:
        if sid not in self._items:
            raise KeyError(sid)
        return self._items[sid]

    async def create(self, description: str, name: str = "", phrases=None, schedule=None) -> dict:
        description = " ".join((description or "").split())[:2000]
        if not description:
            raise PlanError("Опишите, что должен делать сценарий")
        if len(self._items) >= MAX_SCENARIOS:
            raise PlanError("Слишком много сценариев")
        note = ""
        steps = offline_steps(description, for_automation=True)
        if steps:
            note = "Шаги распознаны без ИИ."
            suggested_name, suggested_phrases = "", []
        else:
            try:
                reply = await self._chat.complete_json(CREATE_PROMPT.format(actions=describe(True)), description)
            except ProviderError as exc:
                raise PlanError("Не удалось разобрать описание: " + exc.message + ". Без ИИ понимаются простые "
                                "команды через запятую: «открой телеграм, сделай громкость 30»") from exc
            if not isinstance(reply, dict):
                raise PlanError("Модель вернула неверный ответ")
            steps, problems = [], []
            for raw in (reply.get("steps") or [])[:20]:
                try:
                    steps.append(validate_step(raw, for_automation=True))
                except PlanError as exc:
                    problems.append(str(exc))
            note = str(reply.get("note") or "") + (" Пропущено: " + "; ".join(problems) if problems else "")
            suggested_name = str(reply.get("name") or "")
            suggested_phrases = reply.get("phrases") or []
            if not steps:
                raise PlanError(note.strip() or "Не удалось составить ни одного шага из доступных действий")
        now = time.time()
        item = {
            "id": uuid.uuid4().hex,
            "name": (name.strip() or suggested_name.strip() or description[:40])[:80],
            "description": description,
            "steps": steps,
            "phrases": _clean_phrases(phrases if phrases else suggested_phrases),
            "schedule": _clean_schedule(schedule),
            "enabled": True,
            "note": note.strip()[:500],
            "created_at": now,
            "last_run": None,
            "last_result": None,
            "running": False,
        }
        self._items[item["id"]] = item
        self._save()
        self._storage.log("automation_created", id=item["id"], steps=len(steps))
        return item

    def update(self, sid: str, patch: dict) -> dict:
        item = self._require(sid)
        if "name" in patch:
            name = str(patch["name"] or "").strip()[:80]
            if not name:
                raise PlanError("Пустое название")
            item["name"] = name
        if "enabled" in patch:
            item["enabled"] = bool(patch["enabled"])
        if "phrases" in patch:
            item["phrases"] = _clean_phrases(patch["phrases"])
        if "schedule" in patch:
            item["schedule"] = _clean_schedule(patch["schedule"])
        if "steps" in patch:
            steps = [validate_step(s, for_automation=True) for s in (patch["steps"] or [])[:20]]
            if not steps:
                raise PlanError("В сценарии должен быть хотя бы один шаг")
            item["steps"] = steps
        self._save()
        return item

    def delete(self, sid: str) -> bool:
        if self._items.pop(sid, None) is None:
            return False
        self._save()
        return True

    # Running -------------------------------------------------------------------------------------

    def match_phrase(self, text: str) -> dict | None:
        key = normalize(re.sub(r"^\s*(?:сайфер\w*|сайфир\w*|сайф|саиф|сифер|cipher\w*|cypher|saif)[\s,!.]*", "", text, flags=re.IGNORECASE))
        if not key:
            return None
        for item in self._items.values():
            if not item["enabled"]:
                continue
            for p in item["phrases"]:
                if normalize(p) == key or normalize(f"запусти сценарий {p}") == key:
                    return item
            if key in (normalize(f"запусти сценарий {item['name']}"), normalize(f"сценарий {item['name']}")):
                return item
        return None

    def start(self, sid: str, reason: str = "manual") -> dict:
        item = self._require(sid)
        if item["running"]:
            raise PlanError("Сценарий уже выполняется")
        item["running"] = True
        self._running[sid] = asyncio.create_task(self._run(item, reason))
        return item

    def stop(self, sid: str) -> dict:
        item = self._require(sid)
        task = self._running.get(sid)
        if task and not task.done():
            task.cancel()
        return item

    async def _run(self, item: dict, reason: str) -> None:
        results = []
        ok = True
        try:
            for step in item["steps"]:
                try:
                    if step["action"] == "wait":
                        await asyncio.sleep(step["args"]["seconds"])
                        res = f"Подождал {step['args']['seconds']} с."
                    else:
                        res = await self._chat.exec_tool(step["action"], dict(step["args"]))
                    results.append({"title": step["title"], "ok": True, "result": str(res)[:500]})
                except ToolError as exc:
                    ok = False
                    results.append({"title": step["title"], "ok": False, "result": str(exc)[:500]})
                except Exception as exc:  # noqa: BLE001
                    ok = False
                    results.append({"title": step["title"], "ok": False, "result": f"Ошибка: {exc}"[:500]})
        except asyncio.CancelledError:
            ok = False
            results.append({"title": "Остановлено", "ok": False, "result": "Сценарий остановлен пользователем."})
        finally:
            item["running"] = False
            item["last_run"] = time.time()
            item["last_result"] = {"ok": ok, "reason": reason, "steps": results}
            self._running.pop(item["id"], None)
            self._save()
            self._storage.log("automation_run", id=item["id"], ok=ok, reason=reason)

    # Scheduler ------------------------------------------------------------------------------------

    def start_scheduler(self) -> None:
        if self._scheduler is None:
            self._scheduler = asyncio.create_task(self._schedule_loop())

    def shutdown(self) -> None:
        if self._scheduler:
            self._scheduler.cancel()
        for task in self._running.values():
            if not task.done():
                task.cancel()

    def due(self, now: dt.datetime) -> list[dict]:
        hhmm = f"{now:%H:%M}"
        out = []
        for item in self._items.values():
            sch = item.get("schedule")
            if item["enabled"] and sch and sch["time"] == hhmm and now.weekday() in sch["days"]:
                key = f"{item['id']}:{now:%Y-%m-%d %H:%M}"
                if key not in self._fired:
                    self._fired.add(key)
                    out.append(item)
        return out

    async def _schedule_loop(self) -> None:
        while True:
            try:
                for item in self.due(dt.datetime.now()):
                    if not item["running"]:
                        self.start(item["id"], "schedule")
                if len(self._fired) > 1000:
                    self._fired.clear()
            except Exception as exc:  # noqa: BLE001
                log.warning("scheduler error: %s", exc)
            await asyncio.sleep(15)
