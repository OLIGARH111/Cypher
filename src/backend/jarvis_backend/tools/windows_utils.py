"""Windows-specific implementations of tool actions.

Imported only when sys.platform == 'win32'.
Volume uses pycaw (comtypes wrapper for WASAPI). Window management uses ctypes/user32.
"""

from __future__ import annotations

import ctypes
import ctypes.wintypes
import json
import logging
import ntpath
import os
import shutil
import subprocess
import threading
import time
import urllib.parse
import winreg
from pathlib import Path

from .catalog import SEARCH_ENGINES, AppSpec, find_app, find_site, is_useful_shortcut, normalize, score_name
from .errors import ToolError

log = logging.getLogger("jarvis.tools.win")

user32 = ctypes.windll.user32
kernel32 = ctypes.windll.kernel32

# ---------------------------------------------------------------------------
# Volume — pycaw + comtypes (bundled in installer)
# ---------------------------------------------------------------------------

_vol_local = threading.local()


def _volume():
    """Master volume COM interface, created per thread (API calls run in a thread pool and COM
    must be initialised in every thread). Works with both old and new pycaw APIs."""
    iface = getattr(_vol_local, "iface", None)
    if iface is None:
        import comtypes
        from comtypes import CLSCTX_ALL
        from ctypes import POINTER, cast

        from pycaw.pycaw import AudioUtilities, IAudioEndpointVolume

        try:
            comtypes.CoInitialize()
        except OSError:
            pass  # already initialised in this thread
        speakers = AudioUtilities.GetSpeakers()
        if hasattr(speakers, "EndpointVolume"):  # pycaw >= 2025: AudioDevice wrapper
            iface = speakers.EndpointVolume
        else:  # older pycaw: raw IMMDevice
            raw = speakers.Activate(IAudioEndpointVolume._iid_, CLSCTX_ALL, None)
            iface = cast(raw, POINTER(IAudioEndpointVolume))
        _vol_local.iface = iface
    return iface


def get_volume() -> dict:
    try:
        vol = _volume()
        level = round(vol.GetMasterVolumeLevelScalar() * 100)
        muted = bool(vol.GetMute())
        return {"level": level, "muted": muted}
    except Exception as exc:
        log.warning("get_volume failed: %s", exc)
        _vol_local.iface = None
        return {"level": -1, "muted": False, "error": str(exc)}


