"""The fixed set of actions that Agent Mode and Automation scenarios may use (0.6).

Plans produced by the model are validated against this list: unknown actions or malformed arguments are
rejected, nothing outside it can run (no shell, no scripts, no keyboard/mouse injection). Actions that can
lose the user's work need an explicit confirmation; powering off the PC is not available here at all.
"""

from __future__ import annotations

import json
import re
from dataclasses import dataclass


@dataclass(frozen=True)
class Action:
    name: str
    title: str
    args: dict[str, type]
    hint: str
    confirm: bool = False
    automation: bool = True  # also allowed in saved scenarios


ACTIONS: dict[str, Action] = {a.name: a for a in (
    Action("operator_windows", "Operator: окна", {}, "список окон для UI Automation", automation=False),
    Action("operator_inspect", "Operator: элементы окна", {"window": str, "query": str}, "посмотреть элементы одного окна (полный заголовок из operator_windows; query — необязательная часть названия нужного элемента для больших окон); сначала обязательно этот шаг, затем отдельный раунд планирования с полученными target", automation=False),
    Action("operator_read", "Operator: чтение документа", {"target": str}, "прочитать текст элемента по target из operator_inspect", automation=False),
    Action("operator_invoke", "Operator: нажатие", {"target": str}, "нажать кнопку по target из последнего operator_inspect; после изменения нужно новое наблюдение", confirm=True, automation=False),
    Action("operator_set_value", "Operator: ввод текста", {"target": str, "text": str}, "заменить текст поля по target из последнего operator_inspect", confirm=True, automation=False),
    Action("operator_select", "Operator: выбор", {"target": str}, "выбрать пункт по target из последнего operator_inspect", confirm=True, automation=False),
    Action("launch_app", "Запуск приложения", {"name": str}, "запустить программу или открыть стандартную папку по названию"),
    Action("open_url", "Открыть сайт", {"url": str}, "открыть сайт: адрес или название (youtube, вк, gmail)"),
    Action("web_search", "Поиск", {"query": str, "engine": str},
           "открыть поиск; engine: google|yandex|youtube|wikipedia|maps"),
    Action("open_file", "Открыть файл/папку", {"path": str}, "открыть файл или папку (загрузки, документы, рабочий стол)"),
    Action("set_volume", "Громкость", {"level": int}, "установить громкость 0-100"),
    Action("change_volume", "Громкость", {"delta": int}, "изменить громкость на delta процентов"),
    Action("set_mute", "Звук", {"muted": bool}, "выключить (true) или включить (false) звук"),
    Action("media_control", "Медиа", {"action": str}, "музыка: play_pause|next|previous|stop"),
    Action("minimize_all", "Свернуть окна", {}, "свернуть все окна"),
    Action("focus_window", "Переключить окно", {"title": str}, "переключиться на окно по части заголовка"),
    Action("list_windows", "Список окон", {}, "узнать, какие окна открыты", automation=False),
    Action("get_system_info", "Состояние ПК", {}, "загрузка процессора, памяти, диска, батарея", automation=False),
    Action("get_volume", "Громкость", {}, "узнать текущую громкость", automation=False),
    Action("look_at_screen", "Взгляд на экран", {"question": str}, "сделать снимок экрана и ответить на вопрос о нём",
           automation=False),
    Action("read_screen_text", "Текст с экрана", {}, "распознать текст на экране", automation=False),
    Action("watch_window", "Дозор окна", {"action": str, "kind": str, "text": str},
           "ждать изменения активного окна и сказать один раз; action: start|cancel|status, "
           "kind: text|closed|error, text — слово, которое должно появиться. Только чтение, без нажатий",
           automation=False),
    Action("web_research", "Поиск в интернете", {"query": str, "mode": str},
           "найти информацию в интернете и пересказать; mode: summary|compare", automation=False),
    Action("recall", "Память", {"query": str}, "найти факты в памяти", automation=False),
    Action("remember", "Запомнить", {"text": str}, "сохранить факт в память"),
    Action("home_control", "Умный дом", {"target": str, "action": str, "value": int},
           "управлять устройством умного дома: target — название, action: turn_on|turn_off|toggle|open|close|"
           "set_temperature|brightness|start|dock, value — число для температуры/яркости"),
    Action("bluetooth", "Bluetooth", {"on": bool}, "включить (true) или выключить (false) Bluetooth"),
    Action("lock_computer", "Блокировка ПК", {}, "заблокировать компьютер"),
    Action("wait", "Пауза", {"seconds": int}, "подождать N секунд (1-600), например пока программа запустится"),
    Action("close_app", "Закрыть приложение", {"name": str}, "закрыть программу (нужно подтверждение)", confirm=True,
           automation=False),
    Action("close_window", "Закрыть окно", {"title": str}, "закрыть окно (нужно подтверждение)", confirm=True,
           automation=False),
)}

