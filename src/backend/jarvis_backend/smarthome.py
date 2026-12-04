"""Smart home (0.9): Home Assistant integration and Bluetooth on Windows.

Home Assistant: the user enters the address of their Home Assistant and a long-lived access token
(Profile → Security → Long-lived access tokens). The token is kept in the encrypted secret store.
Only common device types can be controlled; unlocking a lock needs an explicit confirmation.

Bluetooth: the Bluetooth radio can be switched on/off (Windows Radio API) and paired devices are listed.
"""

from __future__ import annotations

import asyncio
import json
import logging
import re
import subprocess
import sys
import time
from collections import Counter

import httpx

from .memory import _cosine, _features
from .tools.catalog import normalize

log = logging.getLogger("cipherion.smarthome")

CONTROL_DOMAINS = {"light", "switch", "fan", "cover", "climate", "media_player", "scene", "script", "input_boolean",
                   "lock", "vacuum", "humidifier"}
READ_DOMAINS = {"sensor", "binary_sensor", "weather"}
DOMAIN_RU = {"light": "Свет", "switch": "Розетки и выключатели", "fan": "Вентиляторы", "cover": "Шторы и ворота",
             "climate": "Климат", "media_player": "Медиа", "scene": "Сцены", "script": "Скрипты",
             "input_boolean": "Переключатели", "lock": "Замки", "vacuum": "Пылесосы", "humidifier": "Увлажнители",
             "sensor": "Датчики", "binary_sensor": "Датчики", "weather": "Погода"}
ACTIONS = {
    "turn_on": {"light", "switch", "fan", "media_player", "input_boolean", "humidifier", "scene", "script", "climate"},
    "turn_off": {"light", "switch", "fan", "media_player", "input_boolean", "humidifier", "climate"},
    "toggle": {"light", "switch", "fan", "input_boolean", "media_player"},
    "open": {"cover"}, "close": {"cover"}, "stop": {"cover"},
    "set_temperature": {"climate"}, "brightness": {"light"},
    "play_pause": {"media_player"}, "volume": {"media_player"},
    "lock": {"lock"}, "unlock": {"lock"},
    "start": {"vacuum"}, "dock": {"vacuum"},
}
_SERVICE = {
    ("cover", "open"): ("cover", "open_cover"), ("cover", "close"): ("cover", "close_cover"),
    ("cover", "stop"): ("cover", "stop_cover"), ("climate", "set_temperature"): ("climate", "set_temperature"),
    ("light", "brightness"): ("light", "turn_on"), ("media_player", "play_pause"): ("media_player", "media_play_pause"),
    ("media_player", "volume"): ("media_player", "volume_set"), ("lock", "lock"): ("lock", "lock"),
    ("lock", "unlock"): ("lock", "unlock"), ("vacuum", "start"): ("vacuum", "start"),
    ("vacuum", "dock"): ("vacuum", "return_to_base"),
}
ACTION_RU = {"turn_on": "включаю", "turn_off": "выключаю", "toggle": "переключаю", "open": "открываю", "close": "закрываю",
             "stop": "останавливаю", "set_temperature": "ставлю температуру", "brightness": "ставлю яркость",
             "play_pause": "пауза/воспроизведение", "volume": "громкость", "lock": "запираю", "unlock": "отпираю",
             "start": "запускаю уборку", "dock": "отправляю на базу"}


class HomeError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


# --- Voice phrases ------------------------------------------------------------------------------------

_FILLER = re.compile(r"\b(пожалуйста|в|во|на|у|мне|дома|доме|комнате|свет|лампу|лампочку|лампы|устройство)\b", re.I)
_PATTERNS: list[tuple[re.Pattern, str]] = [
    (re.compile(r"^(?:активируй|включи|запусти)\s+сцену\s+(.+)$", re.I), "scene"),
    (re.compile(r"^(?:поставь|сделай|установи)\s+(?:температуру\s+)?(.+?)\s+(?:на\s+)?(\d{1,2})\s*(?:градус\w*)?$", re.I), "set_temperature"),
    (re.compile(r"^(?:температуру|температура)\s+(.+?)\s+(?:на\s+)?(\d{1,2})\s*(?:градус\w*)?$", re.I), "set_temperature"),
    (re.compile(r"^(?:яркость|сделай яркость)\s+(.+?)\s+(?:на\s+)?(\d{1,3})\s*%?$", re.I), "brightness"),
    (re.compile(r"^(?:включи|зажги|запусти)\s+(.+)$", re.I), "turn_on"),
    (re.compile(r"^(?:выключи|погаси|отключи)\s+(.+)$", re.I), "turn_off"),
    (re.compile(r"^(?:открой|подними)\s+(.+)$", re.I), "open"),
    (re.compile(r"^(?:закрой|опусти)\s+(.+)$", re.I), "close"),
    (re.compile(r"^(?:запри|закрой замок|заблокируй)\s+(.+)$", re.I), "lock"),
]
_READ = re.compile(r"^(?:какая|сколько)\s+(?:сейчас\s+)?(?:температура|влажность|градусов)\s+(.+)$", re.I)
_STATUS = re.compile(r"^(?:что включено дома|что включено|статус (?:умного )?дома|умный дом статус)$", re.I)


