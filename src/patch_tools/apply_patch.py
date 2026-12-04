"""Version-specific, transactional backend update; invoked by the NSIS wrapper."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile


def digest(data):
    return hashlib.sha256(data).hexdigest()


def atomic_write(path, data):
    fd, name = tempfile.mkstemp(prefix=".cypher-patch-", dir=path.parent)
    try:
        with os.fdopen(fd, "wb") as stream:
            stream.write(data)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(name, path)
    finally:
        Path(name).unlink(missing_ok=True)


def stop_app(root):
    import psutil
    shell = os.path.normcase(str(root / "Cypher.exe"))
    matches = []
    for proc in psutil.process_iter(["pid", "exe"]):
        try:
            if proc.info["exe"] and os.path.normcase(str(Path(proc.info["exe"]).resolve())) == shell:
                matches.append(proc)
        except (psutil.NoSuchProcess, psutil.AccessDenied, OSError):
            continue
    # Only the exact installed shell is terminated. Its backend watches the parent PID.
    for proc in matches:
        try:
            proc.terminate()
        except psutil.NoSuchProcess:
            pass
    _, alive = psutil.wait_procs(matches, timeout=10)
    if alive:
        raise RuntimeError("Close Cypher and retry; no files have been changed.")
    deadline = time.monotonic() + 15
    while True:
        active = False
        for proc in psutil.process_iter(["pid", "exe", "cmdline"]):
            if proc.pid == os.getpid():
                continue
            executable = proc.info["exe"]
            if not executable:
                continue
            try:
                in_runtime = Path(executable).resolve().parent == root / "python"
            except OSError:
                continue
            if in_runtime and any("run_backend.py" in arg for arg in proc.info["cmdline"] or []):
                active = True
        if not active:
            return
        if time.monotonic() >= deadline:
            raise RuntimeError("Cypher backend is still running. Close Cypher and retry.")
        time.sleep(0.25)


def apply(root, archive_path, backups):
    root = root.resolve(strict=True)
    with zipfile.ZipFile(archive_path) as archive:
        manifest = json.loads(archive.read("patch.json"))
        if digest((root / "Cypher.exe").read_bytes()) != manifest["shell_sha256"]:
            raise RuntimeError("This patch is only for the original Cypher 1.0.9 installer.")
        replacements = {}
        originals = {}
        installed = True
        for name, hashes in manifest["files"].items():
            target = (root / name).resolve()
            if not target.is_relative_to(root) or not name.startswith("backend/"):
                raise RuntimeError("Unsafe patch path")
            old = target.read_bytes() if target.is_file() else None
            new = archive.read(name)
            current_hash = digest(old) if old is not None else None
            allowed = hashes["before"] if isinstance(hashes["before"], list) else [hashes["before"]]
            if current_hash not in [*allowed, hashes["after"]] or digest(new) != hashes["after"]:
                raise RuntimeError("File differs from supported release: " + name)
            installed = installed and current_hash == hashes["after"]
            replacements[name] = new
            originals[name] = old
    if installed:
        return None
    backups.mkdir(parents=True, exist_ok=True)
    backup = Path(tempfile.mkdtemp(prefix="1.0.9-", dir=backups))
    for name, data in originals.items():
        if data is None:
            continue
        destination = backup / name
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_bytes(data)
    (backup / "receipt.json").write_text(json.dumps({"installation": str(root), "patch": manifest}, indent=2))
    stop_app(root)
    # Recheck after stopping the app and before the first write.
    for name, old in originals.items():
        current = (root/name).read_bytes() if (root/name).is_file() else None
        if current != old:
            raise RuntimeError("Installation changed during update; retry.")
    changed = []
    try:
        for name, data in replacements.items():
            (root/name).parent.mkdir(parents=True, exist_ok=True)
            atomic_write(root / name, data)
            changed.append(name)
        for name, data in replacements.items():
            if (root / name).read_bytes() != data:
                raise RuntimeError("Post-install verification failed")
    except BaseException:
        for name in reversed(changed):
            if originals[name] is None:
                (root/name).unlink(missing_ok=True)
            else:
                atomic_write(root / name, originals[name])
        raise
    return backup


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--app", type=Path, required=True)
    parser.add_argument("--payload", type=Path, required=True)
    parser.add_argument("--result", type=Path, required=True)
    args = parser.parse_args()
    try:
        backups = Path(os.environ["LOCALAPPDATA"]) / "Cypher-update-backups"
        backup = apply(args.app, args.payload, backups)
        args.result.write_text("Update installed. Backup: " + str(backup or "already installed"), encoding="utf-8")
        return 0
    except Exception as exc:
        args.result.write_text("Update failed: " + str(exc), encoding="utf-8")
        return 1


if __name__ == "__main__":
    sys.exit(main())
