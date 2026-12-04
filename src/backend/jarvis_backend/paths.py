"""Location of the user data directory."""

from __future__ import annotations

import os
import sys
from pathlib import Path


def default_data_dir() -> Path:
    override = os.environ.get("JARVIS_DATA_DIR")
    if override:
        return Path(override)
    if sys.platform == "win32":
        base = os.environ.get("APPDATA") or str(Path.home() / "AppData" / "Roaming")
        return Path(base) / "JARVIS"
    base = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local" / "share")
    return Path(base) / "jarvis"


def ensure_dir(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    if sys.platform != "win32":
        try:
            os.chmod(path, 0o700)
        except OSError:
            pass
    return path


OLD_DIR_NAMES = {"com.cypher.desktop": "com.jarvis.desktop"}
_MARKER = ".migrated"


def migrate_old_data(data_dir: Path) -> Path | None:
    """1.0.4 renamed the app folder (com.jarvis.desktop -> com.cypher.desktop). The installer moves the folder;
    if that was not possible, copy the user's data (access code, settings, memory, history) on first start."""
    import shutil

    old_name = OLD_DIR_NAMES.get(data_dir.name)
    if not old_name:
        return None
    old = data_dir.parent / old_name
    if (data_dir / _MARKER).exists() or not old.is_dir():
        return None
    if any(p.name != "logs" for p in data_dir.iterdir()):
        (data_dir / _MARKER).write_text("existing", "utf-8")
        return None
    try:
        shutil.copytree(old, data_dir, dirs_exist_ok=True, ignore=shutil.ignore_patterns("logs"))
    except OSError:
        return None
    (data_dir / _MARKER).write_text(str(old), "utf-8")
    return old
