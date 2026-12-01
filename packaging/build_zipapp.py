#!/usr/bin/env python3
"""Build a deterministic Roundtable zipapp (.pyz) and companion SHA-256 digest file."""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path


def _main() -> int:
    repo_root = Path(__file__).resolve().parent.parent
    scripts_dir = repo_root / "roundtable" / "scripts"
    if str(scripts_dir) not in sys.path:
        sys.path.insert(0, str(scripts_dir))

    from roundtable_rt.packaging import build_zipapp_bytes

    parser = argparse.ArgumentParser(description="Build deterministic Roundtable zipapp (.pyz) and SHA-256 file.")
    parser.add_argument("--out-dir", default="dist", help="Output directory for .pyz and .sha256 artifacts")
    args = parser.parse_args()

    out_dir = Path(args.out_dir).expanduser().resolve()
    out_dir.mkdir(parents=True, exist_ok=True)
    pyz_bytes, sha256_hex, _ = build_zipapp_bytes(repo_root / "roundtable")
    archive_name = "roundtable.pyz"
    archive_path = out_dir / archive_name
    digest_path = out_dir / f"{archive_name}.sha256"

    archive_path.write_bytes(pyz_bytes)
    os.chmod(archive_path, 0o644)
    digest_path.write_text(f"{sha256_hex}  {archive_name}\n", encoding="utf-8")
    print(f"{archive_path}")
    print(f"{sha256_hex}  {archive_name}")
    return 0


if __name__ == "__main__":
    raise SystemExit(_main())
