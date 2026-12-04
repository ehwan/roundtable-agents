"""Atomic session storage, transcript JSONL, locking, and crash recovery."""

from __future__ import annotations

import contextlib
import copy
import errno
import hashlib
import json
import os
import stat
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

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
from .constants import MAX_STATE_SCHEMA_VERSION, MIN_STATE_SCHEMA_VERSION, active_participants, get_state_root, redact_secrets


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


CURRENT_STATE_SCHEMA_VERSION = 3


# ---------------------------------------------------------------------------
# Multi-reviewer review-cycle helpers (pure; shared by engine, scheduler, prompts).
# They live in storage.py so engine_step/usage/prompts can use them without importing
# engine_state (module DAG enforced by tests/test_unit_engine_modules.py).
# ---------------------------------------------------------------------------


def normalize_reviewer_list(value: Any) -> list[str]:
    """Return an ordered, de-duplicated reviewer list from a str/list/None value."""
    if value is None:
        return []
    if isinstance(value, str):
        items = [value]
    else:
        items = list(value)
    out: list[str] = []
    for item in items:
        if isinstance(item, str) and item and item not in out:
            out.append(item)
    return out


def state_reviewers(state: dict[str, Any]) -> list[str]:
    """Return the designated reviewers."""
    reviewers = state.get("reviewers")
    return normalize_reviewer_list(reviewers) if isinstance(reviewers, list) else []


def set_state_reviewers(state: dict[str, Any], reviewers: list[str]) -> None:
    """Set the designated reviewers."""
    state["reviewers"] = normalize_reviewer_list(reviewers)


def decision_reviewers(decision: dict[str, Any] | None) -> list[str]:
    return state_reviewers(decision) if isinstance(decision, dict) else []


def current_decision_seq(state: dict[str, Any]) -> int:
    dec = state.get("decision")
    if isinstance(dec, dict):
        try:
            return int(dec.get("recorded_seq") or 0)
        except (TypeError, ValueError):
            return 0
    return 0


def implementation_decision_approved(state: dict[str, Any]) -> bool:
    """Check the current decision against the approval recorded for implementation."""
    decision = state.get("decision") or {}
    implementation = state.get("implementation") or {}
    decision_id = decision.get("decision_id")
    if not decision_id or implementation.get("impl_approved_decision_id") != decision_id:
        return False
    if not state.get("approval_policy"):
        return True  # Existing manual meetings identify approvals by decision ID.
    decision_seq = current_decision_seq(state)
    return decision_seq > 0 and implementation.get("impl_approved_decision_seq") == decision_seq


def review_cycle_is_current(state: dict[str, Any]) -> bool:
    """True when review.review_cycle is open for the current decision."""
    rev = state.get("review") or {}
    return int(rev.get("review_cycle") or 0) > 0 and int(rev.get("decision_recorded_seq") or 0) == current_decision_seq(state)


def cycle_key(dec_seq: int, snapshot_id: str | None, cycle: int) -> str:
    return f"{int(dec_seq)}:{snapshot_id or ''}:{int(cycle)}"


def current_cycle_records(state: dict[str, Any]) -> list[dict[str, Any]]:
    """History records that belong to the current (decision_recorded_seq, review_cycle)."""
    if not review_cycle_is_current(state):
        return []
    rev = state.get("review") or {}
    dec_seq = int(rev.get("decision_recorded_seq") or 0)
    cycle = int(rev.get("review_cycle") or 0)
    return [
        h
        for h in rev.get("history") or []
        if int(h.get("decision_recorded_seq") or 0) == dec_seq and int(h.get("review_cycle") or 0) == cycle
    ]


def cycle_expected_reviewers(state: dict[str, Any]) -> list[str]:
    rev = state.get("review") or {}
    if review_cycle_is_current(state) and isinstance(rev.get("reviewers"), list):
        return normalize_reviewer_list(rev["reviewers"])
    return state_reviewers(state)


def aggregate_review_cycle(state: dict[str, Any]) -> dict[str, Any]:
    """Derive the current cycle outcome purely from review.history.

    Priority: REDESIGN > REQUEST_CHANGES > PENDING > APPROVE. A cycle closes when any reviewer
    submits REDESIGN or when every expected reviewer has submitted. Submitted verdicts stay
    sticky even if the reviewer is degraded later.
    """
    rev = state.get("review") or {}
    current = review_cycle_is_current(state)
    records = current_cycle_records(state)
    by_reviewer: dict[str, dict[str, Any]] = {}
    for rec in records:
        by_reviewer.setdefault(str(rec.get("reviewer")), rec)
    expected = cycle_expected_reviewers(state)
    pending = [r for r in expected if r not in by_reviewer]
    verdicts = {
        name: {
            "verdict": rec.get("verdict"),
            "seq": rec.get("seq"),
            "snapshot_id": rec.get("snapshot_id"),
            "severity": rec.get("severity"),
            "degraded_after_submit": bool(rec.get("degraded_after_submit", False)),
        }
        for name, rec in by_reviewer.items()
    }
    values = [v["verdict"] for v in verdicts.values()]
    if "REDESIGN" in values:
        verdict, closed = "REDESIGN", True
    elif not values:
        verdict, closed = None, False
    elif pending:
        verdict = "REQUEST_CHANGES" if "REQUEST_CHANGES" in values else "PENDING"
        closed = False
    elif "REQUEST_CHANGES" in values:
        verdict, closed = "REQUEST_CHANGES", True
    else:
        verdict, closed = "APPROVE", True
    return {
        "current": current,
        "decision_recorded_seq": int(rev.get("decision_recorded_seq") or 0),
        "review_cycle": int(rev.get("review_cycle") or 0),
        "snapshot_id": rev.get("cycle_snapshot_id") or rev.get("target_snapshot_id"),
        "expected": expected,
        "pending": pending,
        "verdicts": verdicts,
        "records": records,
        "verdict": verdict,
        "closed": closed,
    }