def set_volume(level: int) -> str:
    level = max(0, min(100, level))
    try:
        vol = _volume()
        vol.SetMasterVolumeLevelScalar(level / 100.0, None)
        if level > 0 and vol.GetMute():
            vol.SetMute(0, None)
        return f"Громкость {level}%."
    except Exception as exc:
        log.warning("set_volume failed: %s", exc)
        # Fallback: media keys change the volume in 2% steps.
        try:
            for _ in range(50):
                _press(0xAE)
            for _ in range(level // 2):
                _press(0xAF)
            return f"Громкость {level}%."
        except Exception:
            raise ToolError(f"Не удалось изменить громкость: {exc}") from exc


def change_volume(delta: int) -> str:
    info = get_volume()
    if info.get("level", -1) < 0:
        for _ in range(max(1, abs(delta) // 2)):
            _press(0xAF if delta > 0 else 0xAE)
        return "Громче." if delta > 0 else "Тише."
    return set_volume(int(info["level"]) + delta)


def set_mute(muted: bool) -> str:
    try:
        _volume().SetMute(1 if muted else 0, None)
        return "Звук выключен." if muted else "Звук включён."
    except Exception as exc:
        log.warning("set_mute failed: %s", exc)
        _press(0xAD)
        return "Звук переключён."


# ---------------------------------------------------------------------------
# Window enumeration / management
# ---------------------------------------------------------------------------

def _enum_visible_windows() -> list[dict]:
    windows: list[dict] = []

    @ctypes.WINFUNCTYPE(ctypes.c_bool, ctypes.POINTER(ctypes.c_int), ctypes.POINTER(ctypes.c_int))
    def _cb(hwnd, _lParam):
        if not user32.IsWindowVisible(hwnd):
            return True
        length = user32.GetWindowTextLengthW(hwnd) + 1
        if length <= 1:
            return True
        buf = ctypes.create_unicode_buffer(length)
        user32.GetWindowTextW(hwnd, buf, length)
        title = buf.value.strip()
        if title:
            windows.append({"hwnd": hwnd, "title": title})
        return True

    user32.EnumWindows(_cb, 0)
    return windows


def list_windows() -> list[dict]:
    return [{"title": w["title"]} for w in _enum_visible_windows()]


def focus_window(title: str) -> str:
    needle = title.lower()
    for w in _enum_visible_windows():
        if needle in w["title"].lower():
            hwnd = w["hwnd"]
            if user32.IsIconic(hwnd):
                user32.ShowWindow(hwnd, 9)  # SW_RESTORE
            # Windows refuses SetForegroundWindow from background processes unless a key was "pressed".
            user32.keybd_event(0x12, 0, 0, 0)
            user32.keybd_event(0x12, 0, 2, 0)
            user32.SetForegroundWindow(hwnd)
            return f"Переключаюсь на окно «{w['title']}»."
    raise ToolError(f"Окно «{title}» не найдено.")


def close_window(title: str, confirmed: bool) -> str:
    if not confirmed:
        return "not_confirmed"
    needle = title.lower()
    for w in _enum_visible_windows():
        if needle in w["title"].lower():
            hwnd = w["hwnd"]
            user32.PostMessageW(hwnd, 0x0010, 0, 0)  # WM_CLOSE
            return f"Закрываю окно «{w['title']}»."
    raise ToolError(f"Окно «{title}» не найдено.")


# ---------------------------------------------------------------------------
# Application launcher (0.4): every candidate is checked before it is started,
# and success is reported only when Windows actually accepted the launch.
# ---------------------------------------------------------------------------


_NO_WINDOW = 0x08000000  # CREATE_NO_WINDOW
_DETACHED = 0x00000008  # DETACHED_PROCESS


def _expand(path: str) -> str:
    # ntpath expands %VAR% (and $VAR) on every platform, so tests on Linux behave like Windows.
    return os.path.normpath(ntpath.expandvars(path).replace("\\", os.sep))


def _startfile(target: str, args: str = "", cwd: str | None = None) -> None:
    """ShellExecute: handles .exe (incl. UAC elevation), .lnk, .msc, folders, URLs and URI schemes."""
    if args or cwd:
        os.startfile(target, "open", args or "", cwd)  # Python 3.10+
    else:
        os.startfile(target)


def _run_exe(path: str, args: str = "") -> None:
    # Start from the program's own folder: many apps (OBS, games) fail without it.
    _startfile(path, args, str(Path(path).parent))


# Schemes that ship with Windows 10/11 and are always handled by the system.
_SYSTEM_SCHEMES = ("ms-settings", "ms-screenclip", "ms-windows-store", "calculator", "ms-paint", "ms-photos",
                   "ms-clock", "microsoft.windows.camera", "microsoft-edge", "outlookcal", "outlookmail")


def _registered_scheme(uri: str) -> bool:
    scheme = uri.split(":", 1)[0].lower()
    if not scheme or scheme == "shell":
        return scheme == "shell"
    if scheme in _SYSTEM_SCHEMES:
        return True
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_CLASSES_ROOT):
        sub = rf"Software\Classes\{scheme}" if root == winreg.HKEY_CURRENT_USER else scheme
        try:
            with winreg.OpenKey(root, sub):
                return True
        except OSError:
            continue
    return False


def _app_path(exe: str) -> str | None:
    """Look an executable up in 'App Paths' (where Office, Chrome, Photoshop register) and PATH."""
    key = rf"SOFTWARE\Microsoft\Windows\CurrentVersion\App Paths\{exe}"
    for root in (winreg.HKEY_CURRENT_USER, winreg.HKEY_LOCAL_MACHINE):
        for view in (0, winreg.KEY_WOW64_32KEY):
            try:
                with winreg.OpenKey(root, key, 0, winreg.KEY_READ | view) as k:
                    value, _ = winreg.QueryValueEx(k, None)
                    value = _expand(str(value)).strip('"')
                    if value and os.path.exists(value):
                        return value
            except OSError:
                continue
    try:
        found = shutil.which(exe)
    except Exception:  # noqa: BLE001
        found = None
    if found:
        return found
    system32 = Path(os.environ.get("SystemRoot", r"C:\Windows")) / "System32" / exe
    if system32.exists():
        return str(system32)
    windir = Path(os.environ.get("SystemRoot", r"C:\Windows")) / exe
    if windir.exists():
        return str(windir)
    alias = Path(os.environ.get("LOCALAPPDATA", "")) / "Microsoft" / "WindowsApps" / exe
    if alias.exists():
        return str(alias)
    return None


# --- Start menu & desktop shortcuts --------------------------------------------------------

_shortcut_lock = threading.Lock()
_shortcut_cache: tuple[float, list[tuple[str, str]]] = (0.0, [])


def _shortcut_dirs() -> list[Path]:
    dirs = []
    for env, sub in (("APPDATA", r"Microsoft\Windows\Start Menu\Programs"),
                     ("ProgramData", r"Microsoft\Windows\Start Menu\Programs"),
                     ("USERPROFILE", "Desktop"), ("PUBLIC", "Desktop"),
                     ("OneDrive", "Desktop"), ("OneDrive", "Рабочий стол")):
        base = os.environ.get(env)
        if base:
            dirs.append(Path(base, *sub.split("\\")))
    return [d for d in dirs if d.is_dir()]


def _shortcuts() -> list[tuple[str, str]]:
    global _shortcut_cache
    with _shortcut_lock:
        stamp, items = _shortcut_cache
        if items and time.monotonic() - stamp < 60:
            return items
        found: list[tuple[str, str]] = []
        for base in _shortcut_dirs():
            for root, _dirs, files in os.walk(base):
                for f in files:
                    low = f.lower()
                    if low.endswith((".lnk", ".url", ".appref-ms")):
                        name = f.rsplit(".", 1)[0]
                        if is_useful_shortcut(name):
                            found.append((name, os.path.join(root, f)))
        _shortcut_cache = (time.monotonic(), found)
        return found


_start_apps_cache: tuple[float, list[tuple[str, str]]] = (0.0, [])


def _start_apps() -> list[tuple[str, str]]:
    """All apps from the Start menu, including Microsoft Store apps (Get-StartApps)."""
    global _start_apps_cache
    stamp, items = _start_apps_cache
    if items and time.monotonic() - stamp < 300:
        return items
    script = ("[Console]::OutputEncoding=[Text.Encoding]::UTF8;"
              "Get-StartApps | Select-Object Name,AppID | ConvertTo-Json -Compress")
    try:
        out = subprocess.run(["powershell.exe", "-NoProfile", "-NonInteractive", "-Command", script],
                             capture_output=True, timeout=15, creationflags=_NO_WINDOW)
        data = json.loads(out.stdout.decode("utf-8", "replace") or "[]")
        if isinstance(data, dict):
            data = [data]
        items = [(str(d.get("Name", "")), str(d.get("AppID", ""))) for d in data if d.get("AppID")]
    except Exception as exc:  # noqa: BLE001 - PowerShell missing/blocked
        log.warning("Get-StartApps failed: %s", exc)
        items = []
    _start_apps_cache = (time.monotonic(), items)
    return items


def _best(query: str, items: list[tuple[str, str]], threshold: float = 72.0) -> tuple[str, str] | None:
    best: tuple[float, tuple[str, str]] | None = None
    for name, target in items:
        s = score_name(query, name)
        if best is None or s > best[0] or (s == best[0] and len(name) < len(best[1][0])):
            best = (s, (name, target))
    return best[1] if best and best[0] >= threshold else None


def _launch_shortcut(query: str) -> str | None:
    hit = _best(query, _shortcuts())
    if hit:
        _startfile(hit[1])
        return hit[0]
    return None


def _launch_start_app(query: str) -> str | None:
    hit = _best(query, _start_apps())
    if hit:
        subprocess.Popen(["explorer.exe", f"shell:AppsFolder\\{hit[1]}"], creationflags=_DETACHED)
        return hit[0]
    return None


def _try_spec(spec: AppSpec) -> str | None:
    """Try every launch method of a known application; returns a description of what worked."""
    errors: list[str] = []
    for raw in spec.paths:
        path = _expand(raw)
        if os.path.isfile(path):
            try:
                _run_exe(path, spec.args)
                return spec.title
            except OSError as exc:
                errors.append(f"{path}: {exc}")
    for exe in spec.exes:
        path = _app_path(exe)
        if path:
            try:
                if path.lower().endswith(".exe"):
                    _run_exe(path)
                else:
                    _startfile(path)
                return spec.title
            except OSError as exc:
                errors.append(f"{path}: {exc}")
    for uri in spec.uris:
        if uri.startswith("shell:"):
            subprocess.Popen(["explorer.exe", uri], creationflags=_DETACHED)
            return spec.title
        if _registered_scheme(uri):
            try:
                _startfile(uri)
                return spec.title
            except OSError as exc:
                errors.append(f"{uri}: {exc}")
    for name in spec.start:
        try:
            if _launch_shortcut(name) or _launch_start_app(name):
                return spec.title
        except OSError as exc:
            errors.append(f"{name}: {exc}")
    if errors:
        log.warning("launch %s failed: %s", spec.id, "; ".join(errors))
    return None


def launch_app(name: str) -> str:
    query = name.strip().strip('"')
    if not query:
        raise ToolError("Не указано, что запустить.")

    # A path to a file/program typed by the user.
    expanded = _expand(query)
    if (":\\" in expanded or expanded.startswith("\\\\")) and os.path.exists(expanded):
        if expanded.lower().endswith(".exe"):
            _run_exe(expanded)
        else:
            _startfile(expanded)
        return f"Запущено: {expanded}"

    spec = find_app(query)
    if spec is not None:
        if spec.id == "browser":
            _startfile(spec.web)
            return "Открываю браузер."
        done = _try_spec(spec)
        if done:
            return f"Открываю {done}."
        if spec.web:
            _startfile(spec.web)
            return f"{spec.title} не установлен на этом компьютере — открываю веб-версию."
        raise ToolError(f"{spec.title} не найден на этом компьютере. Установите его или укажите путь к .exe.")

    # Unknown name: shortcuts (Start menu, desktop), registered executables, Store apps.
    key = normalize(query)
    hit = _launch_shortcut(key)
    if hit:
        return f"Запускаю {hit}."
    exe = key if key.endswith(".exe") else key.replace(" ", "") + ".exe"
    path = _app_path(exe)
    if path:
        _run_exe(path)
        return f"Запускаю {Path(path).stem}."
    hit = _launch_start_app(key)
    if hit:
        return f"Запускаю {hit}."

    site = find_site(query)
    if site:
        _startfile(site)
        return f"Открываю {site}."
    raise ToolError(f"Не нашёл приложение «{query}» на этом компьютере. "
                    "Скажите точное название из меню «Пуск» или укажите путь к .exe.")


def close_app(name: str) -> str:
    spec = find_app(name)
    procs = list(spec.procs) if spec else []
    if not procs:
        guess = normalize(name).replace(" ", "")
        procs = [guess if guess.endswith(".exe") else guess + ".exe"]
    closed = []
    for proc in procs:
        res = subprocess.run(["taskkill", "/IM", proc], capture_output=True, creationflags=_NO_WINDOW)
        if res.returncode == 0:
            closed.append(proc)
    if not closed:
        raise ToolError(f"Не нашёл запущенное приложение «{name}».")
    return f"Закрываю {spec.title if spec else name}."


# ---------------------------------------------------------------------------
# Websites and search
# ---------------------------------------------------------------------------

def open_url(url: str) -> str:
    target = find_site(url) if not url.lower().startswith(("http://", "https://")) else url
    if not target:
        raise ToolError(f"Не понял адрес сайта: «{url}».")
    if not target.lower().startswith(("http://", "https://")):
        raise ToolError("Можно открывать только адреса http:// и https://")
    _startfile(target)
    return f"Открываю {target}"


def web_search(query: str, engine: str = "google") -> str:
    query = query.strip()
    if not query:
        raise ToolError("Пустой поисковый запрос.")
    template = SEARCH_ENGINES.get(engine, SEARCH_ENGINES["google"])
    _startfile(template.format(q=urllib.parse.quote_plus(query)))
    where = {"youtube": "на YouTube", "yandex": "в Яндексе", "wikipedia": "в Википедии",
             "maps": "на картах"}.get(engine, "в Google")
    return f"Ищу «{query}» {where}."


# ---------------------------------------------------------------------------
# Media keys, lock screen
# ---------------------------------------------------------------------------

_MEDIA_KEYS = {
    "play_pause": 0xB3, "next": 0xB0, "previous": 0xB1, "stop": 0xB2,
    "volume_up": 0xAF, "volume_down": 0xAE, "mute": 0xAD,
}


def _press(vk: int) -> None:
    user32.keybd_event(vk, 0, 0x1, 0)  # KEYEVENTF_EXTENDEDKEY
    user32.keybd_event(vk, 0, 0x1 | 0x2, 0)  # + KEYEVENTF_KEYUP


def media_control(action: str) -> str:
    vk = _MEDIA_KEYS.get(action)
    if vk is None:
        raise ToolError(f"Неизвестное действие: {action!r}")
    _press(vk)
    return {"play_pause": "Пауза / воспроизведение.", "next": "Следующий трек.", "previous": "Предыдущий трек.",
            "stop": "Остановлено.", "volume_up": "Громче.", "volume_down": "Тише.", "mute": "Звук переключён."}[action]


def lock_computer() -> str:
    if not user32.LockWorkStation():
        raise ToolError("Не удалось заблокировать компьютер.")
    return "Компьютер заблокирован."


def minimize_all() -> str:
    subprocess.Popen(["powershell.exe", "-NoProfile", "-Command",
                      "(New-Object -ComObject Shell.Application).MinimizeAll()"], creationflags=_NO_WINDOW)
    return "Сворачиваю все окна."


# ---------------------------------------------------------------------------
# File / folder opener
# ---------------------------------------------------------------------------

def open_file(path: str) -> str:
    raw = path.strip().strip('"')
    spec = find_app(raw)
    if spec is not None and spec.uris and spec.uris[0].startswith("shell:"):
        subprocess.Popen(["explorer.exe", spec.uris[0]], creationflags=_DETACHED)
        return f"Открываю папку «{spec.title}»."
    p = Path(_expand(raw)).expanduser()
    if not p.exists():
        raise ToolError(f"Файл или папка не найдены: {raw}")
    _startfile(str(p))
    return f"Открываю: {p}"




# ---------------------------------------------------------------------------
# Shutdown / restart / sleep
# ---------------------------------------------------------------------------

def shutdown_computer(action: str, confirmed: bool) -> str:
    if not confirmed:
        return "not_confirmed"
    _cmds: dict[str, list[str]] = {
        "shutdown": ["shutdown", "/s", "/t", "5"],
        "restart": ["shutdown", "/r", "/t", "5"],
        "sleep": ["rundll32.exe", "powrprof.dll,SetSuspendState", "0,1,0"],
    }
    cmd = _cmds.get(action)
    if not cmd:
        raise ToolError(f"Неизвестное действие: {action!r}")
    try:
        subprocess.run(cmd, check=True, capture_output=True, creationflags=_NO_WINDOW)
    except Exception as exc:
        raise ToolError(f"Не удалось выполнить: {exc}") from exc
    return {"shutdown": "Компьютер выключится через 5 секунд.", "restart": "Компьютер перезагрузится через 5 секунд.",
            "sleep": "Перевожу компьютер в спящий режим."}[action]
