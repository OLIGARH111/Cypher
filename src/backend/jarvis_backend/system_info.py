"""Lightweight system metrics for the HUD on the home screen (full diagnostics arrive in 0.8)."""

from __future__ import annotations

import os
import platform
import time
from typing import Any

import psutil

_BOOT = psutil.boot_time()


def snapshot() -> dict[str, Any]:
    vm = psutil.virtual_memory()
    root = os.environ.get("SystemDrive", "C:") + "\\" if os.name == "nt" else "/"
    try:
        disk = psutil.disk_usage(root)
        disk_info = {"path": root, "percent": disk.percent, "total": disk.total, "used": disk.used}
    except OSError:
        disk_info = None
    battery = None
    try:
        b = psutil.sensors_battery()
        if b is not None:
            battery = {"percent": round(b.percent, 1), "plugged": bool(b.power_plugged)}
    except (AttributeError, NotImplementedError, OSError):
        battery = None
    return {
        "cpu_percent": psutil.cpu_percent(interval=None),
        "cpu_count": psutil.cpu_count(logical=True),
        "memory": {"percent": vm.percent, "total": vm.total, "used": vm.total - vm.available},
        "disk": disk_info,
        "battery": battery,
        "uptime_seconds": int(time.time() - _BOOT),
        "os": f"{platform.system()} {platform.release()}",
        "hostname": platform.node(),
    }
