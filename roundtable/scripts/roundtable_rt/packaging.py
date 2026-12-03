"""Immutable Python zipapp builder, user-space runtime installer, thin-skill sync, rollback, and self-verification."""

from __future__ import annotations

import ctypes
import errno
import hashlib
import importlib.resources as importlib_resources
import io
import json
import os
import re
import secrets
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import zipfile
from pathlib import Path
from typing import Any

from .adapters import global_skill_dirs as _adapter_global_skill_dirs
from .adapters import local_skill_dirs as _adapter_local_skill_dirs
from .config import get_external_fallback_state_root, validate_configured_state_root
from .constants import (
    CLI_API_VERSION,
    MAX_STATE_SCHEMA_VERSION,
    MIN_STATE_SCHEMA_VERSION,
    RUNTIME_VERSION,
    SPEECH_ACT_SCHEMA_VERSION,
    get_skill_dir,
    get_state_root,
)
from .git_ops import is_git_repo, resolve_repo_root
from .platform_compat import IS_WINDOWS, SUPPORTS_DIR_FD, private_temp_dir, directory_lock, is_link_like, is_pid_alive, is_windows_alias_stub, lock_fd, replace_file
from .platform_compat import lstat_is_link_like, validate_session_id
from .security import get_runtime_path, is_path_within, is_zipapp_runtime, resolve_safe_executable
from .storage import read_json

THIN_SKILL_TOP_FILES = ("SKILL.md",)
THIN_SKILL_DIRS = ("rules", "prompts")
SYSTEM_PYTHON_CANDIDATES: tuple[str, ...] = () if IS_WINDOWS else (
    "/usr/bin/python3",
    "/usr/local/bin/python3",
    "/opt/homebrew/bin/python3",
)
PYTHON_INSTALL_HINT = (
    "'winget install Python.Python.3.12' or https://www.python.org/downloads/windows/"
    if IS_WINDOWS
    else "'brew install python' on macOS or 'apt install python3' on Debian/Ubuntu"
)
LAUNCHER_NAME = "roundtable.cmd" if IS_WINDOWS else "roundtable"
# Git Bash (Claude Code's shell on Windows) does not resolve ``.cmd`` files, so Windows also
# gets an extensionless POSIX sh companion written alongside the committed ``roundtable.cmd``.
GIT_BASH_LAUNCHER_NAME = "roundtable"
HOME_SHIM_MARKERS = ("/.pyenv/", "/.local/share/mise/", "/.asdf/", "/.conda/", "/miniconda", "/anaconda")


def default_bin_dir() -> Path:
    return Path.home() / ".local" / "bin"


def launcher_path_for(bin_dir: Path) -> Path:
    return bin_dir / LAUNCHER_NAME


def global_skill_dirs() -> list[Path]:
    return _adapter_global_skill_dirs(Path.home())


def local_skill_dirs(project: Path) -> list[Path]:
    return _adapter_local_skill_dirs(project)


def _ignored_entry(name: str) -> bool:
    return name in ("__pycache__", ".skill_meta.json") or name.endswith(".pyc")


def content_hash(root: Path) -> str:
    """Deterministic SHA-256 over a skill directory's files, modes, and relative paths."""
    digest = hashlib.sha256()
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not _ignored_entry(name))
        for name in sorted(dirs + [name for name in files if not _ignored_entry(name)]):
            path = Path(directory) / name
            relative = os.fsencode(path.relative_to(root))
            digest.update(len(relative).to_bytes(8, "big") + relative)
            if lstat_is_link_like(path):
                digest.update(b"L" + hashlib.sha256(os.fsencode(os.readlink(path))).digest())
            elif path.is_dir():
                digest.update(b"D")
            else:
                if not path.is_file():
                    raise ValueError(f"Unsupported skill entry: {path}")
                digest.update(b"X" if path.stat().st_mode & 0o111 else b"F")
                with path.open("rb") as handle:
                    file_hash = hashlib.sha256()
                    for chunk in iter(lambda: handle.read(65536), b""):
                        file_hash.update(chunk)
                digest.update(file_hash.digest())
    return digest.hexdigest()


