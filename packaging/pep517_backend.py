"""Zero-dependency PEP 517 wheel backend bundling roundtable_rt and _data resources cleanly."""

from __future__ import annotations

import base64
import hashlib
import json
import sys
import zipfile
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = ROOT / "roundtable" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from roundtable_rt.constants import (  # noqa: E402
    CLI_API_VERSION,
    MAX_STATE_SCHEMA_VERSION,
    MIN_STATE_SCHEMA_VERSION,
    RUNTIME_VERSION,
    SPEECH_ACT_SCHEMA_VERSION,
)
from roundtable_rt.packaging import collect_runtime_data_files  # noqa: E402

DIST_NAME = "roundtable_agents"
DIST_VERSION = RUNTIME_VERSION


def _record_line(path: str, data: bytes) -> str:
    digest = base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")
    return f"{path},sha256={digest},{len(data)}"


def build_wheel(wheel_directory: str, config_settings=None, metadata_directory=None) -> str:
    wheel_name = f"{DIST_NAME}-{DIST_VERSION}-py3-none-any.whl"
    wheel_path = Path(wheel_directory) / wheel_name
    dist_info = f"{DIST_NAME}-{DIST_VERSION}.dist-info"

    pkg_dir = SCRIPTS_DIR / "roundtable_rt"
    files: dict[str, bytes] = {}
    for py_file in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts:
            continue
        rel = py_file.relative_to(pkg_dir).as_posix()
        files[f"roundtable_rt/{rel}"] = py_file.read_bytes()

    for rel, raw in collect_runtime_data_files(ROOT / "roundtable").items():
        files[f"roundtable_rt/_data/{rel}"] = raw

    manifest = {
        "runtime_version": RUNTIME_VERSION,
        "cli_api": CLI_API_VERSION,
        "state_schema": {"min": MIN_STATE_SCHEMA_VERSION, "max": MAX_STATE_SCHEMA_VERSION},
        "speech_act_schema": SPEECH_ACT_SCHEMA_VERSION,
        "files": {k: hashlib.sha256(v).hexdigest() for k, v in sorted(files.items())},
    }
    files["roundtable_rt/_data/manifest.json"] = (json.dumps(manifest, indent=2, sort_keys=True) + "\n").encode("utf-8")

    metadata_txt = (
        "Metadata-Version: 2.1\n"
        f"Name: roundtable-agents\n"
        f"Version: {DIST_VERSION}\n"
        "Summary: Local multi-agent roundtable orchestrator for Antigravity, Codex CLI, and Claude Code.\n"
        "Requires-Python: >=3.10\n"
    ).encode("utf-8")
    wheel_txt = (
        "Wheel-Version: 1.0\n"
        "Generator: roundtable-pep517\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    ).encode("utf-8")
    entry_points_txt = "[console_scripts]\nroundtable = roundtable_rt.cli:main\n".encode("utf-8")

    files[f"{dist_info}/METADATA"] = metadata_txt
    files[f"{dist_info}/WHEEL"] = wheel_txt
    files[f"{dist_info}/entry_points.txt"] = entry_points_txt

    record_lines = [_record_line(name, payload) for name, payload in sorted(files.items())]
    record_path = f"{dist_info}/RECORD"
    record_lines.append(f"{record_path},,")
    files[record_path] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for name, payload in sorted(files.items()):
            info = zipfile.ZipInfo(name, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, payload)
    return wheel_name


def get_requires_for_build_wheel(config_settings=None) -> list[str]:
    return []