def _key(text: str) -> Counter:
    return _features(_FILLER.sub(" ", text))


class SmartHome:
    def __init__(self, settings, secrets, storage):
        self._settings = settings
        self._secrets = secrets
        self._storage = storage
        self._entities: list[dict] = []
        self._loaded = 0.0
        self._error = ""
        self._task: asyncio.Task | None = None
        self.transport_factory = lambda: None  # tests inject httpx.MockTransport

    # Config -------------------------------------------------------------------------------------------

    def _cfg(self) -> tuple[str, str]:
        url = (self._settings.get().smarthome.url or "").strip().rstrip("/")
        token = self._secrets.get("home_assistant_token") or ""
        return url, token

    @property
    def configured(self) -> bool:
        url, token = self._cfg()
        return bool(url and token)

    def _client(self) -> httpx.AsyncClient:
        url, token = self._cfg()
        return httpx.AsyncClient(base_url=url, transport=self.transport_factory(), timeout=httpx.Timeout(10.0, connect=5.0),
                                 headers={"Authorization": f"Bearer {token}", "Content-Type": "application/json"})

    async def configure(self, url: str, token: str | None) -> dict:
        url = (url or "").strip().rstrip("/")
        if url and not re.match(r"^https?://[^\s/]+", url):
            raise HomeError("bad_url", "Адрес должен начинаться с http:// или https://, например http://homeassistant.local:8123")
        self._settings.update({"smarthome": {"url": url}})
        if token:
            self._secrets.set("home_assistant_token", token.strip())
        self._entities, self._loaded, self._error = [], 0.0, ""
        if not url:
            return await self.status()
        await self.refresh()
        self._storage.log("smarthome_configured")
        return await self.status()

    # Home Assistant --------------------------------------------------------------------------------------

    async def refresh(self) -> list[dict]:
        if not self.configured:
            raise HomeError("not_configured", "Умный дом не подключён: укажите адрес Home Assistant и токен", 409)
        try:
            async with self._client() as c:
                r = await c.get("/api/states")
        except httpx.HTTPError as exc:
            self._error = f"Home Assistant недоступен: {exc.__class__.__name__}"
            raise HomeError("unavailable", self._error, 502) from exc
        if r.status_code == 401:
            self._error = "Неверный токен Home Assistant"
            raise HomeError("auth", self._error, 401)
        if r.status_code >= 400:
            self._error = f"Home Assistant ответил ошибкой {r.status_code}"
            raise HomeError("ha_error", self._error, 502)
        items = []
        for st in r.json():
            eid = str(st.get("entity_id", ""))
            domain = eid.split(".", 1)[0]
            if domain not in CONTROL_DOMAINS | READ_DOMAINS:
                continue
            attrs = st.get("attributes") or {}
            items.append({
                "entity_id": eid, "domain": domain, "name": str(attrs.get("friendly_name") or eid),
                "state": str(st.get("state")),
                "attrs": {k: attrs[k] for k in ("brightness", "temperature", "current_temperature", "unit_of_measurement",
                                                 "device_class", "volume_level", "min_temp", "max_temp", "hvac_action")
                          if k in attrs},
            })
        items.sort(key=lambda e: (e["domain"], e["name"].lower()))
        self._entities, self._loaded, self._error = items, time.time(), ""
        return items

    async def entities(self, max_age: float = 20.0) -> list[dict]:
        if not self._entities or time.time() - self._loaded > max_age:
            await self.refresh()
        return self._entities

    async def status(self) -> dict:
        url, token = self._cfg()
        out = {"url": url, "token_set": bool(token), "configured": self.configured, "error": "", "entities": [],
               "domains": DOMAIN_RU}
        if self.configured:
            try:
                out["entities"] = await self.entities()
            except HomeError as exc:
                out["error"] = exc.message
        return out

    def find(self, target: str, action: str | None = None) -> tuple[dict | None, float]:
        """Best entity for a spoken name ("свет в спальне" → light.bedroom)."""
        if target.startswith(("light.", "switch.", "cover.", "climate.", "scene.", "script.", "fan.", "lock.",
                              "media_player.", "input_boolean.", "vacuum.", "sensor.", "binary_sensor.", "humidifier.")):
            hit = next((e for e in self._entities if e["entity_id"] == target), None)
            return hit, 1.0 if hit else 0.0
        q = _key(target)
        wants_light = bool(re.search(r"\b(свет|ламп|люстр|светильник|подсветк)", target, re.I))
        best, best_score = None, 0.0
        for e in self._entities:
            if action and e["domain"] not in ACTIONS.get(action, set()) and not (action == "read"):
                continue
            score = _cosine(q, _key(e["name"])) if q else 0.0
            if normalize(e["name"]) == normalize(target):
                score = 1.0
            if wants_light and e["domain"] == "light":
                score += 0.15
            if score > best_score:
                best, best_score = e, score
        return best, best_score

    async def control(self, target: str, action: str, value=None, confirmed: bool = False) -> str:
        if action not in ACTIONS:
            raise HomeError("bad_action", f"Неизвестное действие: {action}")
        await self.entities()
        ent, score = self.find(target, action)
        if ent is None or score < 0.35:
            raise HomeError("not_found", f"Не нашёл в умном доме устройство «{target}» для действия «{ACTION_RU[action]}»", 404)
        domain = ent["domain"]
        if domain not in ACTIONS[action]:
            raise HomeError("bad_action", f"«{ent['name']}» не поддерживает это действие")
        if action == "unlock" and not confirmed:
            raise HomeError("confirm", f"Отпереть «{ent['name']}»? Это действие нужно подтвердить.", 409)
        svc_domain, service = _SERVICE.get((domain, action), (domain if domain not in ("scene", "script") else domain,
                                                              "turn_on" if action in ("turn_on",) else action))
        if domain in ("scene", "script"):
            svc_domain, service = domain, "turn_on"
        data: dict = {"entity_id": ent["entity_id"]}
        if action == "set_temperature":
            t = float(value)
            if not 5 <= t <= 35:
                raise HomeError("bad_value", "Температура должна быть от 5 до 35 °C")
            data["temperature"] = t
        elif action == "brightness":
            data["brightness_pct"] = max(1, min(100, int(value)))
        elif action == "volume":
            data["volume_level"] = max(0, min(100, int(value))) / 100
        try:
            async with self._client() as c:
                r = await c.post(f"/api/services/{svc_domain}/{service}", json=data)
        except httpx.HTTPError as exc:
            raise HomeError("unavailable", f"Home Assistant недоступен: {exc.__class__.__name__}", 502) from exc
        if r.status_code >= 400:
            raise HomeError("ha_error", f"Home Assistant не выполнил команду ({r.status_code}): {r.text[:200]}", 502)
        self._loaded = 0.0  # state changed — reload next time
        self._storage.log("smarthome_control", entity=ent["entity_id"], op=action)
        extra = {"set_temperature": f" {value}°", "brightness": f" {value}%", "volume": f" {value}%"}.get(action, "")
        return f"{ACTION_RU[action].capitalize()}{extra}: {ent['name']}."

    async def read(self, target: str) -> str:
        await self.entities()
        ent, score = self.find(target, "read")
        cands = [e for e in self._entities if e["domain"] in ("sensor", "climate", "weather")]
        if ent is None or ent not in cands or score < 0.3:
            best = max(cands, key=lambda e: _cosine(_key(target), _key(e["name"])), default=None)
            if best is None or _cosine(_key(target), _key(best["name"])) < 0.3:
                raise HomeError("not_found", f"Не нашёл датчик «{target}»", 404)
            ent = best
        a = ent["attrs"]
        if ent["domain"] == "climate":
            return f"{ent['name']}: сейчас {a.get('current_temperature', '?')}°, установлено {a.get('temperature', '?')}°."
        return f"{ent['name']}: {ent['state']} {a.get('unit_of_measurement', '')}".strip() + "."

    async def summary(self) -> str:
        await self.entities()
        on = [e["name"] for e in self._entities if e["domain"] in ("light", "switch", "fan", "media_player", "input_boolean")
              and e["state"] in ("on", "playing")]
        return ("Сейчас включено: " + ", ".join(on) + ".") if on else "Все свет и устройства выключены."

    def match_text(self, text: str) -> tuple[str, dict] | None:
        """Recognise a smart-home phrase using the cached device list (only when it clearly names a device)."""
        if not self._entities:
            return None
        t = text.strip().rstrip(".!?")
        if _STATUS.match(t):
            return "home_status", {}
        m = _READ.match(t)
        if m:
            return "home_read", {"target": m.group(1)}
        for pattern, action in _PATTERNS:
            m = pattern.match(t)
            if not m:
                continue
            target = m.group(1)
            value = m.group(2) if m.lastindex and m.lastindex >= 2 else None
            ent, score = self.find(target, action if action != "scene" else "turn_on")
            if action == "scene":
                ent = next((e for e in self._entities if e["domain"] == "scene"
                            and _cosine(_key(target), _key(e["name"])) >= 0.35), None)
                if ent:
                    return "home_control", {"target": ent["entity_id"], "action": "turn_on"}
                return None
            if ent is not None and score >= 0.45:
                args = {"target": ent["entity_id"], "action": action}
                if value is not None:
                    args["value"] = int(value)
                return "home_control", args
            return None
        return None

    def start_background(self) -> None:
        if self._task is None:
            self._task = asyncio.create_task(self._loop())

    def shutdown(self) -> None:
        if self._task:
            self._task.cancel()

    async def _loop(self) -> None:
        while True:
            if self.configured:
                try:
                    await self.refresh()
                except HomeError:
                    pass
            await asyncio.sleep(60)