def _probe_python(candidate: str) -> tuple[bool, str | None]:
    if not candidate or not os.path.isabs(candidate):
        return False, None
    path = Path(candidate)
    if not path.is_file() or not os.access(path, os.X_OK):
        return False, None
    try:
        proc = subprocess.run(
            [
                str(path),
                "-I",
                "-B",
                "-c",
                "import sys; print(f'{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}'); "
                "sys.exit(sys.version_info < (3, 10))",
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.TimeoutExpired):
        return False, None
    ver = proc.stdout.strip().splitlines()[-1].strip() if proc.stdout.strip() else None
    return proc.returncode == 0, ver


def _is_home_shim_python(path_str: str) -> bool:
    norm = path_str.replace("\\", "/")
    return any(marker in norm for marker in HOME_SHIM_MARKERS)


def select_python_interpreter(preferred: str | None = None) -> tuple[str, str, list[str]]:
    """Select an absolute Python 3.10+ interpreter, preferring sandbox-visible system paths."""
    warnings: list[str] = []
    if preferred is not None:
        expanded = os.path.realpath(os.path.expanduser(preferred))
        ok, ver = _probe_python(expanded)
        if not ok or ver is None:
            raise RuntimeError(
                f"PYTHON_VERSION_UNSUPPORTED: --python {preferred!r} is missing or older than Python 3.10. "
                f"Install Python 3.10+ (e.g. {PYTHON_INSTALL_HINT})."
            )
        if _is_home_shim_python(expanded):
            warnings.append(
                f"Selected Python {expanded} is inside a user-home version manager and may be hidden inside host sandboxes."
            )
        return expanded, ver, warnings

    tried: set[str] = set()
    for cand in SYSTEM_PYTHON_CANDIDATES:
        if not os.path.exists(cand):
            continue
        real = os.path.realpath(cand)
        for p in (cand, real):
            if p in tried:
                continue
            tried.add(p)
            ok, ver = _probe_python(p)
            if ok and ver is not None:
                return p, ver, warnings

    fallback_candidates: list[str] = []
    if IS_WINDOWS:
        # Prefer the interpreter running the installer; venv interpreters point at their base install.
        for running in (getattr(sys, "_base_executable", None), sys.executable):
            if running and not is_windows_alias_stub(running):
                fallback_candidates.append(os.path.realpath(running))
        for name in ("python", "python3"):
            path_py = resolve_safe_executable(name)
            if path_py and not is_windows_alias_stub(path_py):
                fallback_candidates.append(path_py)
    else:
        path_py = resolve_safe_executable("python3")
        if path_py:
            fallback_candidates.append(path_py)
        if sys.executable:
            fallback_candidates.append(os.path.realpath(sys.executable))

    shim_candidates: list[str] = []
    for cand in fallback_candidates:
        if cand in tried:
            continue
        tried.add(cand)
        if _is_home_shim_python(cand):
            shim_candidates.append(cand)
            continue
        ok, ver = _probe_python(cand)
        if ok and ver is not None:
            return cand, ver, warnings

    for cand in shim_candidates:
        ok, ver = _probe_python(cand)
        if ok and ver is not None:
            warnings.append(
                f"Selected Python {cand} is inside a user-home version manager; "
                "host sandboxes may hide it. Install system Python 3.10+ for best sandbox compatibility."
            )
            return cand, ver, warnings

    raise RuntimeError(
        "PYTHON_310_REQUIRED: Python 3.10+ is required to install and run Roundtable. "
        f"Install Python 3.10+ (e.g. {PYTHON_INSTALL_HINT}, or 'uv python install 3.12') and retry."
    )


def collect_runtime_data_files(skill_source: Path) -> dict[str, bytes]:
    """Collect SKILL.md, rules/, prompts/, schemas/, and templates/ bytes keyed by relative path."""
    data: dict[str, bytes] = {}
    skill_md = skill_source / "SKILL.md"
    if not skill_md.is_file():
        raise FileNotFoundError(f"Required skill file missing: {skill_md}")
    data["SKILL.md"] = skill_md.read_bytes()

    for folder in ("rules", "prompts", "schemas", "templates"):
        src_folder = skill_source / folder
        if not src_folder.is_dir():
            continue
        for data_file in sorted(src_folder.rglob("*")):
            if _ignored_entry(data_file.name) or data_file.is_dir():
                continue
            if lstat_is_link_like(data_file) or not data_file.is_file():
                raise ValueError(f"Unsupported skill entry: {data_file}")
            rel = data_file.relative_to(skill_source).as_posix()
            data[rel] = data_file.read_bytes()
    return data


def build_zipapp_bytes(skill_source: Path | None = None) -> tuple[bytes, str, dict[str, Any]]:
    """Build a deterministic, stdlib-only Python zipapp (.pyz) embedding code, thin skill docs, schema, template, and manifest."""
    source = (skill_source or get_skill_dir()).resolve()
    bundled_pkg = get_runtime_path().parent
    if skill_source is None and (bundled_pkg / "_data" / "SKILL.md").is_file():
        pkg_dir = bundled_pkg
        source = pkg_dir / "_data"
    else:
        pkg_dir = source / "scripts" / "roundtable_rt"
    if not pkg_dir.is_dir():
        raise FileNotFoundError(f"Runtime package directory not found: {pkg_dir}")

    entries: dict[str, bytes] = {}
    entries["__main__.py"] = (
        "from roundtable_rt.cli import main\n\n"
        'if __name__ == "__main__":\n'
        "    raise SystemExit(main())\n"
    ).encode("utf-8")

    for py_file in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in py_file.parts or "_data" in py_file.relative_to(pkg_dir).parts:
            continue
        rel = py_file.relative_to(pkg_dir).as_posix()
        entries[f"roundtable_rt/{rel}"] = py_file.read_bytes()

    for rel, raw in collect_runtime_data_files(source).items():
        entries[f"roundtable_rt/_data/{rel}"] = raw

    file_hashes = {
        arcname: hashlib.sha256(payload).hexdigest()
        for arcname, payload in sorted(entries.items())
    }
    manifest: dict[str, Any] = {
        "runtime_version": RUNTIME_VERSION,
        "cli_api": CLI_API_VERSION,
        "state_schema": {
            "min": MIN_STATE_SCHEMA_VERSION,
            "max": MAX_STATE_SCHEMA_VERSION,
        },
        "speech_act_schema": SPEECH_ACT_SCHEMA_VERSION,
        "files": file_hashes,
    }
    entries["roundtable_rt/_data/manifest.json"] = (
        json.dumps(manifest, indent=2, sort_keys=True) + "\n"
    ).encode("utf-8")

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for arcname in sorted(entries):
            info = zipfile.ZipInfo(arcname, date_time=(2026, 1, 1, 0, 0, 0))
            info.compress_type = zipfile.ZIP_DEFLATED
            info.external_attr = 0o644 << 16
            zf.writestr(info, entries[arcname])

    pyz_bytes = buf.getvalue()
    archive_sha256 = hashlib.sha256(pyz_bytes).hexdigest()
    return pyz_bytes, archive_sha256, manifest


def verify_expected_digest(
    actual_sha256: str,
    expected_sha256: str | None = None,
    sha256_file: Path | None = None,
) -> None:
    """Verify an archive SHA-256 against an externally provided digest before installation."""
    expected = expected_sha256.strip().lower() if expected_sha256 else None
    if sha256_file is not None:
        raw = sha256_file.read_text(encoding="utf-8").strip().splitlines()
        tokens = [line.strip().split()[0].lower() for line in raw if line.strip() and not line.strip().startswith("#")]
        if not tokens:
            raise ValueError(f"Empty SHA-256 digest file: {sha256_file}")
        file_expected = tokens[0]
        if expected and expected != file_expected:
            raise ValueError("Conflicting --expected-sha256 and --sha256-file values")
        expected = file_expected
    if expected is None:
        return
    if len(expected) != 64 or any(c not in "0123456789abcdef" for c in expected):
        raise ValueError(f"INVALID_SHA256: expected 64 hex characters, got {expected!r}")
    if actual_sha256.lower() != expected:
        raise ValueError(
            f"DIGEST_MISMATCH: archive SHA-256 {actual_sha256} does not match expected {expected}"
        )


def _render_cmd_launcher(
    python_path: str,
    archive_path: Path,
    version: str,
    previous_name: str | None = None,
) -> str:
    prev_tok = previous_name or "none"
    return (
        "@echo off\r\n"
        f"rem roundtable-launcher version={version} archive={archive_path.name} previous={prev_tok}\r\n"
        "setlocal DisableDelayedExpansion\r\n"
        f'set "PY={python_path}"\r\n'
        f'set "ARCHIVE={archive_path}"\r\n'
        'if not exist "%PY%" (\r\n'
        "  echo roundtable: Python 3.10+ interpreter not found at %PY%. Install Python 3.10+ and re-run installation. 1>&2\r\n"
        "  exit /b 127\r\n"
        ")\r\n"
        '"%PY%" -I -B -c "import sys; sys.exit(sys.version_info < (3, 10))" 2>nul\r\n'
        "if errorlevel 1 (\r\n"
        "  echo roundtable: Python 3.10+ is required. Install Python 3.10+ and re-run installation. 1>&2\r\n"
        "  exit /b 127\r\n"
        ")\r\n"
        'if not exist "%ARCHIVE%" (\r\n'
        "  echo roundtable: runtime archive missing at %ARCHIVE%. Re-run installation. 1>&2\r\n"
        "  exit /b 127\r\n"
        ")\r\n"
        '"%PY%" -I -B "%ARCHIVE%" %*\r\n'
        "exit /b %ERRORLEVEL%\r\n"
    )


def _render_launcher_script(
    python_path: str,
    archive_path: Path,
    version: str,
    previous_name: str | None = None,
    *,
    posix_sh: bool = False,
) -> str:
    if IS_WINDOWS and not posix_sh:
        return _render_cmd_launcher(python_path, archive_path, version, previous_name)
    archive_text = str(archive_path)
    if IS_WINDOWS:
        # Git Bash accepts drive-letter paths written with forward slashes.
        python_path = python_path.replace("\\", "/")
        archive_text = archive_text.replace("\\", "/")
    py_q = shlex.quote(python_path)
    arch_q = shlex.quote(archive_text)
    prev_tok = previous_name or "none"
    return (
        "#!/bin/sh\n"
        "set -eu\n"
        f"# roundtable-launcher version={version} archive={archive_path.name} previous={prev_tok}\n"
        f"PY={py_q}\n"
        f"ARCHIVE={arch_q}\n"
        'if [ ! -x "$PY" ]; then\n'
        f'  echo "roundtable: Python 3.10+ interpreter not found at $PY. Install Python 3.10+ (e.g. {PYTHON_INSTALL_HINT}) and re-run installation." >&2\n'
        "  exit 127\n"
        "fi\n"
        'if ! "$PY" -I -B -c \'import sys; sys.exit(sys.version_info < (3, 10))\' 2>/dev/null; then\n'
        '  echo "roundtable: Python 3.10+ is required ($PY is older). Install Python 3.10+ and re-run installation." >&2\n'
        "  exit 127\n"
        "fi\n"
        'if [ ! -r "$ARCHIVE" ]; then\n'
        '  echo "roundtable: runtime archive missing at $ARCHIVE. Re-run installation." >&2\n'
        "  exit 127\n"
        "fi\n"
        'exec "$PY" -I -B "$ARCHIVE" "$@"\n'
    )


def _valid_archive_name(value: Any) -> bool:
    return isinstance(value, str) and re.fullmatch(
        r"roundtable-[A-Za-z0-9][A-Za-z0-9._+-]*-[0-9a-f]{12}\.pyz", value
    ) is not None


def _launcher_for_installation(meta: dict[str, Any], store_dir: Path) -> str | None:
    current, previous = meta.get("current"), meta.get("previous")
    python, version = meta.get("python"), meta.get("version")
    if not _valid_archive_name(current) or (previous is not None and not _valid_archive_name(previous)):
        return None
    if not isinstance(python, str) or not os.path.isabs(python) or any(c in python for c in "\n\r\x00"):
        return None
    # The Windows launcher embeds both paths in cmd.exe ``set "..."`` lines.
    if IS_WINDOWS and any(c in python + str(store_dir) for c in '"%!^&|<>'):
        return None
    if not isinstance(version, str) or re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]*", version) is None:
        return None
    return _render_launcher_script(python, store_dir / current, version, previous)


