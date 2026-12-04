"""Build payload.zip (patch.json + changed backend files) for apply_patch.py.

    python build_payload.py --base <rev of 1.1.2> --base <rev of 1.1.3> --from 1.1.2 --to 1.1.4 --out dist/payload.zip

Run from the repository root. Files under src/backend that differ from --base are included;
"before" hashes come from --base, so the patch only applies over that exact release.
The NSIS wrapper, Authenticode and the update-channel signature in latest.json are separate steps.
"""
import argparse
import hashlib
import json
from pathlib import Path
import subprocess
import zipfile

SHELL_SHA256 = "6d0af625c931897455f9bac62e50e758043c20a6f177d20de70339b67467d8e8"  # Cypher.exe 1.0.9


def sha(data):
    return hashlib.sha256(data).hexdigest()


def base_file(rev, path):
    try:
        return subprocess.run(["git", "show", f"{rev}:src/{path}"], capture_output=True, check=True).stdout
    except subprocess.CalledProcessError:
        return None


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--base", action="append", required=True, help="git rev of a release this patch applies to; repeat for several")
    parser.add_argument("--from", dest="source", required=True)
    parser.add_argument("--to", dest="target", required=True)
    parser.add_argument("--out", type=Path, default=Path("dist/payload.zip"))
    args = parser.parse_args()
    root = Path("src")
    files = {}
    for path in sorted((root / "backend").rglob("*")):
        if not path.is_file() or "__pycache__" in path.parts or path.suffix == ".pyc":
            continue
        name = path.relative_to(root).as_posix()
        new = path.read_bytes()
        olds = [base_file(rev, name) for rev in args.base]
        if any(old != new for old in olds):
            files[name] = (olds, new)
    if not files:
        raise SystemExit("No changes against " + ", ".join(args.base))
    manifest = {"from_version": args.source, "to_version": args.target, "shell_sha256": SHELL_SHA256,
                "files": {n: {"before": sorted({sha(o) if o is not None else None for o in os if o != d}, key=str), "after": sha(d)} for n, (os, d) in files.items()}}
    args.out.parent.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(args.out, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("patch.json", json.dumps(manifest, indent=2))
        for name, (_, data) in files.items():
            archive.writestr(name, data)
    print(f"{args.out}: {len(files)} files")
    for name in files:
        print("  " + name)


if __name__ == "__main__":
    main()
