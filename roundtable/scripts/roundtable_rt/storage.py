"""Atomic session storage, transcript JSONL, locking, and crash recovery."""

from __future__ import annotations

import contextlib
import errno
import hashlib
import json
import os
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

from .config import validate_configured_state_root
from .platform_compat import (
    IS_WINDOWS,
    O_BINARY,
    O_NOFOLLOW,
    O_NONBLOCK,
    fchmod_if_supported,
    harden_private_dir,
    is_link_like,
    is_pid_alive,
    lock_fd,
    lstat_is_link_like,
    private_dir_problem,
    replace_file,
    unlock_fd,
    validate_session_id,
)
from .constants import MAX_STATE_SCHEMA_VERSION, MIN_STATE_SCHEMA_VERSION, get_state_root, redact_secrets


def validate_state_schema(
    state: Any,
    *,
    session_id: str | None = None,
    min_version: int | None = None,
    max_version: int | None = None,
    known_migrations: set[int] | None = None,
) -> int:
    """Validate that a loaded session state dict has a supported ``schema_version`` (fail closed)."""
    eff_min = MIN_STATE_SCHEMA_VERSION if min_version is None else min_version
    eff_max = MAX_STATE_SCHEMA_VERSION if max_version is None else max_version
    label = session_id or (state.get("id") if isinstance(state, dict) else None) or "<unknown>"
    if not isinstance(state, dict):
        raise ValueError(f"INVALID_STATE_SCHEMA: session {label} state must be a JSON object")
    version = state.get("schema_version")
    if type(version) is not int:
        raise ValueError(
            f"INVALID_STATE_SCHEMA: session {label} is missing an integer schema_version"
        )
    if version > eff_max:
        raise ValueError(
            f"UNSUPPORTED_STATE_SCHEMA: session {label} uses schema_version={version}, "
            f"but this runtime supports up to {eff_max}. Upgrade roundtable to open it."
        )
    if version < eff_min and (known_migrations is None or version not in known_migrations):
        raise ValueError(
            f"UNSUPPORTED_STATE_SCHEMA: session {label} uses schema_version={version}, "
            f"below minimum supported {eff_min} with no migration available."
        )
    return version


def utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def unix_now() -> float:
    return time.time()


def ensure_private_dir(path: Path) -> Path:
    """Create ``path`` private (POSIX 0700; Windows owner-only protected DACL).

    Existing directories are left as they are on every platform: ordinary writes never repair
    permissions (only ``init`` does), and the access checks refuse a non-private state tree.
    """
    # Create every missing component (top-down) private, not just the leaf: mkdir(parents=True)
    # would give intermediate directories such as ``sessions`` the umask default on POSIX.
    missing: list[Path] = []
    probe = path
    while not probe.exists() and probe != probe.parent:
        missing.append(probe)
        probe = probe.parent
    for component in reversed(missing):
        try:
            component.mkdir(mode=0o700)
        except FileExistsError:
            continue  # Created concurrently; the access checks decide whether it is acceptable.
        harden_private_dir(component)
    return path