def _read_launcher(launcher_path: Path) -> str | None:
    if lstat_is_link_like(launcher_path) or not launcher_path.is_file() or not os.access(launcher_path, os.X_OK):
        return None
    try:
        return launcher_path.read_bytes().decode("utf-8")
    except (OSError, UnicodeError):
        return None


def _atomic_write_text(path: Path, content: str, mode: int) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}-stage-", dir=path.parent)
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="") as handle:
            handle.write(content)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(tmp_path, mode)
        replace_file(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _session_install_blockers(state_roots: list[Path]) -> list[str]:
    blockers: list[str] = []
    checked: set[Path] = set()
    for root in state_roots:
        resolved_root = Path(root).expanduser().resolve()
        if resolved_root in checked:
            continue
        checked.add(resolved_root)
        for state_path in sorted((resolved_root / "sessions").glob("*/state.json")):
            try:
                state = read_json(state_path)
            except FileNotFoundError:
                continue
            except (OSError, ValueError) as exc:
                blockers.append(f"Cannot read saved session at {state_path}. {exc}")
                continue
            if not isinstance(state, dict):
                blockers.append(f"Cannot verify saved session status at {state_path}.")
                continue
            call = state.get("active_call") or {}
            if not isinstance(call, dict):
                blockers.append(f"Cannot verify active call at {state_path}.")
                continue
            running = any(
                type(pid) is int and is_pid_alive(pid) for pid in (call.get("pid"), call.get("host_pid"))
            )
            active = state.get("status") == "active"
            if not (active or running):
                continue
            try:
                session_id = validate_session_id(state_path.parent.name)
            except ValueError:
                blockers.append(f"Cannot manage a session with an invalid ID at {state_path}.")
                continue

            message = f"Session {session_id} (state directory: {resolved_root})."
            if running:
                message += " Wait for the current call to finish."
            else:
                message += " The session is open with no running call."
            if active:
                message += " If the session is still active, run" if running else " Run"
                message += (
                    f" 'roundtable pause {session_id}' to pause it, or"
                    f" 'roundtable phase {session_id} aborted' to end it and keep its records."
                )
            blockers.append(message)
    return blockers


def require_inactive_sessions(state_roots: list[Path]) -> None:
    blockers = _session_install_blockers(state_roots)
    if blockers:
        raise ValueError("\n".join([
            f"Installation blocked by session records ({len(blockers)}).",
            *blockers,
            "Run 'roundtable list' to see saved sessions in the current state directory.",
            "Retry after resolving the listed blockers, or use --force to install now.",
        ]))


_INSTALLATION_FIELDS = ("current", "previous", "version", "cli_api", "sha256", "python", "python_version")


def _committed_installation(
    meta: dict[str, Any], launcher_text: str | None, store_dir: Path,
) -> dict[str, Any]:
    """The complete launcher is the commit point for an installation change."""
    if launcher_text is not None and launcher_text == _launcher_for_installation(meta, store_dir):
        return meta
    before_swap = meta.get("before_launcher_swap")
    if isinstance(before_swap, dict) and launcher_text is not None:
        if launcher_text == _launcher_for_installation(before_swap, store_dir):
            return {**meta, **{key: before_swap.get(key) for key in _INSTALLATION_FIELDS}}
    return {}


def _read_and_reconcile_meta(store_dir: Path, launcher_path: Path) -> dict[str, Any]:
    meta_path = store_dir / "current.json"
    if not meta_path.is_file():
        return {}
    try:
        meta = read_json(meta_path)
    except (OSError, ValueError):
        return {}
    if not isinstance(meta, dict):
        return {}
    return _committed_installation(meta, _read_launcher(launcher_path), store_dir)


def _commit_installation(
    store_dir: Path, launcher_path: Path, current: dict[str, Any], updated: dict[str, Any],
) -> None:
    launcher = _launcher_for_installation(updated, store_dir)
    if launcher is None:
        raise ValueError("INSTALLATION_INVALID: unsafe archive name or Python path")
    record = {**updated, "before_launcher_swap": {key: current.get(key) for key in _INSTALLATION_FIELDS}}
    _atomic_write_text(store_dir / "current.json", json.dumps(record, indent=2) + "\n", 0o644)
    _atomic_write_text(launcher_path, launcher, 0o755)
    if IS_WINDOWS:
        companion = launcher_path.with_name(GIT_BASH_LAUNCHER_NAME)
        if not lstat_is_link_like(companion):
            _atomic_write_text(
                companion,
                _render_launcher_script(
                    updated["python"], store_dir / updated["current"], updated["version"], updated.get("previous"),
                    posix_sh=True,
                ),
                0o755,
            )


def _git_bash_companion_issue(launcher_path: Path, store_dir: Path, meta: dict[str, Any]) -> str | None:
    """Windows: the extensionless Git Bash launcher must select the same archive and Python as roundtable.cmd."""
    companion = launcher_path.with_name(GIT_BASH_LAUNCHER_NAME)
    if lstat_is_link_like(companion) or not companion.is_file():
        return f"GIT_BASH_LAUNCHER_MISSING: regular Git Bash launcher not found at {companion}; re-run installation"
    try:
        text = companion.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return f"GIT_BASH_LAUNCHER_INVALID: cannot read {companion}: {exc}"
    expected = _render_launcher_script(
        meta["python"], store_dir / meta["current"], meta["version"], meta.get("previous"), posix_sh=True,
    )
    if text != expected:
        return f"GIT_BASH_LAUNCHER_MISMATCH: {companion} differs from the committed installation; re-run installation"
    return None


def install_runtime(
    *,
    skill_source: Path | None = None,
    archive_file: Path | None = None,
    bin_dir: Path | None = None,
    python_path: str | None = None,
    expected_sha256: str | None = None,
    sha256_file: Path | None = None,
) -> dict[str, Any]:
    """Install an immutable versioned .pyz under <bin_dir>/.roundtable/ and atomically update <bin_dir>/roundtable.

    Record both states before swapping the launcher so interrupted updates still
    resolve to the committed executable. Older archives remain available to callers
    in projects whose sessions are outside the current state directory.
    """
    target_bin = (bin_dir or default_bin_dir()).expanduser().resolve()
    store_dir = target_bin / ".roundtable"
    target_bin.mkdir(parents=True, exist_ok=True)
    store_dir.mkdir(parents=True, exist_ok=True)
    os.chmod(store_dir, 0o755)

    py_bin, py_ver, warnings = select_python_interpreter(python_path)

    # When invoked from an installed zipapp with no explicit source/archive, reuse the running archive.
    if archive_file is None and skill_source is None and is_zipapp_runtime():
        archive_file = get_runtime_path()

    if archive_file is not None:
        pyz_bytes = archive_file.read_bytes()
        archive_sha256 = hashlib.sha256(pyz_bytes).hexdigest()
        with zipfile.ZipFile(io.BytesIO(pyz_bytes), "r") as zf:
            manifest = json.loads(zf.read("roundtable_rt/_data/manifest.json").decode("utf-8"))
        version = str(manifest.get("runtime_version") or RUNTIME_VERSION)
    else:
        pyz_bytes, archive_sha256, manifest = build_zipapp_bytes(skill_source)
        version = str(manifest["runtime_version"])

    verify_expected_digest(archive_sha256, expected_sha256=expected_sha256, sha256_file=sha256_file)

    archive_name = f"roundtable-{version}-{archive_sha256[:12]}.pyz"
    if not _valid_archive_name(archive_name):
        raise ValueError("INSTALLATION_INVALID: invalid runtime version in archive manifest")
    archive_path = store_dir / archive_name
    launcher_path = launcher_path_for(target_bin)

    with directory_lock(store_dir):
        if lstat_is_link_like(launcher_path):
            raise ValueError(f"Refusing to overwrite symlink launcher: {launcher_path}")

        if not archive_path.exists() or hashlib.sha256(archive_path.read_bytes()).hexdigest() != archive_sha256:
            fd, tmp_name = tempfile.mkstemp(prefix=".pyz-stage-", dir=store_dir)
            tmp_pyz = Path(tmp_name)
            try:
                with os.fdopen(fd, "wb") as handle:
                    handle.write(pyz_bytes)
                    handle.flush()
                    os.fsync(handle.fileno())
                os.chmod(tmp_pyz, 0o644)
                replace_file(tmp_pyz, archive_path)
            finally:
                if tmp_pyz.exists():
                    try:
                        tmp_pyz.unlink()
                    except OSError:
                        pass

        # Smoke-verify staged .pyz before committing metadata or flipping launcher.
        smoke = subprocess.run(
            [py_bin, "-I", "-B", str(archive_path), "capabilities", "--json"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=15,
            check=False,
        )
        if smoke.returncode != 0:
            raise RuntimeError(
                f"STAGED_RUNTIME_SMOKE_FAILED: staged archive failed capabilities check: {smoke.stderr.strip()}"
            )

        prev_meta = _read_and_reconcile_meta(store_dir, launcher_path)
        old_current = prev_meta.get("current")
        previous = old_current if (old_current and old_current != archive_name) else prev_meta.get("previous")
        history = [h for h in (prev_meta.get("history") or []) if isinstance(h, str) and h != archive_name]
        history.insert(0, archive_name)

        new_meta: dict[str, Any] = {
            "current": archive_name,
            "previous": previous if previous != archive_name else None,
            "version": version,
            "cli_api": manifest.get("cli_api", CLI_API_VERSION),
            "sha256": archive_sha256,
            "python": py_bin,
            "python_version": py_ver,
            "archives": {
                **(prev_meta.get("archives") if isinstance(prev_meta.get("archives"), dict) else {}),
                archive_name: {
                    "version": version,
                    "sha256": archive_sha256,
                    "cli_api": manifest.get("cli_api", CLI_API_VERSION),
                },
            },
            "history": history[:10],
        }

        _commit_installation(store_dir, launcher_path, prev_meta, new_meta)

    return {
        "launcher": str(launcher_path),
        "archive": str(archive_path),
        "version": version,
        "sha256": archive_sha256,
        "python": py_bin,
        "python_version": py_ver,
        "previous": new_meta.get("previous"),
        "pruned": [],
        "warnings": warnings,
    }


def runtime_status(bin_dir: Path | None = None) -> dict[str, Any]:
    target_bin = (bin_dir or default_bin_dir()).expanduser().resolve()
    store_dir = target_bin / ".roundtable"
    launcher_path = launcher_path_for(target_bin)
    archives = sorted(p.name for p in store_dir.glob("roundtable-*.pyz")) if store_dir.is_dir() else []
    meta = _read_and_reconcile_meta(store_dir, launcher_path)
    return {
        "bin_dir": str(target_bin),
        "launcher": str(launcher_path),
        "launcher_exists": _read_launcher(launcher_path) is not None,
        "current": meta.get("current"),
        "previous": meta.get("previous"),
        "version": meta.get("version"),
        "sha256": meta.get("sha256"),
        "python": meta.get("python"),
        "installed_archives": archives,
    }


def rollback_runtime(bin_dir: Path | None = None) -> dict[str, Any]:
    """Atomically switch <bin_dir>/roundtable back to the previously retained immutable .pyz."""
    target_bin = (bin_dir or default_bin_dir()).expanduser().resolve()
    store_dir = target_bin / ".roundtable"
    meta_path = store_dir / "current.json"
    launcher_path = launcher_path_for(target_bin)
    if not meta_path.is_file() and not launcher_path.is_file():
        raise FileNotFoundError(f"No installed Roundtable runtime metadata at {meta_path}")

    with directory_lock(store_dir):
        meta = _read_and_reconcile_meta(store_dir, launcher_path)
        current = meta.get("current")
        previous = meta.get("previous")
        if not previous:
            raise ValueError("ROLLBACK_UNAVAILABLE: no previous runtime version is retained")
        prev_path = store_dir / previous
        if not prev_path.is_file():
            raise FileNotFoundError(f"ROLLBACK_ARCHIVE_MISSING: {prev_path} does not exist")

        archives_map = meta.get("archives") if isinstance(meta.get("archives"), dict) else {}
        prev_info = archives_map.get(previous) or {}
        actual_sha = hashlib.sha256(prev_path.read_bytes()).hexdigest()
        if prev_info.get("sha256") != actual_sha:
            raise ValueError(f"DIGEST_MISMATCH: retained rollback archive {prev_path} failed SHA-256 verification")

        py_bin = meta.get("python")
        ok, py_ver = _probe_python(py_bin) if py_bin else (False, None)
        if not ok or py_ver is None:
            py_bin, py_ver, _ = select_python_interpreter()

        prev_ver = str(prev_info.get("version") or "unknown")
        updated_meta = dict(meta)
        updated_meta["current"] = previous
        updated_meta["previous"] = current
        updated_meta["version"] = prev_ver
        updated_meta["sha256"] = actual_sha
        updated_meta["python"] = py_bin
        updated_meta["python_version"] = py_ver

        _commit_installation(store_dir, launcher_path, meta, updated_meta)

    return {
        "rolled_back_from": current,
        "current": previous,
        "version": prev_ver,
        "sha256": actual_sha,
        "launcher": str(launcher_path),
    }


def _exchange_dirs(left_fd: int, left: str, right_fd: int, right: str) -> bool:
    """Use Linux renameat2 RENAME_EXCHANGE when supported for atomic replacement."""
    try:
        libc = ctypes.CDLL(None, use_errno=True)
    except OSError:
        return False
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        return False
    if renameat2(left_fd, os.fsencode(left), right_fd, os.fsencode(right), 2) == 0:
        return True
    error = ctypes.get_errno()
    if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        return False
    raise OSError(error, os.strerror(error))


def _collect_bundled_thin_skill_files() -> dict[str, bytes] | None:
    """Read Markdown-only thin skill files from bundled ``roundtable_rt/_data/`` if present."""
    try:
        data_root = importlib_resources.files("roundtable_rt").joinpath("_data")
        skill_ref = data_root.joinpath("SKILL.md")
        if not skill_ref.is_file():
            return None
        files: dict[str, bytes] = {"SKILL.md": skill_ref.read_bytes()}
        for folder in THIN_SKILL_DIRS:
            sub = data_root.joinpath(folder)
            if not sub.is_dir():
                continue
            for item in sorted(sub.iterdir(), key=lambda entry: entry.name):
                if item.is_file() and item.name.lower().endswith(".md"):
                    files[f"{folder}/{item.name}"] = item.read_bytes()
        return files
    except (FileNotFoundError, ModuleNotFoundError, NotADirectoryError, OSError):
        return None


def _stage_thin_skill_tree(source: Path | None, staged: Path, launcher_path: Path) -> dict[str, Any]:
    """Populate a thin declarative skill directory containing ONLY Markdown docs (zero executable scripts)."""
    staged.mkdir(parents=True, exist_ok=True)
    use_source_dir = source is not None and (source / "SKILL.md").is_file()

    if use_source_dir:
        assert source is not None
        for fname in THIN_SKILL_TOP_FILES:
            src = source / fname
            if not src.is_file():
                raise FileNotFoundError(f"Required skill file missing: {src}")
            shutil.copy2(src, staged / fname)
            os.chmod(staged / fname, 0o644)

        for folder in THIN_SKILL_DIRS:
            src_dir = source / folder
            if not src_dir.is_dir():
                continue
            dst_dir = staged / folder
            dst_dir.mkdir(parents=True, exist_ok=True)
            for item in sorted(src_dir.rglob("*")):
                if _ignored_entry(item.name) or item.is_dir():
                    continue
                if lstat_is_link_like(item) or not item.is_file():
                    raise ValueError(f"Unsupported skill entry: {item}")
                if item.suffix.lower() != ".md":
                    continue
                rel = item.relative_to(src_dir)
                out_file = dst_dir / rel
                out_file.parent.mkdir(parents=True, exist_ok=True)
                shutil.copy2(item, out_file)
                os.chmod(out_file, 0o644)
    else:
        bundled = _collect_bundled_thin_skill_files()
        if bundled is None:
            raise FileNotFoundError(
                f"Required skill source not found (source={source}; pass --source or run from bundled zipapp/wheel)"
            )
        for rel_posix, raw in sorted(bundled.items()):
            out_file = staged / rel_posix
            out_file.parent.mkdir(parents=True, exist_ok=True)
            out_file.write_bytes(raw)
            os.chmod(out_file, 0o644)

    metadata = {
        "version": RUNTIME_VERSION,
        "cli_api": CLI_API_VERSION,
        "thin_skill": True,
        "managed": True,
        "runtime_launcher": str(launcher_path),
        "content_sha256": content_hash(staged),
    }
    (staged / ".skill_meta.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
    return metadata


def thin_skill_source_hash(source: Path | None, launcher_path: Path | None = None) -> str:
    with tempfile.TemporaryDirectory(prefix=".roundtable-hash-", dir=private_temp_dir()) as tmp:
        staged = Path(tmp) / "skill"
        meta = _stage_thin_skill_tree(source, staged, launcher_path or launcher_path_for(default_bin_dir()))
        return str(meta["content_sha256"])


_DIRECTORY_FLAGS = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)


def _skill_target_exists(parent_fd: int, name: str) -> bool:
    try:
        mode = os.stat(name, dir_fd=parent_fd, follow_symlinks=False).st_mode
    except FileNotFoundError:
        return False
    if not stat.S_ISDIR(mode):
        raise ValueError(f"Install target must be a real directory: {name}")
    return True


def _copy_staged_skill(source: Path, fd: int) -> None:
    for item in sorted(source.iterdir()):
        if item.is_dir():
            os.mkdir(item.name, dir_fd=fd)
            child = os.open(item.name, _DIRECTORY_FLAGS, dir_fd=fd)
            try:
                _copy_staged_skill(item, child)
            finally:
                os.close(child)
        else:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(item.name, flags, 0o644, dir_fd=fd), "wb") as handle:
                handle.write(item.read_bytes())


def _remove_skill_tree(parent_fd: int, name: str) -> None:
    fd = os.open(name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
    try:
        with os.scandir(fd) as entries:
            for entry in entries:
                if entry.is_dir(follow_symlinks=False):
                    _remove_skill_tree(fd, entry.name)
                else:
                    os.unlink(entry.name, dir_fd=fd)
    finally:
        os.close(fd)
    os.rmdir(name, dir_fd=parent_fd)


def _install_thin_at(
    source: Path | None,
    parent_fd: int,
    name: str,
    *,
    force: bool,
    state_roots: list[Path],
    launcher_path: Path,
) -> dict[str, Any]:
    if _skill_target_exists(parent_fd, name) and not force:
        require_inactive_sessions(state_roots)

    with tempfile.TemporaryDirectory(prefix=".roundtable-docs-", dir=private_temp_dir()) as tmp:
        staged = Path(tmp) / "skill"
        metadata = _stage_thin_skill_tree(source, staged, launcher_path)
        staging_name = f".roundtable-sync-{secrets.token_hex(8)}"
        os.mkdir(staging_name, mode=0o700, dir_fd=parent_fd)
        staging_fd = os.open(staging_name, _DIRECTORY_FLAGS, dir_fd=parent_fd)
        backup_pending = False
        try:
            os.mkdir("skill", dir_fd=staging_fd)
            skill_fd = os.open("skill", _DIRECTORY_FLAGS, dir_fd=staging_fd)
            try:
                _copy_staged_skill(staged, skill_fd)
            finally:
                os.close(skill_fd)
            replacing = _skill_target_exists(parent_fd, name)
            if replacing and not force:
                require_inactive_sessions(state_roots)
            if not replacing or not _exchange_dirs(staging_fd, "skill", parent_fd, name):
                if replacing:
                    os.rename(name, "previous", src_dir_fd=parent_fd, dst_dir_fd=staging_fd)
                    backup_pending = True
                os.rename("skill", name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
                backup_pending = False
        finally:
            try:
                if backup_pending:
                    if _skill_target_exists(parent_fd, name):
                        raise ValueError(f"Previous installation preserved under {staging_name}/previous")
                    os.rename("previous", name, src_dir_fd=staging_fd, dst_dir_fd=parent_fd)
            finally:
                os.close(staging_fd)
            _remove_skill_tree(parent_fd, staging_name)
    return metadata


def _path_target_exists(target: Path) -> bool:
    try:
        info = os.lstat(target)
    except FileNotFoundError:
        return False
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"Install target must be a real directory: {target.name}")
    return True


def _remove_tree_no_follow(path: Path) -> None:
    """Delete a directory tree without descending into links/junctions (those are unlinked instead)."""
    with os.scandir(path) as entries:
        for entry in entries:
            child = Path(entry.path)
            info = os.lstat(child)
            if is_link_like(info):
                if stat.S_ISDIR(info.st_mode):
                    os.rmdir(child)
                else:
                    os.unlink(child)
            elif stat.S_ISDIR(info.st_mode):
                _remove_tree_no_follow(child)
            else:
                try:
                    os.unlink(child)
                except PermissionError:
                    os.chmod(child, 0o644)
                    os.unlink(child)
    os.rmdir(path)


def _install_thin_by_path(
    source: Path | None,
    target: Path,
    *,
    force: bool,
    state_roots: list[Path],
    launcher_path: Path,
) -> dict[str, Any]:
    """Windows variant of ``_install_thin_at``: no dir_fd or renameat2, so rename the old tree aside."""
    if _path_target_exists(target) and not force:
        require_inactive_sessions(state_roots)
    staging = target.parent / f".roundtable-sync-{secrets.token_hex(8)}"
    os.mkdir(staging, 0o700)
    backup_pending = False
    try:
        metadata = _stage_thin_skill_tree(source, staging / "skill", launcher_path)
        replacing = _path_target_exists(target)
        if replacing and not force:
            require_inactive_sessions(state_roots)
        if replacing:
            os.rename(target, staging / "previous")
            backup_pending = True
        os.rename(staging / "skill", target)
        backup_pending = False
    finally:
        preserve = False
        try:
            if backup_pending:
                # Keep the backup unless it is successfully moved back into place.
                preserve = True
                if _path_target_exists(target):
                    raise ValueError(f"Previous installation preserved at {staging / 'previous'}")
                try:
                    os.rename(staging / "previous", target)
                except OSError as exc:
                    raise ValueError(
                        f"Could not restore previous installation ({exc}); it is preserved at {staging / 'previous'}"
                    ) from exc
                preserve = False
        finally:
            if not preserve:
                _remove_tree_no_follow(staging)
            else:
                # Drop only the failed new tree; the preserved backup stays for manual recovery.
                failed = staging / "skill"
                if failed.exists() and not lstat_is_link_like(failed):
                    _remove_tree_no_follow(failed)
    return metadata


def install_thin_skill_dir(
    source: Path | None,
    target: Path,
    *,
    force: bool,
    state_roots: list[Path],
    launcher_path: Path,
) -> dict[str, Any]:
    """Install thin docs in the pinned destination directory."""
    target.parent.mkdir(parents=True, exist_ok=True)
    if not SUPPORTS_DIR_FD:
        with directory_lock(target.parent):
            return _install_thin_by_path(
                source, target, force=force, state_roots=state_roots, launcher_path=launcher_path,
            )
    parent_fd = os.open(target.parent, _DIRECTORY_FLAGS)
    try:
        lock_fd(parent_fd)
        return _install_thin_at(
            source, parent_fd, target.name, force=force, state_roots=state_roots, launcher_path=launcher_path,
        )
    finally:
        os.close(parent_fd)


# One list on every platform: a thin skill is Markdown only, so any script or launcher type is
# flagged wherever the skill directory is later used. POSIX additionally flags files with an
# execute bit (Windows has no execute bit; mechanism difference).
_EXECUTABLE_SUFFIXES = (".sh", ".py", ".pyz", ".cmd", ".bat", ".ps1", ".exe", ".com", ".vbs", ".js")


def _find_executable_entries(fd: int, prefix: str = "") -> list[str]:
    found: list[str] = []
    with os.scandir(fd) as entries:
        for entry in entries:
            rel = prefix + entry.name
            if entry.is_dir(follow_symlinks=False):
                child = os.open(entry.name, _DIRECTORY_FLAGS, dir_fd=fd)
                try:
                    found.extend(_find_executable_entries(child, rel + "/"))
                finally:
                    os.close(child)
            elif (
                rel.startswith("scripts/")
                or Path(entry.name).suffix.lower() in _EXECUTABLE_SUFFIXES
                or entry.stat(follow_symlinks=False).st_mode & 0o111
            ):
                found.append(rel)
    return sorted(found)


def _find_executable_entries_by_path(root: Path, prefix: str = "") -> list[str]:
    found: list[str] = []
    with os.scandir(root) as entries:
        for entry in entries:
            rel = prefix + entry.name
            info = os.lstat(entry.path)
            if stat.S_ISDIR(info.st_mode) and not is_link_like(info):
                found.extend(_find_executable_entries_by_path(Path(entry.path), rel + "/"))
            elif (
                rel.startswith("scripts/")
                or Path(entry.name).suffix.lower() in _EXECUTABLE_SUFFIXES
                or is_link_like(info)
            ):
                found.append(rel)
    return sorted(found)


def find_executable_entries(root: Path) -> list[str]:
    """Return relative paths of any scripts or executable files under a skill directory."""
    if lstat_is_link_like(root) or not root.is_dir():
        return []
    if not SUPPORTS_DIR_FD:
        return _find_executable_entries_by_path(root)
    fd = os.open(root, _DIRECTORY_FLAGS)
    try:
        return _find_executable_entries(fd)
    finally:
        os.close(fd)


def _verify_archive_manifest(archive_path: Path) -> dict[str, Any]:
    info: dict[str, Any] = {"present": False, "verified_files": 0, "drifted_files": []}
    if not archive_path.is_file():
        return info
    try:
        with zipfile.ZipFile(archive_path, "r") as zf:
            try:
                manifest = json.loads(zf.read("roundtable_rt/_data/manifest.json").decode("utf-8"))
            except KeyError:
                return info
            if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), dict):
                return info
            info["present"] = True
            info["runtime_version"] = manifest.get("runtime_version")
            info["cli_api"] = manifest.get("cli_api")
            drifted: list[str] = []
            verified = 0
            for arcname, expected_hash in sorted(manifest["files"].items()):
                try:
                    actual_hash = hashlib.sha256(zf.read(arcname)).hexdigest()
                except KeyError:
                    drifted.append(f"missing:{arcname}")
                    continue
                if actual_hash != expected_hash:
                    drifted.append(arcname)
                else:
                    verified += 1
            info["verified_files"] = verified
            info["drifted_files"] = drifted
    except (zipfile.BadZipFile, OSError, ValueError):
        info["drifted_files"] = ["corrupt_archive"]
    return info


