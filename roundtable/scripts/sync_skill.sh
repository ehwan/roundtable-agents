#!/usr/bin/env bash
set -euo pipefail

SCRIPT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")" && pwd)"
export PYTHONPATH="${SCRIPT_DIR}${PYTHONPATH:+:${PYTHONPATH}}"
exec python3 -B - "$SCRIPT_DIR" "$@" <<'PY'
import argparse
import ctypes
import errno
import fcntl
import hashlib
import json
import os
import shutil
import sys
import tempfile
from pathlib import Path

from lib.config import get_external_fallback_state_root, validate_configured_state_root
from lib.constants import SKILL_VERSION, get_state_root
from lib.git_ops import is_git_repo, resolve_repo_root
from lib.storage import is_pid_alive, read_json


def ignored(name):
    return name in ("__pycache__", ".skill_meta.json") or name.endswith(".pyc")


def content_hash(root):
    digest = hashlib.sha256()
    for directory, dirs, files in os.walk(root):
        dirs[:] = sorted(name for name in dirs if not ignored(name))
        for name in sorted(dirs + [name for name in files if not ignored(name)]):
            path = Path(directory) / name
            relative = os.fsencode(path.relative_to(root))
            digest.update(len(relative).to_bytes(8, "big") + relative)
            if path.is_symlink():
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


def require_inactive_sessions(state_roots):
    checked = set()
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
            if not isinstance(state, dict):
                raise ValueError("Cannot verify saved session status before overwriting the skill")
            call = state.get("active_call") or {}
            if not isinstance(call, dict):
                raise ValueError("Cannot verify saved active call before overwriting the skill")
            running = any(
                type(pid) is int and is_pid_alive(pid) for pid in (call.get("pid"), call.get("host_pid"))
            )
            if state.get("status") == "active" or running:
                raise ValueError(f"Active roundtable session {state_path.parent.name}; close it or use --force")


def exchange(left, right):
    """Use a single replacement operation on Linux filesystems that support it."""
    libc = ctypes.CDLL(None, use_errno=True)
    renameat2 = getattr(libc, "renameat2", None)
    if renameat2 is None:
        return False
    at_fdcwd, rename_exchange = -100, 2
    if renameat2(at_fdcwd, os.fsencode(left), at_fdcwd, os.fsencode(right), rename_exchange) == 0:
        return True
    error = ctypes.get_errno()
    if error in (errno.ENOSYS, errno.EINVAL, errno.EOPNOTSUPP):
        return False
    raise OSError(error, os.strerror(error))


def install(source, target, force, state_roots):
    target.parent.mkdir(parents=True, exist_ok=True)
    parent_fd = os.open(target.parent, os.O_RDONLY | os.O_DIRECTORY)
    try:
        fcntl.flock(parent_fd, fcntl.LOCK_EX)
        if target.is_symlink() or (target.exists() and not target.is_dir()):
            raise ValueError(f"Install target must be a real directory: {target}")
        if target.exists() and not force:
            require_inactive_sessions(state_roots)
        staging = Path(tempfile.mkdtemp(prefix=".roundtable-sync-", dir=target.parent))
        backup = staging / "previous"
        replaced = False
        try:
            staged = staging / "skill"
            shutil.copytree(
                source, staged, symlinks=True,
                ignore=lambda _, names: [name for name in names if ignored(name)],
            )
            metadata = {"version": SKILL_VERSION, "content_sha256": content_hash(staged)}
            (staged / ".skill_meta.json").write_text(json.dumps(metadata, indent=2) + "\n", encoding="utf-8")
            if target.is_symlink() or (target.exists() and not target.is_dir()):
                raise ValueError(f"Install target must be a real directory: {target}")
            if not target.exists():
                staged.rename(target)
            else:
                if not force:
                    require_inactive_sessions(state_roots)
                if not exchange(staged, target):
                    target.rename(backup)
                    staged.rename(target)
                    replaced = True
        finally:
            if backup.exists() and not replaced:
                try:
                    if target.exists() or target.is_symlink():
                        raise ValueError(f"Rollback refused to overwrite {target}")
                    backup.rename(target)
                except BaseException:
                    print(f"Previous installation preserved at {backup}", file=sys.stderr)
                    raise
            shutil.rmtree(staging)
    finally:
        os.close(parent_fd)


def main():
    script_dir = Path(sys.argv[1])
    parser = argparse.ArgumentParser(
        prog="sync_skill.sh",
        usage="%(prog)s [--force | --check] [global | local [REPO_ROOT] | TARGET_DIR]",
    )
    operation = parser.add_mutually_exclusive_group()
    operation.add_argument("--force", action="store_true", help="allow replacing an installation with active sessions")
    operation.add_argument("--check", action="store_true", help="compare source and target contents without writing")
    parser.add_argument("target", nargs="?", default="local")
    parser.add_argument("repo", nargs="?")
    args = parser.parse_intermixed_args(sys.argv[2:])
    # Reject former installer options before they can become relative paths.
    if args.target in ("agy-global", "codex-global", "claude-global", "claude-local"):
        parser.error(f"Unknown install target {args.target!r}. Use global or local.")
    if args.repo is not None and args.target != "local":
        parser.error("REPO_ROOT is only supported with local")

    source = script_dir.parent.resolve()
    if args.target == "global":
        home = Path.home()
        destinations = [
            home / ".gemini/config/skills/roundtable",
            home / ".agents/skills/roundtable",
            home / ".claude/skills/roundtable",
        ]
    elif args.target == "local":
        project = Path(args.repo or os.getcwd()).expanduser()
        destinations = [
            project / ".agents/skills/roundtable",
            project / ".claude/skills/roundtable",
        ]
    else:
        destinations = [Path(args.target).expanduser()]

    targets = []
    for destination in destinations:
        if destination.is_symlink():
            raise ValueError(f"Install target is a symlink: {destination}")
        target = destination.resolve()
        if target == source or target in source.parents or source in target.parents:
            raise ValueError(f"Target overlaps the source: {target}")
        if any(target in other.parents or other in target.parents for other in targets):
            raise ValueError(f"Install targets overlap: {target}")
        if not args.check:
            for path in (target, *target.parents):
                if path.exists() and not path.is_dir():
                    raise ValueError(f"Install path must be a directory: {path}")
        if target not in targets:
            targets.append(target)

    if args.target == "local":
        target_repo = resolve_repo_root(str(project))
        validate_configured_state_root(target_repo)
        state_roots = [get_state_root(target_repo)]
    else:
        if not validate_configured_state_root() and is_git_repo(str(source.parent)):
            validate_configured_state_root(resolve_repo_root(str(source.parent)))
        state_roots = [get_state_root(), get_external_fallback_state_root()[0]]

    if args.check:
        source_hash = content_hash(source)
        result = 0
        for target in targets:
            if not target.is_dir() or source_hash != content_hash(target):
                print(f"Skill drift: {source} differs from {target}", file=sys.stderr)
                result = 1
            else:
                print(f"Skill in sync: {target}")
        return result

    if not args.force and any(target.exists() for target in targets):
        require_inactive_sessions(state_roots)
    for target in targets:
        install(source, target, args.force, state_roots)
        print(f"Synced {source} -> {target}")
    return 0


try:
    sys.exit(main())
except (OSError, ValueError) as exc:
    sys.exit(str(exc))
PY