# --- Bluetooth (Windows) ---------------------------------------------------------------------------------

_RADIO_PS = r"""
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Add-Type -AssemblyName System.Runtime.WindowsRuntime
$asTask = ([System.WindowsRuntimeSystemExtensions].GetMethods() | Where-Object {
  $_.Name -eq 'AsTask' -and $_.GetParameters().Count -eq 1 -and
  $_.GetParameters()[0].ParameterType.Name -eq 'IAsyncOperation`1' })[0]
function Await($op, [Type]$type) { $t = $asTask.MakeGenericMethod($type).Invoke($null, @($op)); $null = $t.Wait(-1); $t.Result }
$null = [Windows.Devices.Radios.Radio, Windows.System.Devices, ContentType = WindowsRuntime]
$null = Await ([Windows.Devices.Radios.Radio]::RequestAccessAsync()) ([Windows.Devices.Radios.RadioAccessStatus])
$radios = Await ([Windows.Devices.Radios.Radio]::GetRadiosAsync()) ([System.Collections.Generic.IReadOnlyList[Windows.Devices.Radios.Radio]])
$bt = $radios | Where-Object { $_.Kind -eq 'Bluetooth' } | Select-Object -First 1
if ($bt -eq $null) { Write-Output 'NONE'; exit 0 }
if ($env:CIPHERION_BT -eq 'On' -or $env:CIPHERION_BT -eq 'Off') {
  $res = Await ($bt.SetStateAsync($env:CIPHERION_BT)) ([Windows.Devices.Radios.RadioAccessStatus])
  Write-Output ('SET:' + $res)
}
Write-Output ('STATE:' + $bt.State)
"""