def verify_self(
    *,
    bin_dir: Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Fail-closed verification of launcher, archive metadata, manifest hashes, Python, thin skills, and repo shadowing."""
    target_bin = (bin_dir or default_bin_dir()).expanduser().resolve()
    store_dir = target_bin / ".roundtable"
    launcher_path = launcher_path_for(target_bin)
    meta_path = store_dir / "current.json"

    errors: list[str] = []
    warnings: list[str] = []

    rt_path = get_runtime_path()
    zipapp_mode = is_zipapp_runtime()
    py_ver = f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}"
    if sys.version_info < (3, 10):
        errors.append(f"Python 3.10+ required; running {py_ver}")

    launcher_text = _read_launcher(launcher_path)
    if launcher_text is None:
        errors.append(f"LAUNCHER_MISSING: readable executable launcher not found at {launcher_path}")

    install_info: dict[str, Any] = {
        "bin_dir": str(target_bin),
        "launcher": str(launcher_path),
        "launcher_exists": launcher_text is not None,
        "archive": None,
        "archive_sha256_ok": False,
        "python": None,
        "python_ok": False,
    }
    manifest_info: dict[str, Any] = {"present": False, "verified_files": 0, "drifted_files": []}

    if not meta_path.is_file() or lstat_is_link_like(meta_path):
        errors.append(f"META_MISSING: regular runtime metadata not found at {meta_path}")
    else:
        try:
            recorded = read_json(meta_path)
            if not isinstance(recorded, dict):
                raise ValueError("metadata must be a JSON object")
        except (OSError, ValueError) as exc:
            errors.append(f"META_INVALID: failed to parse {meta_path}: {exc}")
            recorded = {}
        meta = _committed_installation(recorded, launcher_text, store_dir)
        if not meta and launcher_text is not None:
            errors.append(f"LAUNCHER_META_MISMATCH: launcher body differs from the installed configuration at {launcher_path}")
        if meta:
            arch = store_dir / meta["current"]
            install_info["archive"] = str(arch)
            pinned_py = Path(meta["python"])
            install_info["python"] = str(pinned_py)
            if zipapp_mode and rt_path != arch:
                errors.append(f"RUNNING_ARCHIVE_MISMATCH: running archive {rt_path} differs from installed launcher {arch}")
            if lstat_is_link_like(arch) or not arch.is_file():
                errors.append(f"ARCHIVE_MISSING: regular archive {arch} is missing")
            else:
                expected_sha = meta.get("sha256")
                if not isinstance(expected_sha, str) or re.fullmatch(r"[0-9a-f]{64}", expected_sha) is None:
                    errors.append(f"META_INVALID: missing or invalid 'sha256' digest in {meta_path}")
                elif hashlib.sha256(arch.read_bytes()).hexdigest() != expected_sha:
                    errors.append(f"ARCHIVE_DRIFT: {arch} SHA-256 mismatch")
                else:
                    install_info["archive_sha256_ok"] = True
                    manifest_info = _verify_archive_manifest(arch)
                    if not manifest_info["present"]:
                        errors.append(f"MANIFEST_MISSING: {arch} is missing roundtable_rt/_data/manifest.json")
                    elif manifest_info["drifted_files"]:
                        drift = ", ".join(manifest_info["drifted_files"][:5])
                        errors.append(f"MANIFEST_DRIFT: archive entries modified or missing: {drift}")

            if IS_WINDOWS:
                companion_issue = _git_bash_companion_issue(launcher_path, store_dir, meta)
                install_info["git_bash_launcher"] = str(launcher_path.with_name(GIT_BASH_LAUNCHER_NAME))
                install_info["git_bash_launcher_ok"] = companion_issue is None
                if companion_issue is not None:
                    errors.append(companion_issue)

            # The installed verifier is already running under the pinned interpreter.
            # Inspect another configured interpreter without executing a metadata-supplied command.
            if not pinned_py.is_file() or not os.access(pinned_py, os.X_OK):
                errors.append(f"LAUNCHER_PYTHON_INVALID: interpreter is missing or not executable: {pinned_py}")
            elif pinned_py.resolve() == Path(sys.executable).resolve():
                install_info["python_ok"] = sys.version_info >= (3, 10)
                install_info["python_version"] = py_ver
            elif zipapp_mode:
                errors.append(f"RUNNING_PYTHON_MISMATCH: running {sys.executable}, launcher selects {pinned_py}")
            else:
                warnings.append(f"Run {launcher_path} verify --self to verify the pinned interpreter version")
            if _is_home_shim_python(str(pinned_py)):
                warnings.append(f"Launcher Python {pinned_py} is inside a user-home version manager")

    # 3. Check global skill directories for thin-skill hygiene and version parity.
    skill_checks: list[dict[str, Any]] = []
    for sdir in global_skill_dirs():
        entry: dict[str, Any] = {"path": str(sdir), "exists": sdir.is_dir()}
        if sdir.is_dir():
            execs = find_executable_entries(sdir)
            entry["executable_entries"] = execs
            if execs:
                errors.append(f"SKILL_CONTAINS_EXECUTABLES: {sdir} contains executable files: {', '.join(execs[:5])}")
            meta_file = sdir / ".skill_meta.json"
            if meta_file.is_file():
                smeta = read_json(meta_file)
                entry["version"] = smeta.get("version")
                entry["cli_api"] = smeta.get("cli_api")
                actual_hash = content_hash(sdir)
                entry["content_ok"] = actual_hash == smeta.get("content_sha256")
                if not entry["content_ok"]:
                    warnings.append(f"Skill directory modified since install: {sdir}")
                if smeta.get("cli_api") is not None and smeta.get("cli_api") != CLI_API_VERSION:
                    warnings.append(
                        f"Skill {sdir} targets cli_api={smeta.get('cli_api')} while runtime is cli_api={CLI_API_VERSION}"
                    )
        skill_checks.append(entry)

    # 4. Warn if target repository contains project-local roundtable skill dirs (shadowing risk).
    repo_shadowing: list[dict[str, Any]] = []
    target_repo: Path | None = None
    if repo_root is not None:
        target_repo = Path(resolve_repo_root(os.path.expanduser(str(repo_root))))
    else:
        cwd_root = resolve_repo_root(os.getcwd())
        if is_git_repo(cwd_root):
            target_repo = Path(cwd_root)

    if target_repo is not None:
        if is_path_within(rt_path, target_repo):
            warnings.append(f"Currently executing runtime from inside target repository ({rt_path})")
        for local_dir in local_skill_dirs(target_repo):
            if local_dir.exists() or lstat_is_link_like(local_dir):
                execs = find_executable_entries(local_dir) if local_dir.is_dir() else []
                repo_shadowing.append({"path": str(local_dir), "executable_entries": execs})
                warnings.append(f"REPO_LOCAL_SKILL_SHADOWING: {local_dir} may override global skill discovery")

    return {
        "ok": len(errors) == 0,
        "runtime_version": RUNTIME_VERSION,
        "cli_api": CLI_API_VERSION,
        "runtime_path": str(rt_path),
        "is_zipapp": zipapp_mode,
        "python_executable": sys.executable,
        "python_version": py_ver,
        "manifest": manifest_info,
        "installation": install_info,
        "global_skills": skill_checks,
        "repo_shadowing": repo_shadowing,
        "errors": errors,
        "warnings": warnings,
    }


def _resolve_skill_source(explicit: Path | None) -> Path | None:
    if explicit is not None:
        return explicit.resolve()
    if is_zipapp_runtime() or _collect_bundled_thin_skill_files() is not None:
        return None
    source = get_skill_dir().resolve()
    return source if (source / "SKILL.md").is_file() else None


def run_sync_or_install(
    *,
    skill_source: Path | None = None,
    bin_dir: Path | None = None,
    python_path: str | None = None,
    expected_sha256: str | None = None,
    sha256_file: Path | None = None,
    force: bool = False,
    check: bool = False,
    skill_only: bool = False,
    prune: bool = False,
) -> dict[str, Any]:
    """Install or check the current user’s runtime and three thin skills."""
    if prune:
        raise ValueError("PRUNE_UNAVAILABLE: active archives cannot be determined across all projects")
    source = _resolve_skill_source(skill_source)

    target_bin = (bin_dir or default_bin_dir()).expanduser().resolve()
    launcher_path = launcher_path_for(target_bin)

    warnings: list[str] = []
    targets: list[Path] = []
    for destination in global_skill_dirs():
        if lstat_is_link_like(destination):
            raise ValueError(f"Install target is a symlink: {destination}")
        resolved = destination.resolve()
        if source is not None and (resolved == source or resolved in source.parents or source in resolved.parents):
            raise ValueError(f"Target overlaps the source: {resolved}")
        if any(resolved in other.parents or other in resolved.parents for other in targets):
            raise ValueError(f"Install targets overlap: {resolved}")
        if not check:
            for path in (resolved, *resolved.parents):
                if path.exists() and not path.is_dir():
                    raise ValueError(f"Install path must be a directory: {path}")
        if resolved not in targets:
            targets.append(resolved)

    if source is not None and not validate_configured_state_root() and is_git_repo(str(source.parent)):
        validate_configured_state_root(resolve_repo_root(str(source.parent)))
    state_roots = [get_state_root(), get_external_fallback_state_root()[0]]

    if check:
        expected_skill_hash = thin_skill_source_hash(source, launcher_path=launcher_path)
        drifted: list[str] = []
        in_sync: list[str] = []
        for t in targets:
            execs = find_executable_entries(t) if t.is_dir() else []
            if not t.is_dir() or execs or content_hash(t) != expected_skill_hash:
                drifted.append(str(t))
            else:
                in_sync.append(str(t))
        return {
            "ok": len(drifted) == 0,
            "check": True,
            "in_sync": in_sync,
            "drifted": drifted,
            "warnings": warnings,
        }

    if not force and any(t.exists() for t in targets):
        require_inactive_sessions(state_roots)

    runtime_result: dict[str, Any] | None = None
    if not skill_only:
        runtime_result = install_runtime(
            skill_source=source,
            bin_dir=target_bin,
            python_path=python_path,
            expected_sha256=expected_sha256,
            sha256_file=sha256_file,
        )
        warnings.extend(runtime_result.get("warnings") or [])

    synced: list[str] = []
    for t in targets:
        install_thin_skill_dir(
            source,
            t,
            force=force,
            state_roots=state_roots,
            launcher_path=launcher_path,
        )
        synced.append(str(t))

    return {
        "ok": True,
        "target": "global",
        "runtime": runtime_result,
        "synced_skills": synced,
        "warnings": warnings,
    }