def atomic_write_text(path: Path, text: str) -> None:
    """Write text atomically with 0600 permissions and fsync."""
    ensure_private_dir(path.parent)
    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, 0o600)
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(text)
            fh.flush()
            os.fsync(fh.fileno())
        replace_file(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def atomic_write_json(path: Path, data: Any) -> None:
    payload = json.dumps(data, ensure_ascii=False, indent=2) + "\n"
    atomic_write_text(path, payload)


def read_json(path: Path) -> Any:
    with path.open("r", encoding="utf-8") as fh:
        return json.load(fh)


def session_dir(session_id: str) -> Path:
    validate_session_id(session_id)
    path = get_state_root() / "sessions" / session_id
    # Readers such as status/view never take the session lock, so the access checks live here, on
    # the one path every session access resolves through (same policy on every platform).
    check_state_access(path)
    return path


def check_state_access(session_path: Path | None = None) -> None:
    """Non-mutating access check shared by readers, writers and listings on every platform.

    The configured state root must be a real, private directory (see ``_state_root_guard``), and
    ``sessions`` plus the given session directory, when they exist, must be real (no symlink or
    junction) and private (they may only inherit from the root on Windows). Nothing is repaired
    here; only ``init`` repairs state permissions.
    """
    _state_root_guard()
    sessions = get_state_root() / "sessions"
    for component in (sessions, session_path):
        if component is None:
            continue
        try:
            info = os.lstat(component)
        except FileNotFoundError:
            continue
        if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
            raise ValueError(f"UNSAFE_STATE_DIR: {component} must be a real directory, not a link or junction")
        problem = private_dir_problem(component, require_protected=False)
        if problem is not None:
            raise ValueError(
                f"UNSAFE_STATE_DIR: {component} is not private to the current user ({problem}). "
                "Run 'roundtable init' once to repair it."
            )


def _state_root_guard() -> None:
    """The *configured* (unresolved) state root must be a real, private directory.

    ``get_state_root()`` canonicalises the path, which would hide a symlink or junction at the root
    itself, so the unresolved path is checked. The check is deliberately not cached: long-running
    readers such as ``status --watch`` must notice a root whose permissions are widened or which is
    swapped for a link between refreshes. A root that does not exist yet has nothing to protect
    (init creates it privately).
    """
    from .config import get_configured_state_root

    configured = get_configured_state_root(resolve=False)
    try:
        info = os.lstat(configured)
    except FileNotFoundError:
        return
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"UNSAFE_STATE_DIR: {configured} must be a real directory, not a link or junction")
    problem = private_dir_problem(configured)
    if problem is not None:
        raise ValueError(
            f"UNSAFE_STATE_DIR: {configured} is not private to the current user ({problem}). "
            "Run 'roundtable init' once to repair it."
        )


def state_path(session_id: str) -> Path:
    return session_dir(session_id) / "state.json"


def transcript_path(session_id: str) -> Path:
    return session_dir(session_id) / "transcript.jsonl"


def append_live_event(session_id: str, event: dict[str, Any]) -> None:
    path = session_dir(session_id) / "live_events.jsonl"
    if lstat_is_link_like(path):
        raise OSError("Activity log is not a regular file")
    flags = os.O_WRONLY | os.O_APPEND | os.O_CREAT | O_NOFOLLOW | O_NONBLOCK | O_BINARY
    fd = os.open(path, flags, 0o600)
    try:
        if not stat.S_ISREG(os.fstat(fd).st_mode):
            raise OSError("Activity log is not a regular file")
        fchmod_if_supported(fd, 0o600)
        os.write(fd, (json.dumps(event, ensure_ascii=False) + "\n").encode("utf-8"))
    finally:
        os.close(fd)


def read_recent_live_events(session_id: str) -> list[dict[str, Any]]:
    """Read a bounded tail and skip any partial append, without taking a lock."""
    path = session_dir(session_id) / "live_events.jsonl"
    try:
        if lstat_is_link_like(path):
            return []
        fd = os.open(path, os.O_RDONLY | O_NOFOLLOW | O_NONBLOCK | O_BINARY)
        with os.fdopen(fd, "rb") as handle:
            info = os.fstat(handle.fileno())
            if not stat.S_ISREG(info.st_mode):
                return []
            offset = max(0, info.st_size - 65536)
            handle.seek(offset)
            data = handle.read(info.st_size - offset)
    except OSError:
        return []
    lines = data.split(b"\n")
    events = []
    for line in lines[bool(offset):-1][-10:]:
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        if isinstance(event, dict):
            events.append(event)
    return events


def baseline_path(session_id: str) -> Path:
    return session_dir(session_id) / "baseline.json"


def logs_dir(session_id: str) -> Path:
    return session_dir(session_id) / "logs"


def write_diagnostic_log(session_id: str, name: str, payload: dict[str, Any]) -> Path:
    """Create logs/ lazily only when diagnostics/recovery are actually needed."""
    ldir = ensure_private_dir(logs_dir(session_id))
    safe_payload = json.loads(redact_secrets(json.dumps(payload, ensure_ascii=False)))
    ts = datetime.now(timezone.utc).strftime("%Y%m%dT%H%M%SZ")
    out_path = ldir / f"{ts}-{name}.json"
    atomic_write_json(out_path, safe_payload)
    return out_path


