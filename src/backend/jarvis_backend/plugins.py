"""Plugins (0.8): extensions with explicit permissions that can be disabled at any time.

A plugin is a declarative JSON manifest — it contains no executable code. It can add:
  * voice/chat commands made of built-in actions (phrases → steps),
  * buttons on the Plugins page,
  * site and app shortcuts for "открой …",
  * extra instructions for the assistant.
Every step is checked against brain/actions.py AND against the permissions the user saw and accepted at
install time. Closing apps, shutting down the PC, shell commands and scripts are impossible by design.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import time
from pathlib import Path

from .brain.actions import PlanError, validate_step
from .tools import ToolError
from .tools.catalog import normalize

log = logging.getLogger("jarvis.plugins")

PERMISSIONS: dict[str, dict] = {
    "apps": {"title": "Запуск программ и открытие папок", "actions": {"launch_app", "open_file", "focus_window", "minimize_all"}},
    "web": {"title": "Открытие сайтов и поиска в браузере", "actions": {"open_url", "web_search"}},
    "media": {"title": "Звук и музыка (громкость, пауза, треки)", "actions": {"media_control", "set_volume", "change_volume", "set_mute"}},
    "internet": {"title": "Поиск и чтение сайтов ассистентом", "actions": {"web_research"}},
    "screen": {"title": "Снимок и чтение экрана", "actions": {"look_at_screen", "read_screen_text"}},
    "memory": {"title": "Чтение и запись памяти Cypher", "actions": {"remember", "recall"}},
    "system": {"title": "Блокировка компьютера", "actions": {"lock_computer"}},
    "smarthome": {"title": "Управление умным домом и Bluetooth", "actions": {"home_control", "bluetooth"}},
    "assistant": {"title": "Дополнительные инструкции для ассистента", "actions": set()},
}
ALWAYS = {"wait"}
MAX_MANIFEST = 200_000
_ID = re.compile(r"^[a-z0-9][a-z0-9._-]{1,63}$")
CATALOG_DIR = Path(__file__).parent / "plugins_catalog"


class PluginError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _text(v, limit: int) -> str:
    return " ".join(str(v or "").split())[:limit]


def validate_manifest(raw) -> dict:
    """Normalise a manifest or raise PluginError explaining what is wrong."""
    if isinstance(raw, (str, bytes)):
        if len(raw) > MAX_MANIFEST:
            raise PluginError("too_big", "Файл плагина слишком большой")
        try:
            raw = json.loads(raw)
        except ValueError as exc:
            raise PluginError("bad_json", f"Файл плагина — не корректный JSON: {exc}") from exc
    if not isinstance(raw, dict):
        raise PluginError("bad_manifest", "Плагин должен быть JSON-объектом")
    pid = str(raw.get("id") or "").strip().lower()
    if not _ID.match(pid):
        raise PluginError("bad_id", "id плагина: латинские буквы, цифры, «.», «-», «_» (2–64 символа)")
    name = _text(raw.get("name"), 60)
    if not name:
        raise PluginError("bad_name", "У плагина нет названия (name)")
    perms = []
    for p in raw.get("permissions") or []:
        p = str(p).strip().lower()
        if p not in PERMISSIONS:
            raise PluginError("bad_permission", f"Неизвестное разрешение «{p}». Доступны: {', '.join(PERMISSIONS)}")
        if p not in perms:
            perms.append(p)
    allowed = set(ALWAYS)
    for p in perms:
        allowed |= PERMISSIONS[p]["actions"]

    def steps_of(items, where: str) -> list[dict]:
        out = []
        for i, s in enumerate((items or [])[:20], 1):
            try:
                step = validate_step(s, for_automation=False)
            except PlanError as exc:
                raise PluginError("bad_step", f"{where}, шаг {i}: {exc}") from exc
            if step["action"] not in allowed:
                need = next((k for k, v in PERMISSIONS.items() if step["action"] in v["actions"]), None)
                if need is None:
                    raise PluginError("permission", f"{where}, шаг {i}: действие «{step['action']}» недоступно для плагинов")
                raise PluginError("permission", f"{where}, шаг {i}: действие «{step['action']}» требует разрешения "
                                                f"«{need}», которого нет в permissions")
            out.append(step)
        if not out:
            raise PluginError("bad_step", f"{where}: нет шагов")
        return out

    commands = []
    for i, c in enumerate((raw.get("commands") or [])[:30], 1):
        if not isinstance(c, dict):
            raise PluginError("bad_command", f"Команда {i}: должна быть объектом")
        phrases = [p for p in (_text(x, 80) for x in (c.get("phrases") or [])[:8]) if normalize(p)]
        commands.append({
            "title": _text(c.get("title"), 80) or (phrases[0] if phrases else f"Команда {i}"),
            "phrases": phrases,
            "reply": _text(c.get("reply"), 300),
            "button": bool(c.get("button", True)),
            "steps": steps_of(c.get("steps"), f"Команда {i}"),
        })
    sites = {}
    if raw.get("sites"):
        if "web" not in perms:
            raise PluginError("permission", "Ярлыки сайтов (sites) требуют разрешения «web»")
        for alias, url in list(dict(raw["sites"]).items())[:50]:
            url = str(url).strip()
            if not url.lower().startswith(("http://", "https://")) or not normalize(str(alias)):
                raise PluginError("bad_site", f"Ярлык «{alias}»: нужен адрес http(s)://")
            sites[_text(alias, 60)] = url[:500]
    apps = {}
    if raw.get("apps"):
        if "apps" not in perms:
            raise PluginError("permission", "Ярлыки программ (apps) требуют разрешения «apps»")
        for alias, target in list(dict(raw["apps"]).items())[:50]:
            target = str(target).strip()
            if not target or not normalize(str(alias)):
                raise PluginError("bad_app", f"Ярлык программы «{alias}» пустой")
            is_path = "\\" in target or "/" in target or ":" in target
            if re.search(r"[|&;<>`\"]", target) or (is_path and not target.lower().endswith((".exe", ".lnk", ".url"))) \
                    or (not is_path and "." in target and not target.lower().endswith(".exe")):
                raise PluginError("bad_app", f"Ярлык «{alias}»: можно указывать только название программы или путь к .exe/.lnk/.url")
            apps[_text(alias, 60)] = target[:500]
    instructions = _text(raw.get("instructions"), 2000)
    if instructions and "assistant" not in perms:
        raise PluginError("permission", "Инструкции для ассистента требуют разрешения «assistant»")
    if not (commands or sites or apps or instructions):
        raise PluginError("empty", "Плагин ничего не добавляет: нет commands, sites, apps или instructions")
    return {
        "id": pid, "name": name, "version": _text(raw.get("version"), 20) or "1.0",
        "author": _text(raw.get("author"), 60), "description": _text(raw.get("description"), 500),
        "permissions": perms, "commands": commands, "sites": sites, "apps": apps, "instructions": instructions,
    }


def describe_permissions(perms: list[str]) -> list[dict]:
    return [{"id": p, "title": PERMISSIONS[p]["title"]} for p in perms]


class PluginService:
    def __init__(self, data_dir: Path, chat, storage):
        self._dir = data_dir / "plugins"
        self._dir.mkdir(parents=True, exist_ok=True)
        self._state_path = data_dir / "plugins.json"
        self._chat = chat
        self._storage = storage
        self._plugins: dict[str, dict] = {}
        self._state: dict[str, dict] = {}
        self._running: set[str] = set()
        self._load()

    def _load(self) -> None:
        try:
            self._state = json.loads(self._state_path.read_text("utf-8"))
        except (OSError, ValueError):
            self._state = {}
        for f in self._dir.glob("*.json"):
            try:
                m = validate_manifest(f.read_text("utf-8"))
            except (PluginError, OSError) as exc:
                log.warning("plugin %s skipped: %s", f.name, getattr(exc, "message", exc))
                continue
            self._plugins[m["id"]] = m
            self._state.setdefault(m["id"], {"enabled": True, "installed_at": time.time()})

    def _save_state(self) -> None:
        tmp = self._state_path.with_suffix(".tmp")
        tmp.write_text(json.dumps(self._state, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(self._state_path)

    # Catalog / listing ----------------------------------------------------------------------------

    @staticmethod
    def catalog() -> list[dict]:
        out = []
        for f in sorted(CATALOG_DIR.glob("*.json")):
            try:
                m = validate_manifest(f.read_text("utf-8"))
            except (PluginError, OSError) as exc:
                log.warning("catalog plugin %s invalid: %s", f.name, getattr(exc, "message", exc))
                continue
            out.append(m)
        return out

    def _public(self, m: dict) -> dict:
        st = self._state.get(m["id"], {})
        return {**m, "enabled": bool(st.get("enabled")), "installed_at": st.get("installed_at"),
                "last_run": st.get("last_run"), "permission_titles": describe_permissions(m["permissions"])}

    def list(self) -> dict:
        installed = [self._public(m) for m in sorted(self._plugins.values(), key=lambda m: m["name"])]
        catalog = [{**m, "installed": m["id"] in self._plugins, "permission_titles": describe_permissions(m["permissions"])}
                   for m in self.catalog()]
        return {"installed": installed, "catalog": catalog, "permissions": {k: v["title"] for k, v in PERMISSIONS.items()}}

    # Install / manage ------------------------------------------------------------------------------

    def preview(self, manifest) -> dict:
        m = validate_manifest(manifest)
        return {**m, "permission_titles": describe_permissions(m["permissions"]), "update": m["id"] in self._plugins}

    def install(self, manifest=None, catalog_id: str | None = None) -> dict:
        if catalog_id:
            m = next((c for c in self.catalog() if c["id"] == catalog_id), None)
            if m is None:
                raise PluginError("not_found", "Плагин не найден в каталоге", 404)
        else:
            m = validate_manifest(manifest)
        (self._dir / f"{m['id']}.json").write_text(json.dumps(m, ensure_ascii=False, indent=1), "utf-8")
        self._plugins[m["id"]] = m
        prev = self._state.get(m["id"], {})
        self._state[m["id"]] = {**prev, "enabled": True, "installed_at": time.time()}
        self._save_state()
        self._storage.log("plugin_installed", id=m["id"], permissions=m["permissions"])
        return self._public(m)

    def set_enabled(self, pid: str, enabled: bool) -> dict:
        m = self._require(pid)
        self._state.setdefault(pid, {})["enabled"] = bool(enabled)
        self._save_state()
        self._storage.log("plugin_toggled", id=pid, enabled=bool(enabled))
        return self._public(m)

    def remove(self, pid: str) -> bool:
        if pid not in self._plugins:
            return False
        self._plugins.pop(pid)
        self._state.pop(pid, None)
        (self._dir / f"{pid}.json").unlink(missing_ok=True)
        self._save_state()
        self._storage.log("plugin_removed", id=pid)
        return True

    def _require(self, pid: str) -> dict:
        m = self._plugins.get(pid)
        if m is None:
            raise PluginError("not_found", "Плагин не установлен", 404)
        return m

    def _enabled(self) -> list[dict]:
        return [m for m in self._plugins.values() if self._state.get(m["id"], {}).get("enabled")]

    # Integration with chat ---------------------------------------------------------------------------

    def match_phrase(self, text: str) -> tuple[dict, int] | None:
        key = normalize(re.sub(r"^\s*(?:сайфер\w*|сайфир\w*|сайф|саиф|сифер|cipher\w*|cypher|saif)[\s,!.]*", "", text, flags=re.IGNORECASE))
        if not key:
            return None
        for m in self._enabled():
            for i, c in enumerate(m["commands"]):
                if any(normalize(p) == key for p in c["phrases"]):
                    return m, i
        return None

    def resolve_alias(self, target: str) -> tuple[str, dict] | None:
        """Plugin shortcuts for "открой …": returns (tool, args)."""
        key = normalize(target)
        if not key:
            return None
        for m in self._enabled():
            for alias, url in m["sites"].items():
                if normalize(alias) == key:
                    return "open_url", {"url": url}
            for alias, app in m["apps"].items():
                if normalize(alias) == key:
                    return "launch_app", {"name": app}
        return None

    def instructions(self) -> list[str]:
        return [f"[{m['name']}] {m['instructions']}" for m in self._enabled()
                if m["instructions"] and "assistant" in m["permissions"]]

    async def run(self, pid: str, index: int, reason: str = "button") -> dict:
        m = self._require(pid)
        if not self._state.get(pid, {}).get("enabled"):
            raise PluginError("disabled", "Плагин выключен")
        if not 0 <= index < len(m["commands"]):
            raise PluginError("not_found", "Команда не найдена", 404)
        key = f"{pid}:{index}"
        if key in self._running:
            raise PluginError("busy", "Команда уже выполняется")
        cmd = m["commands"][index]
        allowed = set(ALWAYS).union(*(PERMISSIONS[p]["actions"] for p in m["permissions"]))
        self._running.add(key)
        results, ok = [], True
        try:
            for step in cmd["steps"]:
                if step["action"] not in allowed:  # re-checked at run time
                    raise PluginError("permission", f"Нет разрешения на «{step['action']}»")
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
        finally:
            self._running.discard(key)
            self._state.setdefault(pid, {})["last_run"] = {"at": time.time(), "command": cmd["title"], "ok": ok}
            self._save_state()
            self._storage.log("plugin_command", id=pid, command=index, ok=ok, reason=reason)
        reply = cmd["reply"] if ok and cmd["reply"] else "; ".join(r["result"] for r in results)
        return {"ok": ok, "reply": reply or "Готово.", "steps": results}
