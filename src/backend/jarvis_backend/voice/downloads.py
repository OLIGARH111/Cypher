"""Background downloads of speech models with progress, mirrors and atomic installation."""

from __future__ import annotations

import asyncio
import logging
import shutil
from dataclasses import asdict, dataclass, field
from pathlib import Path

from ..providers.http import make_client
from .catalog import SOURCES, ModelSpec

log = logging.getLogger("jarvis.voice.download")


@dataclass
class Progress:
    state: str = "idle"  # idle | downloading | done | error
    downloaded: int = 0
    total: int = 0
    source: str | None = None
    error: str | None = None
    files_done: int = 0
    files_total: int = 0


@dataclass
class DownloadManager:
    models_dir: Path
    progress: dict[str, Progress] = field(default_factory=dict)
    _tasks: dict[str, asyncio.Task] = field(default_factory=dict)

    def model_dir(self, spec: ModelSpec) -> Path:
        return self.models_dir / spec.kind / spec.id

    def installed(self, spec: ModelSpec) -> bool:
        target = self.model_dir(spec)
        return all((target / name).is_file() for _url, name in spec.urls(""))

    def remove(self, spec: ModelSpec) -> bool:
        target = self.model_dir(spec)
        if target.exists():
            shutil.rmtree(target)
            self.progress.pop(self._key(spec), None)
            return True
        return False

    @staticmethod
    def _key(spec: ModelSpec) -> str:
        return f"{spec.kind}:{spec.id}"

    def status(self) -> dict[str, dict]:
        return {key: asdict(p) for key, p in self.progress.items()}

    def start(self, spec: ModelSpec, source_pref: str) -> Progress:
        key = self._key(spec)
        running = self._tasks.get(key)
        if running and not running.done():
            return self.progress[key]
        progress = Progress(state="downloading", files_total=len(spec.files))
        self.progress[key] = progress
        self._tasks[key] = asyncio.create_task(self._download(spec, progress, source_pref))
        return progress

    async def wait(self, spec: ModelSpec) -> None:
        task = self._tasks.get(self._key(spec))
        if task:
            await task

    def cancel_all(self) -> None:
        for task in self._tasks.values():
            task.cancel()

    async def _download(self, spec: ModelSpec, progress: Progress, source_pref: str) -> None:
        order = [source_pref] if source_pref in SOURCES else []
        order += [s for s in SOURCES if s not in order]
        errors = []
        for source in order:
            try:
                await self._download_from(spec, progress, source)
                progress.state = "done"
                progress.error = None
                log.info("downloaded %s from %s", self._key(spec), source)
                return
            except asyncio.CancelledError:
                progress.state = "error"
                progress.error = "cancelled"
                raise
            except Exception as exc:  # noqa: BLE001 - reported to the UI
                log.warning("download of %s from %s failed: %s", self._key(spec), source, exc)
                errors.append(f"{source}: {exc}")
        progress.state = "error"
        progress.error = "; ".join(errors)[:600]

    async def _download_from(self, spec: ModelSpec, progress: Progress, source: str) -> None:
        target = self.model_dir(spec)
        partial = target.with_name(target.name + ".partial")
        if partial.exists():
            shutil.rmtree(partial)
        partial.mkdir(parents=True)
        progress.source = source
        progress.downloaded = 0
        progress.total = spec.size_mb * 1024 * 1024
        progress.files_done = 0
        known_total = 0
        async with make_client(600.0) as client:
            client.follow_redirects = True
            for url, name in spec.urls(SOURCES[source]):
                async with client.stream("GET", url) as response:
                    if response.status_code != 200:
                        raise RuntimeError(f"HTTP {response.status_code} for {name}")
                    size = int(response.headers.get("content-length") or 0)
                    known_total += size
                    with open(partial / name, "wb") as fh:
                        async for chunk in response.aiter_bytes(1 << 16):
                            fh.write(chunk)
                            progress.downloaded += len(chunk)
                progress.files_done += 1
                progress.total = max(progress.total, known_total, progress.downloaded)
        progress.total = progress.downloaded
        if target.exists():
            shutil.rmtree(target)
        partial.rename(target)
