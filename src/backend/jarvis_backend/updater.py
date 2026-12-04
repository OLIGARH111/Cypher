"""In-app updates (1.0.2).

The app downloads `latest.json` from the update channel. The manifest is signed with the administrator key
(Ed25519, same public key as access codes), so nobody who gains access to the hosting can push a fake update:
the signature, the version, the download URL, the size and the SHA-256 of the installer are all verified before
anything runs. The installer is then started silently and restarts Cypher when it finishes.
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
import json
import logging
import os
import re
import shutil
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from urllib.parse import urlsplit

import httpx
from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

from . import __version__
from .license import PUBLIC_KEY

log = logging.getLogger("cipherion.updater")

MANIFEST_URL = os.environ.get(
    "CIPHERION_UPDATE_URL",
    "https://raw.githubusercontent.com/OLIGARH111/Cypher/main/latest.json",
)
SIGNED_FIELDS = ("version", "url", "sha256", "size", "notes", "published")
MAX_SIZE = 300 * 1024 * 1024
MAX_MANIFEST_SIZE = 64 * 1024


def _https_url(url: str) -> bool:
    try:
        parsed = urlsplit(url)
        return (parsed.scheme == "https" and bool(parsed.hostname) and
                parsed.username is None and parsed.password is None and
                not any(ord(c) <= 32 for c in url))
    except ValueError:
        return False


async def _secure_request(request: httpx.Request) -> None:
    if not _https_url(str(request.url)):
        raise UpdateError("bad_url", "Небезопасный адрес обновления — отменено")

# Tests inject an httpx transport here.
transport_factory = lambda: None  # noqa: E731


class UpdateError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _ver(v: str) -> tuple[int, ...]:
    parts = re.findall(r"\d+", str(v))[:4]
    return tuple(int(p) for p in parts) or (0,)


def canonical(manifest: dict) -> bytes:
    body = {k: manifest.get(k) for k in SIGNED_FIELDS}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def sign_manifest(manifest: dict, seed: bytes) -> dict:
    sig = Ed25519PrivateKey.from_private_bytes(seed).sign(canonical(manifest))
    return {**{k: manifest.get(k) for k in SIGNED_FIELDS}, "signature": base64.b64encode(sig).decode()}


def verify_manifest(manifest: dict) -> dict:
    if not isinstance(manifest, dict):
        raise UpdateError("bad_manifest", "Неверный файл обновления")
    try:
        sig = base64.b64decode(str(manifest.get("signature") or ""), validate=True)
        Ed25519PublicKey.from_public_bytes(PUBLIC_KEY).verify(sig, canonical(manifest))
    except (InvalidSignature, ValueError) as exc:
        raise UpdateError("bad_signature", "Подпись обновления не прошла проверку — обновление отклонено", 502) from exc
    if not isinstance(manifest.get("version"), str) or not re.fullmatch(r"\d+(\.\d+){1,3}", manifest["version"]):
        raise UpdateError("bad_manifest", "Неверная версия обновления")
    url = manifest.get("url")
    if not isinstance(url, str) or not _https_url(url):
        raise UpdateError("bad_manifest", "Обновление можно скачивать только по https")
    if not re.fullmatch(r"[0-9a-f]{64}", str(manifest.get("sha256") or "")):
        raise UpdateError("bad_manifest", "В файле обновления нет контрольной суммы")
    size = manifest.get("size")
    if type(size) is not int or not 0 < size <= MAX_SIZE:
        raise UpdateError("bad_manifest", "Неверный размер обновления")
    return manifest


class Updater:
    def __init__(self, storage):
        self._storage = storage
        self._cache: tuple[float, dict] | None = None
        self.progress = {"state": "idle", "downloaded": 0, "total": 0, "error": ""}
        self._task: asyncio.Task | None = None
        self._install_lock = asyncio.Lock()

    def _client(self, timeout: float = 15.0) -> httpx.AsyncClient:
        return httpx.AsyncClient(transport=transport_factory(), timeout=httpx.Timeout(timeout, connect=8.0),
                                 follow_redirects=True, event_hooks={"request": [_secure_request]},
                                 headers={"User-Agent": f"Cypher/{__version__}", "Accept-Encoding": "identity"})

    async def check(self, force: bool = False) -> dict:
        now = time.time()
        if not force and self._cache and now - self._cache[0] < 600:
            return self._cache[1]
        result = {"current": __version__, "available": False, "version": None, "notes": "", "error": ""}
        try:
            async with self._client() as c:
                async with c.stream("GET", MANIFEST_URL, params={"t": int(now)}) as r:
                    body = bytearray()
                    if r.headers.get("content-encoding", "identity").lower() != "identity":
                        raise UpdateError("bad_manifest", "Сжатый файл обновления отклонён")
                    async for chunk in r.aiter_bytes(8192):
                        body.extend(chunk)
                        if len(body) > MAX_MANIFEST_SIZE:
                            raise UpdateError("bad_manifest", "Файл обновления слишком большой")
            if r.status_code == 404:
                result["error"] = "Канал обновлений пока пуст"
            elif r.status_code >= 400:
                result["error"] = f"Сервер обновлений ответил {r.status_code}"
            else:
                m = verify_manifest(json.loads(body))
                result.update(version=m["version"], notes=m.get("notes") or "", published=m.get("published"),
                              size=m["size"], available=_ver(m["version"]) > _ver(__version__))
                result["_manifest"] = m
        except UpdateError as exc:
            result["error"] = exc.message
        except (httpx.HTTPError, ValueError) as exc:
            result["error"] = f"Нет связи с сервером обновлений ({exc.__class__.__name__})"
        self._cache = (now, result)
        return result

    @staticmethod
    def public(result: dict) -> dict:
        return {k: v for k, v in result.items() if not k.startswith("_")}

    async def install(self) -> dict:
        async with self._install_lock:
            if self.progress["state"] in ("downloading", "launching"):
                return self.progress
            info = await self.check(force=True)
            if not info.get("available"):
                raise UpdateError("no_update", info.get("error") or "Обновлений нет — у вас последняя версия")
            manifest = info["_manifest"]
            self.progress = {"state": "downloading", "downloaded": 0, "total": manifest["size"], "error": "",
                             "version": manifest["version"]}
            self._task = asyncio.create_task(self._download_and_run(manifest))
            return self.progress

    async def _download_and_run(self, m: dict) -> None:
        folder = None
        try:
            m = verify_manifest(m)
            folder = Path(tempfile.mkdtemp(prefix="cypher-update-"))
            target = folder / "Cypher_setup.exe"
            h = hashlib.sha256()
            async with self._client(timeout=120.0) as c:
                async with c.stream("GET", m["url"]) as r:
                    if r.status_code >= 400:
                        raise UpdateError("download", f"Не удалось скачать обновление (HTTP {r.status_code})")
                    if r.headers.get("content-encoding", "identity").lower() != "identity":
                        raise UpdateError("download", "Сжатый установщик отклонён")
                    with open(target, "xb") as f:
                        async for chunk in r.aiter_bytes(256 * 1024):
                            self.progress["downloaded"] += len(chunk)
                            if self.progress["downloaded"] > m["size"]:
                                raise UpdateError("size", "Файл обновления больше заявленного — отменено")
                            h.update(chunk)
                            f.write(chunk)
            if self.progress["downloaded"] != m["size"] or h.hexdigest() != m["sha256"]:
                raise UpdateError("checksum", "Контрольная сумма не совпала — обновление отклонено")
            self.progress["state"] = "launching"
            self._storage.log("update_launch", version=m["version"])
            await asyncio.sleep(0.5)
            self._launch(target)
        except UpdateError as exc:
            self.progress.update(state="error", error=exc.message)
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)
        except Exception:  # noqa: BLE001
            log.exception("update failed")
            self.progress.update(state="error", error="Ошибка обновления — повторите попытку")
            if folder is not None:
                shutil.rmtree(folder, ignore_errors=True)

    @staticmethod
    def _launch(installer: Path) -> None:
        if sys.platform != "win32":
            raise UpdateError("unsupported", "Установка обновлений доступна только в Windows")
        # Started through `cmd start` so the installer is not a child of Cypher: the installer closes the app
        # (and its process tree) before replacing files, then starts the new version itself.
        subprocess.Popen(f'cmd /c start "" "{installer}" /S /UPDATE', creationflags=0x08000000, close_fds=True)

    # Admin: prepare a signed manifest for a new installer ------------------------------------------------

    @staticmethod
    def make_manifest(installer_path: str, version: str, url: str, notes: str, seed: bytes) -> dict:
        p = Path((installer_path or "").strip().strip('"'))
        if not p.is_file() or p.suffix.lower() != ".exe":
            raise UpdateError("bad_file", "Укажите путь к файлу установщика .exe")
        if not re.fullmatch(r"\d+(\.\d+){1,3}", (version or "").strip()):
            raise UpdateError("bad_version", "Версия в формате 1.0.3")
        if not _https_url(url or ""):
            raise UpdateError("bad_url", "Ссылка на установщик должна начинаться с https://")
        h = hashlib.sha256()
        with open(p, "rb") as f:
            for chunk in iter(lambda: f.read(1024 * 1024), b""):
                h.update(chunk)
        manifest = {"version": version.strip(), "url": url.strip(), "sha256": h.hexdigest(), "size": p.stat().st_size,
                    "notes": (notes or "").strip()[:2000], "published": time.strftime("%Y-%m-%d")}
        signed = sign_manifest(manifest, seed)
        out = p.with_name("latest.json")
        out.write_text(json.dumps(signed, ensure_ascii=False, indent=2), "utf-8")
        return {"manifest": signed, "saved_to": str(out)}
