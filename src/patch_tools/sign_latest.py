"""Write a signed latest.json for an installer in the repository root.

    python src/patch_tools/sign_latest.py Cypher_1.1.3_x64-update.exe 1.1.3 --notes-file src/patch_tools/notes_1.1.3.txt

Run on your own computer from the repository root (needs the `cryptography` package, which Cypher's
bundled python\\python.exe already has). The administrator code (CPHA-...) is asked for interactively and is
not stored anywhere; it must match the public key built into the app. The format and canonical form are
the same as jarvis_backend.updater.sign_manifest, so the app verifies the result.
"""
import argparse
import base64
import getpass
import hashlib
import importlib.util
import json
from pathlib import Path
import sys
import time

from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey, Ed25519PublicKey

ROOT = Path(__file__).resolve().parents[2]
SIGNED_FIELDS = ("version", "url", "sha256", "size", "notes", "published")
BASE_URL = "https://raw.githubusercontent.com/OLIGARH111/Cypher/main/"


def load_license():
    spec = importlib.util.spec_from_file_location("cypher_license", ROOT / "src/backend/jarvis_backend/license.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = module
    spec.loader.exec_module(module)
    return module


def canonical(manifest):
    body = {k: manifest.get(k) for k in SIGNED_FIELDS}
    return json.dumps(body, ensure_ascii=False, sort_keys=True, separators=(",", ":")).encode()


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("installer")
    parser.add_argument("version")
    parser.add_argument("--notes-file", type=Path, required=True)
    parser.add_argument("--published", default=time.strftime("%Y-%m-%d"))
    parser.add_argument("--out", type=Path, default=ROOT / "latest.json")
    args = parser.parse_args()
    installer = (ROOT / args.installer).resolve()
    data = installer.read_bytes()
    manifest = {"version": args.version, "url": BASE_URL + installer.name, "sha256": hashlib.sha256(data).hexdigest(),
                "size": len(data), "notes": args.notes_file.read_text(encoding="utf-8").strip()[:2000],
                "published": args.published}
    license_module = load_license()
    seed = license_module.seed_from_admin_code(getpass.getpass("Код администратора (CPHA-...): "))
    signature = Ed25519PrivateKey.from_private_bytes(seed).sign(canonical(manifest))
    Ed25519PublicKey.from_public_bytes(license_module.PUBLIC_KEY).verify(signature, canonical(manifest))
    signed = {**manifest, "signature": base64.b64encode(signature).decode()}
    args.out.write_text(json.dumps(signed, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    print(f"{args.out}: {manifest['version']} {manifest['size']} bytes sha256 {manifest['sha256']}")


if __name__ == "__main__":
    main()
