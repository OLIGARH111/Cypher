"""Non-Windows stand-ins for the tool implementations (used by tests and development on Linux/macOS)."""

from __future__ import annotations

from .catalog import find_app, find_site
from .errors import ToolError

CALLS: list[tuple[str, tuple]] = []


def _log(name: str, *args) -> None:
    CALLS.append((name, args))


def get_volume() -> dict:
    return {"level": 50, "muted": False}


def set_volume(level: int) -> str:
    _log("set_volume", level)
    return f"Громкость {max(0, min(100, level))}%."


def change_volume(delta: int) -> str:
    _log("change_volume", delta)
    return set_volume(50 + delta)


def set_mute(muted: bool) -> str:
    _log("set_mute", muted)
    return "Звук выключен." if muted else "Звук включён."


def launch_app(name: str) -> str:
    _log("launch_app", name)
    spec = find_app(name)
    if spec:
        return f"Запускаю {spec.title}."
    site = find_site(name)
    if site:
        return f"Открываю {site}."
    raise ToolError(f"Не нашёл приложение «{name}» на этом компьютере.")


def close_app(name: str) -> str:
    _log("close_app", name)
    return f"Закрываю {name}."


def open_url(url: str) -> str:
    _log("open_url", url)
    target = url if url.startswith(("http://", "https://")) else find_site(url)
    if not target:
        raise ToolError(f"Не понял адрес сайта: «{url}».")
    return f"Открываю {target}"


def web_search(query: str, engine: str = "google") -> str:
    _log("web_search", query, engine)
    return f"Ищу «{query}» ({engine})."


def media_control(action: str) -> str:
    _log("media_control", action)
    return f"media:{action}"


def lock_computer() -> str:
    _log("lock_computer")
    return "Компьютер заблокирован."


def minimize_all() -> str:
    _log("minimize_all")
    return "Сворачиваю все окна."


def list_windows() -> list[dict]:
    return [{"title": "Test Window 1"}, {"title": "Test Window 2"}]


def focus_window(title: str) -> str:
    _log("focus_window", title)
    return f"Переключаюсь на окно «{title}»."


def close_window(title: str, confirmed: bool) -> str:
    if not confirmed:
        return "not_confirmed"
    _log("close_window", title)
    return f"Закрываю окно «{title}»."


def open_file(path: str) -> str:
    _log("open_file", path)
    return f"Открываю: {path}"


def shutdown_computer(action: str, confirmed: bool) -> str:
    if not confirmed:
        return "not_confirmed"
    _log("shutdown_computer", action)
    return f"[stub] {action}"
