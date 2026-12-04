"""Voice pack: the speech libraries (faster-whisper, CTranslate2, Piper, onnxruntime, numpy).

They are ~85 MB, so the installer does not include them. On first use JARVIS downloads the
exact wheels listed in pack_manifest.json from PyPI, verifies their SHA-256 hashes and
unpacks them into the user data folder. The speech worker process adds that folder to
sys.path. When the libraries are already importable (development), no pack is needed.
"""

from __future__ import annotations

import asyncio
import hashlib
import importlib.util
import json
import logging
import shutil
import zipfile
import tarfile
from dataclasses import asdict
from pathlib import Path

from ..providers.http import make_client
from .downloads import Progress

log = logging.getLogger("jarvis.voice.pack")

MANIFEST = Path(__file__).with_name("pack_manifest.json")
# Python packages that are deliberately not shipped (see worker._prepare_imports).
SKIPPED = {"av", "hf_xet", "hf-xet"}


def load_manifest() -> dict:
    if not MANIFEST.exists():
        return {"python": None, "wheels": []}
    return json.loads(MANIFEST.read_text("utf-8"))


def libraries_in_base_env() -> bool:
    return all(importlib.util.find_spec(m) is not None for m in ("faster_whisper", "piper", "numpy", "sherpa_onnx", "cypher_kws_models"))