MAX_WAIT = 600


class PlanError(ValueError):
    pass


def describe(for_automation: bool = False) -> str:
    lines = []
    for a in ACTIONS.values():
        if for_automation and not a.automation:
            continue
        args = ", ".join(f"{k}: {t.__name__}" for k, t in a.args.items()) or "—"
        lines.append(f"- {a.name}({args}) — {a.hint}")
    return "\n".join(lines)


def validate_step(raw: dict, for_automation: bool = False) -> dict:
    """Return a clean step {"action", "args", "title"} or raise PlanError."""
    if not isinstance(raw, dict):
        raise PlanError("шаг должен быть объектом")
    name = str(raw.get("action") or raw.get("tool") or "").strip()
    action = ACTIONS.get(name)
    if action is None or (for_automation and not action.automation):
        raise PlanError(f"действие «{name}» недоступно")
    src = raw.get("args") if isinstance(raw.get("args"), dict) else {}
    args: dict = {}
    for key, typ in action.args.items():
        if key not in src:
            if name == "watch_window" and key in ("kind", "text"):
                continue
            if key in ("engine", "mode", "value"):
                continue
            if name == "operator_inspect" and key == "query":
                continue
            raise PlanError(f"{name}: не указан параметр {key}")
        value = src[key]
        try:
            if typ is bool:
                value = value if isinstance(value, bool) else str(value).lower() in ("1", "true", "да", "yes")
            elif typ is int:
                value = int(value)
            else:
                value = str(value)[:12000] if key == "text" and name == "operator_set_value" else str(value).strip()[:500]
        except (TypeError, ValueError) as exc:
            raise PlanError(f"{name}: неверное значение {key}") from exc
        args[key] = value
    if name == "wait":
        args["seconds"] = max(1, min(MAX_WAIT, args["seconds"]))
    if name == "set_volume":
        args["level"] = max(0, min(100, args["level"]))
    if name == "media_control" and args["action"] not in ("play_pause", "next", "previous", "stop"):
        raise PlanError("media_control: неизвестное действие")
    if name == "home_control" and args["action"] not in ("turn_on", "turn_off", "toggle", "open", "close", "stop",
                                                         "set_temperature", "brightness", "start", "dock", "lock"):
        raise PlanError("home_control: недопустимое действие (отпирание замков — только вручную)")
    if name == "web_research" and args.get("mode", "summary") not in ("summary", "compare"):
        args["mode"] = "summary"
    if name == "web_search" and args.get("engine", "google") not in ("google", "yandex", "youtube", "wikipedia", "maps"):
        args["engine"] = "google"
    title = str(raw.get("title") or "").strip()[:160] or action.title
    return {"action": name, "args": args, "title": title}


def parse_json(text: str):
    """Extract the first JSON object/array from a model reply (handles ```json fences and chatter)."""
    t = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.+?)```", t, re.DOTALL)
    if fence:
        t = fence.group(1).strip()
    for opener, closer in (("{", "}"), ("[", "]")):
        start = t.find(opener)
        end = t.rfind(closer)
        if start != -1 and end > start:
            try:
                return json.loads(t[start:end + 1])
            except ValueError:
                continue
    raise PlanError("модель вернула ответ не в формате JSON")
