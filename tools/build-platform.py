#!/usr/bin/env python3
"""Build the CouchPotatoGameMachine platform ZIP for self-update/release."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import sys
import zipfile

ROOT = Path(__file__).resolve().parents[1]
OUT = ROOT / "dist" / "couchpotato-platform.zip"
INCLUDE_DIRS = ("platform", "deploy")
INCLUDE_FILES = ("README.md", "VERSION", "UPDATE_URL.txt", "CATALOG_URL.txt", "catalog.json", "Makefile")
SKIP_DIRS = {".git", "__pycache__", "dist", "out", "data", ".opencode"}


def collect() -> list[Path]:
    files: list[Path] = []
    for name in INCLUDE_FILES:
        p = ROOT / name
        if p.is_file():
            files.append(p)
    for name in INCLUDE_DIRS:
        base = ROOT / name
        if not base.is_dir():
            continue
        for dirpath, dirnames, filenames in os.walk(base):
            dirnames[:] = [d for d in sorted(dirnames) if d not in SKIP_DIRS]
            for fn in sorted(filenames):
                if fn.endswith(".pyc") or fn == ".DS_Store":
                    continue
                files.append(Path(dirpath) / fn)
    return sorted(set(files), key=lambda p: p.relative_to(ROOT).as_posix())


def main() -> int:
    version = (ROOT / "VERSION").read_text(encoding="utf-8-sig").strip() or "unknown"
    files = collect()
    OUT.parent.mkdir(parents=True, exist_ok=True)
    sums: list[str] = []
    with zipfile.ZipFile(OUT, "w", zipfile.ZIP_DEFLATED, compresslevel=9) as z:
        for p in files:
            arc = p.relative_to(ROOT).as_posix()
            digest = hashlib.sha256(p.read_bytes()).hexdigest()
            sums.append(f"{digest}  {arc}")
            z.write(p, arc)
        z.writestr("SHA256SUMS", "\n".join(sums) + "\n")
    print(f"Created {OUT.relative_to(ROOT)} ({OUT.stat().st_size} bytes, {len(files) + 1} entries), version {version}")
    return 0


if __name__ == "__main__":
    sys.exit(main())