def blind_discussion_state(state: dict[str, Any]) -> dict[str, Any] | None:
    """Return the live opening round, or None when no round is active."""
    rounds = state.get("blind_rounds")
    if isinstance(rounds, dict) and rounds.get("active") and rounds.get("total_rounds", 0) > 0:
        if state.get("phase") in ("discuss", "paused") and state.get("mode") != "review":
            return rounds
    return None


def blind_round_pending_participants(state: dict[str, Any], rounds: dict[str, Any]) -> list[str]:
    return [participant for participant in active_participants(state) if participant not in rounds["submitted"]]


def hidden_peer_review_seqs(state: dict[str, Any], participant: str) -> set[int]:
    """Seqs of same-cycle peer verdicts hidden from ``participant`` while the cycle is still open.

    Applies to every pending reviewer regardless of the invocation role, so a pending reviewer invoked
    as a plain participant cannot read earlier verdicts through the same native session.
    """
    # Phase-independent: an open cycle survives review -> discuss/paused -> review, so the pending
    # reviewer must stay blinded in every phase until the cycle closes.
    agg = aggregate_review_cycle(state)
    if not agg["current"] or agg["closed"] or participant not in agg["pending"]:
        return set()
    return {
        int(rec.get("seq") or 0)
        for rec in agg["records"]
        if rec.get("reviewer") != participant and int(rec.get("seq") or 0) > 0
    }


def latest_cycle_records_for_decision(state: dict[str, Any]) -> tuple[int, list[dict[str, Any]]]:
    """Return (cycle, records) of the most recent review cycle recorded for the current decision."""
    dec_seq = current_decision_seq(state)
    history = (state.get("review") or {}).get("history") or []
    scoped = [h for h in history if int(h.get("decision_recorded_seq") or 0) == dec_seq]
    if not scoped:
        return 0, []
    cycle = max(int(h.get("review_cycle") or 0) for h in scoped)
    return cycle, [h for h in scoped if int(h.get("review_cycle") or 0) == cycle]


def has_review_for_current_decision(state: dict[str, Any]) -> bool:
    dec_seq = current_decision_seq(state)
    history = (state.get("review") or {}).get("history") or []
    return any(int(h.get("decision_recorded_seq") or 0) == dec_seq for h in history)


def refresh_cycle_cache(state: dict[str, Any], agg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Store derived (non-authoritative) cycle fields for status/view consumers."""
    agg = agg or aggregate_review_cycle(state)
    rev = state.setdefault("review", {})
    rev["cycle_verdicts"] = agg["verdicts"]
    rev["pending_reviewers"] = agg["pending"]
    rev["cycle_closed"] = agg["closed"]
    return agg


# ---------------------------------------------------------------------------
# Schema migrations
# ---------------------------------------------------------------------------


# Pure state migration registry keyed by source schema_version -> function returning (v+1) state dict.
STATE_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


def migrate_state_dict(
    state: dict[str, Any],
    *,
    target_version: int | None = None,
    migrations: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
    session_id: str | None = None,
) -> tuple[dict[str, Any], bool]:
    """Apply pure vN -> vN+1 migrations up to ``target_version`` without mutating the input."""
    registry = STATE_MIGRATIONS if migrations is None else migrations
    if target_version is None:
        # Default loads upgrade old states to the current persisted version only; opt-in newer
        # versions (for example v4 parallel rounds) are kept as they are, never auto-promoted.
        loaded = validate_state_schema(state, session_id=session_id, known_migrations=set(registry))
        eff_target = max(loaded, CURRENT_STATE_SCHEMA_VERSION)
    else:
        eff_target = target_version
    version = validate_state_schema(
        state, session_id=session_id, max_version=eff_target, known_migrations=set(registry)
    )
    if version == eff_target:
        return state, False
    current = copy.deepcopy(state)
    while version < eff_target:
        step = registry.get(version)
        if step is None:
            raise ValueError(
                f"UNSUPPORTED_STATE_SCHEMA: no migration step from schema_version={version} "
                f"to {version + 1}"
            )
        current = step(current)
        next_version = current.get("schema_version")
        if next_version != version + 1:
            raise ValueError(
                f"INVALID_MIGRATION: step for v{version} produced schema_version={next_version!r}"
            )
        version = next_version
    return current, True


def load_and_migrate_state_dict(state: Any, *, session_id: str | None = None) -> dict[str, Any]:
    """Validate a raw state dict and migrate it in memory only (never writes to disk)."""
    validate_state_schema(state, session_id=session_id, known_migrations=set(STATE_MIGRATIONS))
    migrated, _ = migrate_state_dict(state, session_id=session_id)
    return migrated
