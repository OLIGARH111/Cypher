"""Encrypted local storage for API keys and other secrets.

Secrets are encrypted with Fernet (AES-128-CBC + HMAC-SHA256). The Fernet key itself
is protected differently per platform:

* Windows: the key is wrapped with DPAPI (CryptProtectData, current-user scope), so the
  file is useless when copied to another account or machine.
* Other platforms (development / CI): the key is stored in a file with 0600 permissions.

Secret values never leave this module through the HTTP API; only masked previews do.
"""

from __future__ import annotations

import json
import os
import sys
import threading
import tempfile
from pathlib import Path

from cryptography.fernet import Fernet, InvalidToken

KNOWN_SECRETS = ("groq_api_key", "openai_compat_api_key", "home_assistant_token")


class SecretStoreError(RuntimeError):
    pass


def _dpapi(data: bytes, protect: bool) -> bytes:
    import ctypes
    from ctypes import wintypes

    class DATA_BLOB(ctypes.Structure):
        _fields_ = [("cbData", wintypes.DWORD), ("pbData", ctypes.POINTER(ctypes.c_char))]

    crypt32 = ctypes.windll.crypt32
    kernel32 = ctypes.windll.kernel32
    buffer = ctypes.create_string_buffer(data, len(data))
    blob_in = DATA_BLOB(len(data), ctypes.cast(buffer, ctypes.POINTER(ctypes.c_char)))
    blob_out = DATA_BLOB()
    CRYPTPROTECT_UI_FORBIDDEN = 0x01
    if protect:
        ok = crypt32.CryptProtectData(
            ctypes.byref(blob_in), "JARVIS", None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
    else:
        ok = crypt32.CryptUnprotectData(
            ctypes.byref(blob_in), None, None, None, None,
            CRYPTPROTECT_UI_FORBIDDEN, ctypes.byref(blob_out),
        )
    if not ok:
        raise SecretStoreError(f"DPAPI call failed (error {ctypes.GetLastError()})")
    try:
        return ctypes.string_at(blob_out.pbData, blob_out.cbData)
    finally:
        kernel32.LocalFree(blob_out.pbData)


def _write_private(path: Path, data: bytes) -> None:
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    tmp = Path(name)
    try:
        with os.fdopen(fd, "wb") as fh:
            fh.write(data)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp, path)
    finally:
        tmp.unlink(missing_ok=True)


def mask(value: str) -> str:
    if len(value) <= 8:
        return "•" * len(value)
    return f"{value[:3]}…{value[-4:]}"


class SecretStore:
    def __init__(self, data_dir: Path, use_dpapi: bool | None = None):
        self._dir = data_dir
        self._key_path = data_dir / ("secrets.key.dpapi" if self._dpapi_enabled(use_dpapi) else "secrets.key")
        self._data_path = data_dir / "secrets.bin"
        self._use_dpapi = self._dpapi_enabled(use_dpapi)
        self._lock = threading.Lock()
        self._fernet = Fernet(self._load_or_create_key())

    @staticmethod
    def _dpapi_enabled(flag: bool | None) -> bool:
        return sys.platform == "win32" if flag is None else flag

    @property
    def protection(self) -> str:
        return "dpapi+fernet" if self._use_dpapi else "fernet+file-permissions"

    def _load_or_create_key(self) -> bytes:
        if self._key_path.exists():
            raw = self._key_path.read_bytes()
            return _dpapi(raw, protect=False) if self._use_dpapi else raw
        key = Fernet.generate_key()
        stored = _dpapi(key, protect=True) if self._use_dpapi else key
        _write_private(self._key_path, stored)
        return key

    def _read_all(self) -> dict[str, str]:
        if not self._data_path.exists():
            return {}
        try:
            plain = self._fernet.decrypt(self._data_path.read_bytes())
        except InvalidToken as exc:
            raise SecretStoreError("Secret storage cannot be decrypted (key mismatch or corruption)") from exc
        return json.loads(plain.decode("utf-8"))

    def _write_all(self, values: dict[str, str]) -> None:
        token = self._fernet.encrypt(json.dumps(values).encode("utf-8"))
        _write_private(self._data_path, token)

    def get(self, name: str) -> str | None:
        with self._lock:
            return self._read_all().get(name)

    def set(self, name: str, value: str) -> None:
        value = value.strip()
        if not value:
            raise ValueError("Secret value must not be empty")
        with self._lock:
            values = self._read_all()
            values[name] = value
            self._write_all(values)

    def delete(self, name: str) -> bool:
        with self._lock:
            values = self._read_all()
            existed = values.pop(name, None) is not None
            self._write_all(values)
            return existed

    def status(self) -> dict[str, dict[str, object]]:
        with self._lock:
            values = self._read_all()
        names = sorted(KNOWN_SECRETS)  # internal secrets (e.g. the admin seed) are never listed
        return {
            name: {"set": name in values, "preview": mask(values[name]) if name in values else None}
            for name in names
        }

    def wipe(self) -> None:
        with self._lock:
            for path in (self._data_path, self._key_path):
                if path.exists():
                    path.unlink()
            self._fernet = Fernet(self._load_or_create_key())

    def known_values(self) -> list[str]:
        """All stored secret values, used to redact them from logs and error messages."""
        with self._lock:
            return [v for v in self._read_all().values() if v]
