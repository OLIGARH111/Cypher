"""Access codes (1.0): the app works only after activation with a code.

* Friend codes are signed with Ed25519. The app contains only the PUBLIC key, so codes cannot be forged by
  inspecting the program — signing needs the administrator code.
* The administrator code is the 32-byte private seed itself. Entering it gives the admin role: the app derives
  the key pair, checks it matches the built-in public key, and keeps the seed in the encrypted secret store so the
  admin panel can sign new codes.
* Everything works offline. Consequence: an already issued code cannot be revoked remotely — use expiry dates.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import re
import struct
import time
from pathlib import Path

from cryptography.exceptions import InvalidSignature
from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

PUBLIC_KEY = bytes.fromhex("31ed916ad49442977d71b5236f3756dcaacd343ba544ecc2098fcda9b60db93f")
CODE_VERSION = 1
FRIEND_PREFIX = "CPH1"
ADMIN_PREFIX = "CPHA"
_SECRET = "admin_seed"


class LicenseError(Exception):
    def __init__(self, code: str, message: str, status: int = 400):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status


def _b32(data: bytes) -> str:
    return base64.b32encode(data).decode().rstrip("=")


def _unb32(text: str) -> bytes:
    t = re.sub(r"[^A-Z2-7]", "", text.upper())
    return base64.b32decode(t + "=" * (-len(t) % 8))


def _group(prefix: str, body: str, n: int = 6) -> str:
    return prefix + "-" + "-".join(body[i:i + n] for i in range(0, len(body), n))


def _payload(code_id: bytes, issued_min: int, expires_min: int) -> bytes:
    return struct.pack(">B6sII", CODE_VERSION, code_id, issued_min, expires_min)


def parse_friend_code(code: str) -> dict:
    raw = re.sub(r"[^A-Z0-9]", "", (code or "").upper())
    if not raw.startswith(FRIEND_PREFIX):
        raise LicenseError("bad_code", "Неверный формат кода доступа")
    try:
        blob = _unb32(raw[len(FRIEND_PREFIX):])
    except (ValueError, base64.binascii.Error) as exc:
        raise LicenseError("bad_code", "Код доступа повреждён — проверьте, что скопировали его целиком") from exc
    if len(blob) != 15 + 64:
        raise LicenseError("bad_code", "Код доступа повреждён — проверьте, что скопировали его целиком")
    payload, sig = blob[:15], blob[15:]
    try:
        Ed25519PublicKey.from_public_bytes(PUBLIC_KEY).verify(sig, payload)
    except InvalidSignature as exc:
        raise LicenseError("forged", "Код доступа недействителен") from exc
    ver, code_id, issued, expires = struct.unpack(">B6sII", payload)
    if ver != CODE_VERSION:
        raise LicenseError("bad_code", "Код от другой версии программы")
    return {"id": code_id.hex(), "issued": issued * 60, "expires": expires * 60 if expires else None}


def seed_from_admin_code(code: str) -> bytes:
    raw = re.sub(r"[^A-Z0-9]", "", (code or "").upper())
    if not raw.startswith(ADMIN_PREFIX):
        raise LicenseError("bad_code", "Неверный формат кода")
    try:
        seed = _unb32(raw[len(ADMIN_PREFIX):])
    except (ValueError, base64.binascii.Error) as exc:
        raise LicenseError("bad_code", "Код администратора повреждён") from exc
    if len(seed) != 32:
        raise LicenseError("bad_code", "Код администратора повреждён")
    pub = Ed25519PrivateKey.from_private_bytes(seed).public_key().public_bytes(
        serialization.Encoding.Raw, serialization.PublicFormat.Raw)
    if pub != PUBLIC_KEY:
        raise LicenseError("forged", "Код администратора неверный")
    return seed


class LicenseService:
    def __init__(self, data_dir: Path, secrets, storage):
        self._path = data_dir / "license.json"
        self._issued_path = data_dir / "issued_codes.json"
        self._secrets = secrets
        self._storage = storage
        self._state = self._load(self._path, {})
        self._cached: tuple[float, dict] | None = None
        # 1.0.7: sign-in through Cipherion (cipherion.py) when no access code is entered.
        self.external = None

    @staticmethod
    def _load(path: Path, default):
        try:
            return json.loads(path.read_text("utf-8"))
        except (OSError, ValueError):
            return default

    @staticmethod
    def _save(path: Path, data) -> None:
        tmp = path.with_suffix(".tmp")
        tmp.write_text(json.dumps(data, ensure_ascii=False, indent=1), "utf-8")
        tmp.replace(path)

    # Status -------------------------------------------------------------------------------------------

    def status(self) -> dict:
        """{activated, role, label, expires, reason}. Cached for a few seconds (called on every request)."""
        now = time.time()
        if self._cached and now - self._cached[0] < 5:
            return self._cached[1]
        st = {"activated": False, "role": None, "label": "", "expires": None, "reason": ""}
        role = self._state.get("role")
        if role == "admin":
            try:
                seed = bytes.fromhex(self._secrets.get(_SECRET) or "")
                Ed25519PrivateKey.from_private_bytes(seed)  # validates length
                seed_from_admin_code(ADMIN_PREFIX + "-" + _b32(seed))
                st.update(activated=True, role="admin", label="Администратор")
            except Exception:  # noqa: BLE001 - seed missing/damaged → ask for the code again
                st["reason"] = "Нужно снова ввести код администратора"
        elif role == "user":
            try:
                info = parse_friend_code(self._state.get("code", ""))
                if info["expires"] and info["expires"] < now:
                    st["reason"] = "Срок действия кода доступа истёк — попросите новый код"
                else:
                    st.update(activated=True, role="user", label=self._state.get("label", ""), expires=info["expires"])
            except LicenseError as exc:
                st["reason"] = exc.message
        if not st["activated"] and self.external is not None:
            try:
                info = self.external()
            except Exception:  # noqa: BLE001
                info = None
            if info:
                st.update(activated=True, role="cipherion", label=info.get("label", "Cipherion"), reason="")
        self._cached = (now, st)
        return st

    def refresh(self) -> None:
        self._cached = None

    def is_admin(self) -> bool:
        return self.status()["role"] == "admin"

    # Activation ----------------------------------------------------------------------------------------

    def activate(self, code: str) -> dict:
        raw = re.sub(r"[^A-Z0-9]", "", (code or "").upper())
        if raw.startswith(ADMIN_PREFIX):
            seed = seed_from_admin_code(raw)
            self._secrets.set(_SECRET, seed.hex())
            self._state = {"role": "admin", "activated_at": time.time()}
        else:
            info = parse_friend_code(raw)
            if info["expires"] and info["expires"] < time.time():
                raise LicenseError("expired", "Срок действия этого кода уже истёк")
            self._state = {"role": "user", "code": code.strip(), "code_id": info["id"], "activated_at": time.time()}
        self._save(self._path, self._state)
        self._cached = None
        self._storage.log("license_activated", role=self._state["role"])
        return self.status()

    def deactivate(self) -> dict:
        self._state = {}
        self._secrets.delete(_SECRET)
        self._save(self._path, self._state)
        self._cached = None
        self._storage.log("license_deactivated")
        return self.status()

    # Admin: issuing codes -------------------------------------------------------------------------------

    def _seed(self) -> bytes:
        if not self.is_admin():
            raise LicenseError("forbidden", "Только для администратора", 403)
        return bytes.fromhex(self._secrets.get(_SECRET) or "")

    def signing_seed(self) -> bytes:
        return self._seed()

    def issue(self, label: str, days: int | None) -> dict:
        key = Ed25519PrivateKey.from_private_bytes(self._seed())
        code_id = os.urandom(6)
        issued = int(time.time() // 60)
        expires = issued + int(days) * 24 * 60 if days else 0
        payload = _payload(code_id, issued, expires)
        code = _group(FRIEND_PREFIX, _b32(payload + key.sign(payload)))
        item = {"id": code_id.hex(), "label": " ".join((label or "").split())[:60] or "Без имени", "code": code,
                "created": issued * 60, "expires": expires * 60 if expires else None}
        issued_list = self._load(self._issued_path, [])
        issued_list.insert(0, item)
        self._save(self._issued_path, issued_list[:500])
        self._storage.log("license_code_issued", id=item["id"], days=days or 0)
        return item

    def issued(self) -> list[dict]:
        self._seed()
        return self._load(self._issued_path, [])

    def forget_issued(self, code_id: str) -> bool:
        self._seed()
        items = self._load(self._issued_path, [])
        keep = [i for i in items if i["id"] != code_id]
        self._save(self._issued_path, keep)
        return len(keep) != len(items)

    @staticmethod
    def fingerprint(code: str) -> str:
        return hashlib.sha256(code.encode()).hexdigest()[:8]