@contextlib.contextmanager
def session_lock(session_id: str, timeout_sec: float = 15.0) -> Iterator[None]:
    """Exclusive per-session lock stored outside the session dir so deletion stays serialized."""
    validate_session_id(session_id)
    if validate_configured_state_root(require_initialized=True) and lstat_is_link_like(session_dir(session_id)):
        raise ValueError(f"UNSAFE_REPO_STATE_DIR: session {session_id} must be a real directory")
    ldir = ensure_private_dir(get_state_root() / "locks")
    digest = hashlib.sha256(session_id.encode("utf-8")).hexdigest()[:24]
    lpath = ldir / f"session-{digest}.flock"
    fd = os.open(str(lpath), os.O_CREAT | os.O_RDWR | O_BINARY, 0o600)
    deadline = time.monotonic() + timeout_sec
    try:
        while True:
            try:
                lock_fd(fd, blocking=False)
                break
            except OSError as exc:
                if exc.errno not in (errno.EACCES, errno.EAGAIN):
                    raise
                if time.monotonic() >= deadline:
                    raise TimeoutError(f"Timed out waiting for session lock on {session_id}")
                time.sleep(0.05)
        yield
    finally:
        try:
            unlock_fd(fd)
        finally:
            os.close(fd)


def worktree_lock_paths(repo_root: str) -> tuple[Path, Path]:
    real = os.path.realpath(repo_root)
    digest = hashlib.sha256(real.encode("utf-8")).hexdigest()[:24]
    ldir = ensure_private_dir(get_state_root() / "locks")
    return ldir / f"worktree-{digest}.flock", ldir / f"worktree-{digest}.json"


def inspect_worktree_lock(repo_root: str) -> dict[str, Any] | None:
    _, meta_path = worktree_lock_paths(repo_root)
    if not meta_path.exists():
        return None
    try:
        meta = read_json(meta_path)
    except Exception:
        return {"corrupted": True, "path": str(meta_path)}
    owner_pid = meta.get("owner_pid")
    meta["owner_pid_alive"] = is_pid_alive(owner_pid) if owner_pid else None
    return meta


def acquire_worktree_write_lock(
    repo_root: str,
    session_id: str,
    writer: str,
    owner_pid: int | None = None,
    invocation_id: str | None = None,
) -> dict[str, Any]:
    """Acquire persistent single-writer lock for a repository worktree across all sessions."""
    flock_path, meta_path = worktree_lock_paths(repo_root)
    fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR | O_BINARY, 0o600)
    try:
        lock_fd(fd)
        if meta_path.exists():
            try:
                existing = read_json(meta_path)
            except Exception:
                existing = {}
            ex_session = existing.get("session_id")
            ex_writer = existing.get("writer")
            ex_pid = existing.get("owner_pid")
            ex_locker_pid = existing.get("locker_pid")
            if ex_session and ex_session != session_id:
                # Another session holds write lock on this worktree!
                # Check if that other session still exists and claims to be in implement phase,
                # OR if the acquiring host process (locker_pid) or writer process is still alive.
                other_state_file = state_path(ex_session)
                other_active = False
                if other_state_file.exists():
                    try:
                        other_st = read_json(other_state_file)
                        other_active = (
                            other_st.get("phase") == "implement"
                            or other_st.get("writer") is not None
                            or (other_st.get("active_call") or {}).get("mode") == "write"
                        )
                    except Exception:
                        other_active = True
                if (
                    other_active
                    or (ex_pid and is_pid_alive(ex_pid))
                    or (ex_locker_pid and ex_locker_pid != os.getpid() and is_pid_alive(ex_locker_pid))
                ):
                    raise RuntimeError(
                        f"WORKTREE_LOCK_CONFLICT: worktree {repo_root} is locked for writing by session {ex_session} (writer={ex_writer})"
                    )
            elif ex_session == session_id and ex_writer and ex_writer != writer:
                if ex_pid and is_pid_alive(ex_pid):
                    raise RuntimeError(
                        f"WRITER_PROCESS_ACTIVE: previous writer {ex_writer} (pid={ex_pid}) is still running"
                    )

        meta = {
            "repo_root": os.path.realpath(repo_root),
            "session_id": session_id,
            "writer": writer,
            "owner_pid": owner_pid,
            "locker_pid": os.getpid(),
            "invocation_id": invocation_id,
            "acquired_at": utc_now(),
        }
        atomic_write_json(meta_path, meta)
        return meta
    finally:
        unlock_fd(fd)
        os.close(fd)


