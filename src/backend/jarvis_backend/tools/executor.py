"""Tool executor: dispatches tool calls to platform-specific implementations."""

from __future__ import annotations

import json
import logging
import sys

from .errors import ToolError

log = logging.getLogger("jarvis.tools")

__all__ = ["ToolError", "ToolExecutor"]


class ToolExecutor:
    """Runs tool calls. Thread-safe, stateless."""

    # ----- dispatch --------------------------------------------------------

    def run(self, name: str, args: dict) -> str:
        """Execute *name* with *args* and return a plain-text result.

        Failures raise ToolError so the UI and the model see a real error instead of a fake success.
        """
        try:
            return self._dispatch(name, args or {})
        except ToolError:
            raise
        except Exception as exc:
            log.warning("tool %s failed: %s", name, exc, exc_info=True)
            raise ToolError(f"Ошибка инструмента {name}: {exc}") from exc

    def _dispatch(self, name: str, args: dict) -> str:  # noqa: PLR0911, PLR0912 (many branches)
        impl = self._impl()
        if name == "get_volume":
            return json.dumps(impl.get_volume())
        if name == "set_volume":
            return impl.set_volume(int(args.get("level", 50)))
        if name == "change_volume":
            return impl.change_volume(int(args.get("delta", 10)))
        if name == "set_mute":
            return impl.set_mute(bool(args.get("muted", False)))
        if name == "launch_app":
            return impl.launch_app(str(args.get("name", "")))
        if name == "close_app":
            if not args.get("confirmed"):
                return "not_confirmed"
            return impl.close_app(str(args.get("name", "")))
        if name == "open_url":
            return impl.open_url(str(args.get("url", "")))
        if name == "web_search":
            return impl.web_search(str(args.get("query", "")), str(args.get("engine", "google")))
        if name == "media_control":
            return impl.media_control(str(args.get("action", "")))
        if name == "lock_computer":
            return impl.lock_computer()
        if name == "minimize_all":
            return impl.minimize_all()
        if name == "list_windows":
            return json.dumps(impl.list_windows(), ensure_ascii=False)
        if name == "focus_window":
            return impl.focus_window(str(args.get("title", "")))
        if name == "close_window":
            return impl.close_window(str(args.get("title", "")), bool(args.get("confirmed", False)))
        if name == "open_file":
            return impl.open_file(str(args.get("path", "")))
        if name == "shutdown_computer":
            return impl.shutdown_computer(str(args.get("action", "")), bool(args.get("confirmed", False)))
        if name == "get_system_info":
            return json.dumps(self._system_info())
        raise ToolError(f"Unknown tool: {name!r}")

    @staticmethod
    def _impl():
        if sys.platform == "win32":
            from . import windows_utils
            return windows_utils
        from . import stub_utils
        return stub_utils

    def _system_info(self) -> dict:
        try:
            import psutil
            cpu = psutil.cpu_percent(interval=0.1)
            mem = psutil.virtual_memory()
            disk = psutil.disk_usage("C:\\" if sys.platform == "win32" else "/")
            info: dict = {
                "cpu_percent": round(cpu, 1),
                "memory_percent": round(mem.percent, 1),
                "memory_used_gb": round(mem.used / 1024 ** 3, 2),
                "memory_total_gb": round(mem.total / 1024 ** 3, 2),
                "disk_percent": round(disk.percent, 1),
                "disk_used_gb": round(disk.used / 1024 ** 3, 2),
                "disk_total_gb": round(disk.total / 1024 ** 3, 2),
            }
            try:
                bat = psutil.sensors_battery()
                if bat:
                    info["battery_percent"] = round(bat.percent, 1)
                    info["battery_plugged"] = bat.power_plugged
            except Exception:
                pass
            return info
        except Exception as exc:
            return {"error": str(exc)}