_DEVICES_PS = r"""
[Console]::OutputEncoding = [Text.Encoding]::UTF8
Get-PnpDevice -Class Bluetooth -ErrorAction SilentlyContinue |
  Where-Object { $_.FriendlyName -and ($_.InstanceId -like 'BTHENUM\DEV_*' -or $_.InstanceId -like 'BTHLE\DEV_*') } |
  Select-Object FriendlyName, Status | ConvertTo-Json -Compress
"""


def _ps(script: str, env: dict | None = None, timeout: int = 20) -> str:
    import os
    res = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-ExecutionPolicy", "Bypass", "-Command", script],
                         capture_output=True, timeout=timeout, creationflags=0x08000000,
                         env=dict(os.environ, **(env or {})))
    if res.returncode != 0:
        raise HomeError("bt_failed", "Bluetooth: " + (res.stderr.decode("utf-8", "replace").strip().splitlines() or ["ошибка"])[-1][:200], 500)
    return res.stdout.decode("utf-8", "replace")


def bluetooth_status() -> dict:
    if sys.platform != "win32":
        return {"available": False, "radio": "unknown", "devices": []}
    out = _ps(_RADIO_PS)
    state = "none" if "NONE" in out else (re.search(r"STATE:(\w+)", out).group(1) if "STATE:" in out else "unknown")
    devices = []
    try:
        raw = _ps(_DEVICES_PS).strip()
        data = json.loads(raw) if raw else []
        if isinstance(data, dict):
            data = [data]
        seen = set()
        for d in data:
            name = str(d.get("FriendlyName") or "").strip()
            if name and name not in seen:
                seen.add(name)
                devices.append({"name": name, "connected": d.get("Status") == "OK"})
    except (HomeError, ValueError) as exc:
        log.info("bt devices: %s", exc)
    return {"available": state != "none", "radio": state, "devices": devices}


def bluetooth_set(on: bool) -> str:
    if sys.platform != "win32":
        raise HomeError("unsupported", "Bluetooth доступен только в Windows", 501)
    out = _ps(_RADIO_PS, {"CIPHERION_BT": "On" if on else "Off"})
    if "NONE" in out:
        raise HomeError("no_bt", "На этом компьютере нет Bluetooth-адаптера", 404)
    m = re.search(r"SET:(\w+)", out)
    if m and m.group(1) != "Allowed":
        raise HomeError("denied", "Windows не разрешил менять Bluetooth (проверьте «Параметры → Конфиденциальность → Радио»)", 403)
    return "Bluetooth включён." if on else "Bluetooth выключен."