def update_worktree_lock_pid(
    repo_root: str,
    session_id: str,
    owner_pid: int | None,
    invocation_id: str | None = None,
    expected_invocation_id: str | None = None,
) -> bool:
    flock_path, meta_path = worktree_lock_paths(repo_root)
    fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR | O_BINARY, 0o600)
    try:
        lock_fd(fd)
        if not meta_path.exists():
            return False
        meta = read_json(meta_path)
        if meta.get("session_id") != session_id:
            return False
        if expected_invocation_id is not None and meta.get("invocation_id") != expected_invocation_id:
            return False
        meta["owner_pid"] = owner_pid
        meta["invocation_id"] = invocation_id
        meta["updated_at"] = utc_now()
        atomic_write_json(meta_path, meta)
        return True
    finally:
        unlock_fd(fd)
        os.close(fd)


def release_worktree_write_lock(repo_root: str, session_id: str, force: bool = False) -> bool:
    flock_path, meta_path = worktree_lock_paths(repo_root)
    fd = os.open(str(flock_path), os.O_CREAT | os.O_RDWR | O_BINARY, 0o600)
    try:
        lock_fd(fd)
        if not meta_path.exists():
            return False
        try:
            meta = read_json(meta_path)
        except Exception:
            meta = {}
        if not force and meta.get("session_id") not in (None, session_id):
            raise RuntimeError(
                f"Cannot release worktree lock owned by another session: {meta.get('session_id')}"
            )
        owner_pid = meta.get("owner_pid")
        if not force and owner_pid and is_pid_alive(owner_pid):
            raise RuntimeError(
                f"WRITER_PROCESS_ACTIVE: cannot release write lock while writer pid={owner_pid} is still running"
            )
        meta_path.unlink(missing_ok=True)
        return True
    finally:
        unlock_fd(fd)
        os.close(fd)


def read_transcript(session_id: str, ignore_corrupt_tail: bool = False) -> list[dict[str, Any]]:
    tpath = transcript_path(session_id)
    if not tpath.exists():
        return []
    entries: list[dict[str, Any]] = []
    with tpath.open("r", encoding="utf-8") as fh:
        lines = fh.readlines()
    for idx, raw in enumerate(lines):
        line = raw.strip()
        if not line:
            continue
        try:
            entries.append(json.loads(line))
        except json.JSONDecodeError:
            if ignore_corrupt_tail and idx == len(lines) - 1:
                break
            raise
    return entries


def repair_transcript_tail(session_id: str) -> dict[str, Any]:
    """Detect and quarantine a torn/corrupt final JSONL line in transcript.jsonl."""
    tpath = transcript_path(session_id)
    if not tpath.exists():
        return {"repaired": False}
    raw_bytes = tpath.read_bytes()
    if not raw_bytes:
        return {"repaired": False}
    lines = raw_bytes.splitlines(keepends=True)
    valid_lines: list[bytes] = []
    corrupt_fragments: list[str] = []
    for idx, raw in enumerate(lines):
        stripped = raw.strip()
        if not stripped:
            continue
        try:
            json.loads(stripped.decode("utf-8"))
            valid_lines.append(stripped + b"\n")
        except Exception as exc:
            corrupt_fragments.append(f"line {idx + 1}: {exc}: {raw[:512]!r}")
    if not corrupt_fragments:
        return {"repaired": False}

    log_file = write_diagnostic_log(
        session_id,
        "transcript-repair",
        {"corrupt_fragments": corrupt_fragments, "kept_lines": len(valid_lines)},
    )
    atomic_write_text(tpath, b"".join(valid_lines).decode("utf-8"))
    return {
        "repaired": True,
        "quarantined_count": len(corrupt_fragments),
        "log_file": str(log_file),
    }


def append_transcript_entry(session_id: str, entry: dict[str, Any]) -> dict[str, Any]:
    """Append a single committed entry to transcript.jsonl with fsync.

    Idempotency: if entry has an invocation_id already present in transcript.jsonl,
    returns the existing committed entry instead of duplicating it!
    """
    tpath = transcript_path(session_id)
    ensure_private_dir(tpath.parent)
    existing = read_transcript(session_id)
    inv_id = entry.get("invocation_id")
    if inv_id:
        for item in existing:
            if item.get("invocation_id") == inv_id:
                return item

    next_seq = (existing[-1]["seq"] + 1) if existing else 1
    committed = dict(entry)
    committed["seq"] = next_seq
    committed.setdefault("ts", utc_now())

    line = json.dumps(committed, ensure_ascii=False) + "\n"
    fd = os.open(str(tpath), os.O_CREAT | os.O_WRONLY | os.O_APPEND | O_BINARY, 0o600)
    try:
        os.write(fd, line.encode("utf-8"))
        os.fsync(fd)
    finally:
        os.close(fd)
    return committed