class VoicePack:
    def __init__(self, data_dir: Path):
        self.root = data_dir / "voice-pack"
        self.site = self.root / "site-packages"
        self.progress = Progress()
        self._task: asyncio.Task | None = None
        self.manifest = load_manifest()

    @property
    def version_id(self) -> str:
        names = json.dumps(self.manifest, sort_keys=True)
        return hashlib.sha256(names.encode()).hexdigest()[:16]

    @property
    def size(self) -> int:
        return sum(int(w["size"]) for w in self.manifest["wheels"]) + sum(m["size"] for m in self.manifest.get("wake_archives", {}).values())

    def installed(self) -> bool:
        marker = self.root / "installed.json"
        if not marker.exists():
            return False
        try:
            return json.loads(marker.read_text("utf-8")).get("version") == self.version_id
        except ValueError:
            return False

    def available(self) -> bool:
        """Speech libraries can be imported by the worker."""
        return libraries_in_base_env() or self.installed()

    def site_path(self) -> str | None:
        return str(self.site) if self.installed() and not libraries_in_base_env() else None

    def status(self) -> dict:
        return {
            "required": not libraries_in_base_env(),
            "installed": self.installed(),
            "size": self.size,
            "progress": asdict(self.progress),
        }

    def start(self) -> Progress:
        if self._task and not self._task.done():
            return self.progress
        self.progress = Progress(state="downloading", total=self.size, files_total=len(self.manifest["wheels"])+len(self.manifest.get("wake_archives", {})))
        self._task = asyncio.create_task(self._install())
        return self.progress

    async def wait(self) -> None:
        if self._task:
            await self._task

    def cancel(self) -> None:
        if self._task:
            self._task.cancel()

    def remove(self) -> None:
        if self.root.exists():
            shutil.rmtree(self.root)

    async def _install(self) -> None:
        staging = self.root.with_name("voice-pack.partial")
        try:
            if staging.exists():
                shutil.rmtree(staging)
            (staging / "wheels").mkdir(parents=True)
            async with make_client(600.0) as client:
                client.follow_redirects = True
                for wheel in self.manifest["wheels"]:
                    target = staging / "wheels" / wheel["filename"]
                    digest = hashlib.sha256()
                    received = 0
                    expected = wheel["size"]
                    if type(expected) is not int or not 0 < expected <= 300 * 1024 * 1024:
                        raise RuntimeError("Invalid wheel size")
                    async with client.stream("GET", wheel["url"]) as response:
                        if response.status_code != 200:
                            raise RuntimeError(f"HTTP {response.status_code} for {wheel['filename']}")
                        with open(target, "wb") as fh:
                            async for chunk in response.aiter_bytes(1 << 16):
                                received += len(chunk)
                                if received > expected:
                                    raise RuntimeError("Wheel exceeds declared size")
                                fh.write(chunk)
                                digest.update(chunk)
                                self.progress.downloaded += len(chunk)
                    if received != expected or digest.hexdigest() != wheel["sha256"]:
                        raise RuntimeError(f"checksum mismatch for {wheel['filename']}")
                    self.progress.files_done += 1
            site = staging / "site-packages"
            await asyncio.to_thread(self._extract, staging / "wheels", site)
            if self.manifest.get("wake_archives"):
                await self._install_wake(staging, site)
            shutil.rmtree(staging / "wheels")
            (staging / "installed.json").write_text(json.dumps({"version": self.version_id}), "utf-8")
            if self.root.exists():
                shutil.rmtree(self.root)
            staging.rename(self.root)
            self.progress.state = "done"
            log.info("voice pack installed (%s)", self.version_id)
        except asyncio.CancelledError:
            self.progress.state = "error"
            self.progress.error = "cancelled"
            shutil.rmtree(staging, ignore_errors=True)
            raise
        except Exception as exc:  # noqa: BLE001 - shown in the UI
            log.warning("voice pack install failed: %s", exc)
            self.progress.state = "error"
            self.progress.error = str(exc)[:500]
            shutil.rmtree(staging, ignore_errors=True)

    @staticmethod
    def _extract(wheels: Path, site: Path) -> None:
        site.mkdir(parents=True, exist_ok=True)
        for wheel in sorted(wheels.glob("*.whl")):
            with zipfile.ZipFile(wheel) as zf:
                zf.extractall(site)
        espeak = site / "piper" / "espeak-ng-data"
        for dict_file in espeak.glob("*_dict"):
            if dict_file.name not in ("ru_dict", "en_dict"):
                dict_file.unlink()

    async def _install_wake(self, staging: Path, site: Path) -> None:
        for language, meta in self.manifest["wake_archives"].items():
            if language not in ("en", "ru"):
                raise RuntimeError("Unknown wake language")
            await self._install_wake_archive(staging, site, language, meta)
            self.progress.files_done += 1
        (site / "cypher_kws_models" / "__init__.py").write_text('"""Verified neural keyword models."""\n')

    async def _install_wake_archive(self, staging: Path, site: Path, language: str, meta: dict) -> None:
        if type(meta["size"]) is not int or not 0 < meta["size"] <= 80 * 1024 * 1024:
            raise RuntimeError("Invalid wake model size")
        archive = staging / "wake.tar.bz2"
        digest = hashlib.sha256()
        received = 0
        async with make_client(600) as client:
            client.follow_redirects = True
            async with client.stream("GET", meta["url"]) as response:
                response.raise_for_status()
                with archive.open("xb") as output:
                    async for chunk in response.aiter_bytes(65536):
                        received += len(chunk)
                        if received > meta["size"]:
                            raise RuntimeError("Wake model exceeds declared size")
                        digest.update(chunk)
                        output.write(chunk)
                        self.progress.downloaded += len(chunk)
        if received != meta["size"] or digest.hexdigest() != meta["sha256"]:
            raise RuntimeError("Wake archive checksum mismatch")
        await asyncio.to_thread(self._extract_wake, archive, site / "cypher_kws_models" / language, meta)
        archive.unlink()

    @staticmethod
    def _extract_wake(archive: Path, target: Path, meta: dict) -> None:
        target.mkdir(parents=True)
        with tarfile.open(archive, "r:bz2") as source:
            for filename, info in meta["files"].items():
                if Path(filename).name != filename or "\\" in filename:
                    raise RuntimeError("Unsafe wake filename")
                member = source.getmember(info["member"])
                if not member.isfile() or member.size != info["size"] or member.size > 80 * 1024 * 1024:
                    raise RuntimeError("Invalid wake archive member")
                with source.extractfile(member) as stream:
                    data = stream.read(member.size + 1)
                if len(data) != member.size or hashlib.sha256(data).hexdigest() != info["sha256"]:
                    raise RuntimeError("Wake model checksum mismatch")
                (target / filename).write_bytes(data)
        (target / "__init__.py").write_text('"""Verified Cypher acoustic keyword models."""\n')
        (target / "keywords.txt").write_text(meta["keywords"], encoding="utf-8")
