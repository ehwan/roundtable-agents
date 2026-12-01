"""Git baseline, snapshot hashing, meeting-only diff, and drift detection."""

from __future__ import annotations

import difflib
import hashlib
import json
import os
import shutil
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .security import resolve_safe_executable
from .storage import atomic_write_json, ensure_private_dir, read_json, session_dir, utc_now

_SAFE_GIT_CONFIG_FLAGS: tuple[str, ...] = (
    "-c",
    "core.hooksPath=/dev/null",
    "-c",
    "core.fsmonitor=false",
    "-c",
    "diff.external=",
    "-c",
    "core.pager=cat",
)


class GitUnavailableError(RuntimeError):
    """Git could not be resolved as a safe executable."""


def _is_git_marker(marker: Path) -> bool:
    if marker.is_symlink():
        return True
    try:
        with os.scandir(marker) as entries:
            # Some sandboxes create empty, read-only .git placeholders.
            return next(entries, None) is not None
    except FileNotFoundError:
        return False
    except OSError:
        # Linked worktree files and inaccessible metadata still mark a boundary.
        return True


def _git_boundary(path: str) -> tuple[str, bool]:
    """Find a Git marker without using Git, including linked worktree markers."""
    cur = Path(os.path.realpath(path))
    if cur.is_file():
        cur = cur.parent
    for candidate in (cur, *cur.parents):
        if _is_git_marker(candidate / ".git"):
            return str(candidate), True
    return str(cur), False


def _nearest_git_boundary(path: str) -> str:
    """Return the enclosing Git boundary or the canonical starting directory."""
    return _git_boundary(path)[0]


def require_git_executable(repo_root: str, git_binary: str = "git") -> str:
    boundary = _nearest_git_boundary(repo_root)
    git_bin = resolve_safe_executable(git_binary, repo_root=boundary)
    if not git_bin:
        raise GitUnavailableError("GIT_UNAVAILABLE: git binary not found on PATH")
    return git_bin


def _safe_git_argv(
    repo_root: str,
    args: list[str],
    *,
    no_optional_locks: bool = True,
    git_binary: str = "git",
) -> list[str]:
    """Build a hardened git argv with absolute binary path and untrusted-repo config guards."""
    git_bin = require_git_executable(repo_root, git_binary)
    argv = [git_bin]
    if no_optional_locks:
        argv.append("--no-optional-locks")
    argv.extend(_SAFE_GIT_CONFIG_FLAGS)
    argv.extend(["-C", repo_root])
    if args and args[0] == "diff":
        argv.append("diff")
        argv.extend(["--no-ext-diff", "--no-textconv"])
        argv.extend(args[1:])
    else:
        argv.extend(args)
    return argv


def _run_git(repo_root: str, args: list[str], check: bool = False) -> subprocess.CompletedProcess[bytes]:
    return subprocess.run(
        _safe_git_argv(repo_root, args, no_optional_locks=True),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=check,
    )


def _probe_git_repo(path: str, arg: str) -> subprocess.CompletedProcess[bytes] | None:
    try:
        return _run_git(path, ["rev-parse", arg])
    except GitUnavailableError:
        _, has_git_marker = _git_boundary(path)
        if has_git_marker or any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")):
            raise
        return None


def _open_safe_worktree_fd(root: Path, rel: str) -> tuple[int | None, str | None]:
    """Traverse every literal POSIX path component using dir_fd + O_NOFOLLOW + O_NONBLOCK."""
    if not rel or rel.startswith("/") or "\x00" in rel:
        return None, "invalid_path"
    parts = [p for p in rel.split("/") if p not in ("", ".")]
    if not parts or any(p == ".." for p in parts):
        return None, "invalid_path"

    dir_flags = os.O_RDONLY | getattr(os, "O_DIRECTORY", 0) | getattr(os, "O_NOFOLLOW", 0)
    leaf_flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)

    dfd: int | None = None
    try:
        dfd = os.open(os.path.realpath(str(root)), os.O_RDONLY | getattr(os, "O_DIRECTORY", 0))
        for idx, part in enumerate(parts[:-1]):
            try:
                nxt = os.open(part, dir_flags, dir_fd=dfd)
            except OSError as exc:
                # Distinguish missing path from symlink ancestor
                try:
                    st_l = os.lstat(part, dir_fd=dfd)
                    if stat.S_ISLNK(st_l.st_mode):
                        return None, f"symlink_ancestor ({part})"
                except FileNotFoundError:
                    return None, None
                except OSError:
                    pass
                return None, f"ancestor_blocked ({part}: {exc.strerror or exc})"
            os.close(dfd)
            dfd = nxt

        leaf = parts[-1]
        try:
            st_leaf = os.lstat(leaf, dir_fd=dfd)
        except FileNotFoundError:
            return None, None
        except OSError as exc:
            return None, f"stat_blocked ({exc.strerror or exc})"

        if stat.S_ISLNK(st_leaf.st_mode):
            try:
                target = os.readlink(leaf, dir_fd=dfd)
            except OSError:
                target = "<unreadable>"
            return None, f"symlink -> {target}"
        if stat.S_ISDIR(st_leaf.st_mode):
            return None, "directory"
        if not stat.S_ISREG(st_leaf.st_mode):
            return None, "non_regular_file"

        try:
            fd = os.open(leaf, leaf_flags, dir_fd=dfd)
        except OSError as exc:
            return None, f"open_blocked ({exc.strerror or exc})"
        st_open = os.fstat(fd)
        if not stat.S_ISREG(st_open.st_mode):
            os.close(fd)
            return None, "non_regular_file"
        return fd, None
    finally:
        if dfd is not None:
            os.close(dfd)


def _read_safe_worktree_bytes(root: Path, rel: str, max_bytes: int | None = None) -> tuple[bytes | None, str | None]:
    """Read a regular repository file via descriptor-relative O_NOFOLLOW traversal."""
    fd, note = _open_safe_worktree_fd(root, rel)
    if fd is None:
        return None, note
    try:
        st = os.fstat(fd)
        if max_bytes is not None and st.st_size > max_bytes:
            return None, f"exceeds_max_bytes ({st.st_size})"
        chunks: list[bytes] = []
        total = 0
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            total += len(chunk)
            if max_bytes is not None and total > max_bytes:
                return None, f"exceeds_max_bytes ({total})"
            chunks.append(chunk)
        return b"".join(chunks), None
    finally:
        os.close(fd)


def resolve_repo_root(path: str) -> str:
    """Resolve canonical Git repository root (or realpath if non-git)."""
    real = os.path.realpath(path)
    proc = _probe_git_repo(real, "--show-toplevel")
    if proc is not None and proc.returncode == 0:
        out = proc.stdout.decode("utf-8", errors="replace").strip()
        if out:
            return os.path.realpath(out)
    return real


def is_git_repo(repo_root: str) -> bool:
    proc = _probe_git_repo(repo_root, "--is-inside-work-tree")
    return proc is not None and proc.returncode == 0 and proc.stdout.decode("utf-8", errors="replace").strip() == "true"


def resolve_main_git_root(path: str) -> Path | None:
    """Return the canonical main Git worktree root, or None if path is not in a Git work tree."""
    real = os.path.realpath(path)
    if not is_git_repo(real):
        return None
    common = _run_git(real, ["rev-parse", "--git-common-dir"])
    if common.returncode == 0:
        raw = common.stdout.decode("utf-8", errors="replace").strip()
        if raw:
            common_path = Path(raw)
            if not common_path.is_absolute():
                common_path = Path(real) / common_path
            common_resolved = Path(os.path.realpath(str(common_path)))
            if common_resolved.name == ".git":
                main_root = common_resolved.parent
                if is_git_repo(str(main_root)):
                    return main_root
    return Path(resolve_repo_root(real))


def git_path_is_tracked(repo_root: str, path: str) -> bool:
    """Check both the index and HEAD so staged removals cannot hide tracked paths."""
    index = _run_git(repo_root, ["ls-files", "-z", "--", path], check=True)
    if index.stdout:
        return True
    head = _run_git(repo_root, ["rev-parse", "--verify", "--quiet", "HEAD"])
    if head.returncode == 1:
        return False
    head.check_returncode()
    return bool(_run_git(repo_root, ["ls-tree", "-z", "HEAD", "--", path], check=True).stdout)


def _file_sha256_safe(root: Path, rel: str) -> str:
    """Hash a worktree path using descriptor-relative O_NOFOLLOW traversal (never follows symlinks)."""
    fd, note = _open_safe_worktree_fd(root, rel)
    if fd is None:
        if note is None:
            return "MISSING"
        if note == "directory":
            return "DIR"
        return "special:" + hashlib.sha256(note.encode("utf-8")).hexdigest()
    try:
        h = hashlib.sha256()
        while True:
            chunk = os.read(fd, 65536)
            if not chunk:
                break
            h.update(chunk)
        return h.hexdigest()
    finally:
        os.close(fd)


def _file_sha256(path: Path) -> str:
    if path.is_symlink():
        target = os.readlink(path)
        return "symlink:" + hashlib.sha256(target.encode("utf-8")).hexdigest()
    if not path.exists():
        return "MISSING"
    if path.is_dir():
        return "DIR"
    h = hashlib.sha256()
    with path.open("rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _parse_porcelain_z(raw: bytes) -> list[dict[str, str]]:
    """Parse `git status --porcelain=v1 -z -uall` safely for spaces & UTF-8 names."""
    entries: list[dict[str, str]] = []
    tokens = raw.split(b"\x00")
    i = 0
    while i < len(tokens):
        tok = tokens[i]
        i += 1
        if not tok:
            continue
        if len(tok) < 4:
            continue
        xy = tok[:2].decode("ascii", errors="replace")
        path = tok[3:].decode("utf-8", errors="surrogateescape")
        orig_path = ""
        # Renames/copies in -z mode emit an extra NUL-terminated original path
        if xy[0] in ("R", "C") or xy[1] in ("R", "C"):
            if i < len(tokens):
                orig_path = tokens[i].decode("utf-8", errors="surrogateescape")
                i += 1
        entries.append({"xy": xy, "path": path, "orig_path": orig_path})
    return entries


def _get_index_blobs(repo_root: str, paths: list[str]) -> dict[str, str]:
    if not paths:
        return {}
    proc = _run_git(repo_root, ["ls-files", "-s", "-z", "--", *paths])
    if proc.returncode != 0:
        return {}
    blobs: dict[str, str] = {}
    for rec in proc.stdout.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta_b, path_b = rec.split(b"\t", 1)
        parts = meta_b.decode("ascii", errors="replace").split()
        if len(parts) >= 2:
            blobs[path_b.decode("utf-8", errors="surrogateescape")] = f"{parts[0]}:{parts[1]}"
    return blobs


def _get_head_blob(repo_root: str, rel_path: str) -> bytes | None:
    proc = _run_git(repo_root, ["show", f"HEAD:{rel_path}"])
    if proc.returncode != 0:
        return None
    return proc.stdout


def capture_git_snapshot(repo_root: str) -> dict[str, Any]:
    """Capture complete non-destructive Git state snapshot with deterministic snapshot_id."""
    root = resolve_repo_root(repo_root)
    if not is_git_repo(root):
        return {
            "is_git": False,
            "repo_root": root,
            "captured_at": utc_now(),
            "snapshot_id": "non-git",
            "head": None,
            "branch": None,
            "files": {},
            "staged_files": [],
            "unstaged_files": [],
            "untracked_files": [],
        }

    head_proc = _run_git(root, ["rev-parse", "HEAD"])
    head = head_proc.stdout.decode("utf-8", errors="replace").strip() if head_proc.returncode == 0 else None

    branch_proc = _run_git(root, ["rev-parse", "--abbrev-ref", "HEAD"])
    branch = branch_proc.stdout.decode("utf-8", errors="replace").strip() if branch_proc.returncode == 0 else None

    status_proc = _run_git(root, ["status", "--porcelain=v1", "-z", "-uall"])
    if status_proc.returncode != 0:
        err = status_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"GIT_STATUS_FAILED: {err or f'exit code {status_proc.returncode}'}")
    parsed = _parse_porcelain_z(status_proc.stdout)

    # Read-only full index fingerprint (never mutates .git/objects like git write-tree does!)
    ls_all_proc = _run_git(root, ["ls-files", "-s", "-z"])
    if ls_all_proc.returncode != 0:
        err = ls_all_proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"GIT_INDEX_READ_FAILED: {err or f'exit code {ls_all_proc.returncode}'}")
    index_tree = "v2:" + hashlib.sha256(ls_all_proc.stdout).hexdigest()

    index_blobs: dict[str, str] = {}
    for rec in ls_all_proc.stdout.split(b"\x00"):
        if not rec or b"\t" not in rec:
            continue
        meta_b, path_b = rec.split(b"\t", 1)
        parts = meta_b.decode("ascii", errors="replace").split()
        if len(parts) >= 2:
            index_blobs[path_b.decode("utf-8", errors="surrogateescape")] = f"{parts[0]}:{parts[1]}"

    files: dict[str, dict[str, Any]] = {}
    staged_files: list[str] = []
    unstaged_files: list[str] = []
    untracked_files: list[str] = []

    for entry in parsed:
        rel = entry["path"]
        xy = entry["xy"]
        orig_path = entry.get("orig_path") or ""
        wt_hash = _file_sha256_safe(Path(root), rel)
        idx_blob = index_blobs.get(rel)
        f_rec: dict[str, Any] = {
            "xy": xy,
            "worktree_sha256": wt_hash,
            "index_blob": idx_blob,
            "is_untracked": xy == "??",
            "is_staged": xy[0] not in (" ", "?"),
            "is_unstaged": xy[1] not in (" ", "?"),
        }
        if orig_path:
            f_rec["orig_path"] = orig_path
        files[rel] = f_rec
        if xy == "??":
            untracked_files.append(rel)
        else:
            if xy[0] != " ":
                staged_files.append(rel)
            if xy[1] != " ":
                unstaged_files.append(rel)

    diff_stat_proc = _run_git(root, ["diff", "--stat", "HEAD"]) if head else _run_git(root, ["diff", "--stat"])
    diff_stat = diff_stat_proc.stdout.decode("utf-8", errors="replace").strip()

    canonical = json.dumps(
        {
            "snapshot_version": 2,
            "head": head,
            "index_tree": index_tree,
            "files": {k: files[k] for k in sorted(files)},
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    snapshot_id = hashlib.sha256(canonical).hexdigest()[:16]

    return {
        "is_git": True,
        "snapshot_version": 2,
        "repo_root": root,
        "captured_at": utc_now(),
        "snapshot_id": snapshot_id,
        "head": head,
        "branch": branch,
        "index_tree": index_tree,
        "files": files,
        "staged_files": sorted(staged_files),
        "unstaged_files": sorted(unstaged_files),
        "untracked_files": sorted(untracked_files),
        "diff_stat": diff_stat,
    }


def save_pre_impl_file_copies(session_id: str, repo_root: str, snapshot: dict[str, Any]) -> dict[str, str]:
    """Copy dirty/untracked regular files at pre_impl into session dir without following symlinks."""
    snap_dir = ensure_private_dir(session_dir(session_id) / "snapshots" / "pre_impl")
    manifest: dict[str, str] = {}
    root = Path(resolve_repo_root(repo_root))
    for rel in snapshot.get("files", {}):
        data, note = _read_safe_worktree_bytes(root, rel, max_bytes=4 * 1024 * 1024)
        if data is not None and note is None:
            key = hashlib.sha256(rel.encode("utf-8")).hexdigest()[:24]
            dst = snap_dir / key
            try:
                dst.write_bytes(data)
                os.chmod(dst, 0o600)
                manifest[rel] = key
            except OSError:
                pass
    atomic_write_json(snap_dir / "manifest.json", manifest)
    return manifest


def detect_drift(expected: dict[str, Any], current: dict[str, Any]) -> dict[str, Any]:
    """Compare two snapshots to detect external/user modifications, HEAD movement, or index changes."""
    if not expected.get("is_git") or not current.get("is_git"):
        return {"drifted": False, "reasons": [], "changed_files": []}

    reasons: list[str] = []
    changed_files: list[str] = []

    if expected.get("snapshot_version", 1) != current.get("snapshot_version", 1):
        reasons.append(
            f"Snapshot format version changed ({expected.get('snapshot_version', 1)} -> {current.get('snapshot_version', 1)}); recapture required"
        )
    if expected.get("head") != current.get("head"):
        reasons.append(f"HEAD moved: {expected.get('head')} -> {current.get('head')}")
    if expected.get("index_tree") != current.get("index_tree"):
        reasons.append("Git index (staged changes) changed externally")

    exp_files = expected.get("files", {})
    cur_files = current.get("files", {})
    all_paths = sorted(set(exp_files.keys()) | set(cur_files.keys()))

    for path in all_paths:
        ef = exp_files.get(path)
        cf = cur_files.get(path)
        if ef is None and cf is not None:
            changed_files.append(path)
            if cf.get("orig_path"):
                changed_files.append(cf["orig_path"])
            reasons.append(f"New dirty/untracked file appeared: {path}")
        elif ef is not None and cf is None:
            changed_files.append(path)
            if ef.get("orig_path"):
                changed_files.append(ef["orig_path"])
            reasons.append(f"Previously dirty/untracked file disappeared or reverted: {path}")
        elif ef != cf:
            changed_files.append(path)
            if ef.get("orig_path"):
                changed_files.append(ef["orig_path"])
            if cf.get("orig_path"):
                changed_files.append(cf["orig_path"])
            if ef.get("worktree_sha256") != cf.get("worktree_sha256"):
                reasons.append(f"Working tree content changed: {path}")
            elif ef.get("index_blob") != cf.get("index_blob"):
                reasons.append(f"Staged blob changed: {path}")
            else:
                reasons.append(f"Git status changed: {path} ({ef.get('xy')} -> {cf.get('xy')})")

    return {
        "drifted": len(reasons) > 0,
        "reasons": reasons,
        "changed_files": sorted(set(changed_files)),
        "expected_snapshot_id": expected.get("snapshot_id"),
        "current_snapshot_id": current.get("snapshot_id"),
    }


def _read_pre_impl_content(session_id: str, repo_root: str, rel: str, pre_impl_snap: dict[str, Any]) -> bytes | None:
    snap_dir = session_dir(session_id) / "snapshots" / "pre_impl"
    manifest_path = snap_dir / "manifest.json"
    if manifest_path.exists():
        manifest = read_json(manifest_path)
        if rel in manifest:
            copy_path = snap_dir / manifest[rel]
            if copy_path.exists():
                return copy_path.read_bytes()
    # If file wasn't dirty at pre_impl, its pre_impl content equals HEAD:<rel>
    if rel not in pre_impl_snap.get("files", {}):
        return _get_head_blob(repo_root, rel)
    return None


def _is_probably_binary(data: bytes) -> bool:
    return b"\x00" in data[:8192]


def compute_meeting_diff(
    session_id: str,
    repo_root: str,
    pre_impl_snap: dict[str, Any],
    current_snap: dict[str, Any],
    max_bytes: int = 16384,
) -> dict[str, Any]:
    """Compute diff of ONLY changes introduced after pre_impl_snap, separating user pre-existing edits."""
    root = Path(resolve_repo_root(repo_root))
    pre_files = pre_impl_snap.get("files", {})
    cur_files = current_snap.get("files", {})
    all_paths = sorted(set(pre_files.keys()) | set(cur_files.keys()))

    meeting_changed: list[str] = []
    preexisting_untouched: list[str] = []
    overlapping_with_user: list[str] = []
    new_untracked: list[str] = []
    binary_files: list[str] = []
    symlink_files: list[str] = []
    diff_chunks: list[str] = []

    for rel in all_paths:
        pf = pre_files.get(rel)
        cf = cur_files.get(rel)
        if pf == cf:
            preexisting_untouched.append(rel)
            continue

        # Worktree content actually changed relative to pre_impl
        meeting_changed.append(rel)
        if pf is not None:
            overlapping_with_user.append(rel)
        if cf is not None and cf.get("is_untracked") and pf is None:
            new_untracked.append(rel)

        before_bytes = _read_pre_impl_content(session_id, str(root), rel, pre_impl_snap)
        after_bytes, special_note = _read_safe_worktree_bytes(root, rel)

        if special_note is not None:
            symlink_files.append(rel)
            diff_chunks.append(
                f"--- pre_impl/{rel}\n+++ current/{rel}\n[special path not read for safety: {special_note}]\n"
            )
            continue

        if (before_bytes and _is_probably_binary(before_bytes)) or (after_bytes and _is_probably_binary(after_bytes)):
            binary_files.append(rel)
            diff_chunks.append(
                f"--- pre_impl/{rel}\n+++ current/{rel}\n[binary file changed: before={len(before_bytes or b'')}B after={len(after_bytes or b'')}B]\n"
            )
            continue

        before_lines = (before_bytes or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        after_lines = (after_bytes or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        udiff = "".join(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"pre_impl/{rel}",
                tofile=f"current/{rel}",
                n=3,
            )
        )
        if udiff:
            diff_chunks.append(udiff)

    full_diff = "\n".join(diff_chunks)
    encoded = full_diff.encode("utf-8")
    truncated = False
    if len(encoded) > max_bytes:
        full_diff = encoded[:max_bytes].decode("utf-8", errors="ignore") + "\n... [diff truncated to budget; inspect files directly in repo] ...\n"
        truncated = True

    return {
        "baseline_snapshot_id": pre_impl_snap.get("snapshot_id"),
        "current_snapshot_id": current_snap.get("snapshot_id"),
        "meeting_changed_files": meeting_changed,
        "overlapping_with_user_baseline": overlapping_with_user,
        "preexisting_untouched_files": preexisting_untouched,
        "new_untracked_files": new_untracked,
        "binary_files": binary_files,
        "symlink_files": symlink_files,
        "diff_text": full_diff,
        "diff_truncated": truncated,
    }


def normalize_repo_relpath(raw: str) -> str:
    """Keep a Git-reported POSIX relative path literal (never strip spaces or rewrite backslashes)."""
    s = raw
    while s.startswith("./"):
        s = s[2:]
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    return s


def normalize_scope_rule(raw: str) -> str:
    """Validate and normalize a configured allowed_paths rule while preserving significant spaces."""
    if not isinstance(raw, str) or not raw or not raw.strip():
        raise ValueError(f"INVALID_ALLOWED_PATH_RULE: empty or whitespace-only rule {raw!r}")
    if "\x00" in raw or raw.startswith("/"):
        raise ValueError(f"INVALID_ALLOWED_PATH_RULE: malformed rule {raw!r}")
    s = raw
    while s.startswith("./"):
        s = s[2:]
    while len(s) > 1 and s.endswith("/"):
        s = s[:-1]
    if not s or ".." in s.split("/"):
        raise ValueError(f"INVALID_ALLOWED_PATH_RULE: malformed rule {raw!r}")
    return s


def _path_matches_rule(norm_rel: str, norm_rule: str) -> bool:
    if not norm_rel or norm_rel.startswith("/") or "\x00" in norm_rel or ".." in norm_rel.split("/"):
        return False
    if norm_rule in (".", "*"):
        return True
    return norm_rel == norm_rule or norm_rel.startswith(norm_rule + "/")


def check_allowed_paths(changed_files: list[str], allowed_paths: list[str]) -> list[str]:
    """Return any changed files that violate allowed_paths scope (dotfile- and literal-POSIX-safe)."""
    if not allowed_paths:
        return []
    violations: list[str] = []
    norm_allowed = [normalize_scope_rule(p) for p in allowed_paths]
    for rel in changed_files:
        norm_rel = normalize_repo_relpath(rel)
        if not any(_path_matches_rule(norm_rel, rule) for rule in norm_allowed):
            violations.append(rel)
    return violations


def validate_allowed_paths(rules: list[str] | None) -> list[str]:
    """Validate every configured allowed_paths rule upfront and return normalized rules."""
    if not rules:
        return []
    return [normalize_scope_rule(p) for p in rules]


def is_allowed_paths_subset(requested_paths: list[str], base_paths: list[str]) -> list[str]:
    """Validate all rules and return any requested_paths that widen beyond base_paths."""
    norm_req_pairs = [(req, normalize_scope_rule(req)) for req in (requested_paths or [])]
    norm_base = [normalize_scope_rule(p) for p in (base_paths or [])]
    if not norm_base or not norm_req_pairs:
        return []
    if any(r in (".", "*") for r in norm_base):
        return []
    widened: list[str] = []
    for req, norm_req in norm_req_pairs:
        if norm_req in (".", "*") or not any(_path_matches_rule(norm_req, rule) for rule in norm_base):
            widened.append(req)
    return widened


def resolve_git_ref(repo_root: str, ref: str = "HEAD") -> str:
    """Pin a Git ref (e.g. HEAD, main, commit SHA) to a full 40-char commit hash."""
    root = resolve_repo_root(repo_root)
    proc = _run_git(root, ["rev-parse", "--verify", f"{ref}^{{commit}}"])
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"GIT_REF_INVALID ({ref}): {err or 'cannot resolve commit'}")
    return proc.stdout.decode("utf-8", errors="replace").strip()


def create_isolated_worktree(repo_root: str, worktree_path: Path, base_ref: str = "HEAD") -> dict[str, Any]:
    """Create a detached session-private git worktree at base_ref without touching original dirty state."""
    root = resolve_repo_root(repo_root)
    if not is_git_repo(root):
        raise RuntimeError("WORKTREE_REQUIRES_GIT: isolated worktree mode requires a Git repository")
    base_commit = resolve_git_ref(root, base_ref)
    ensure_private_dir(worktree_path.parent)
    if worktree_path.exists():
        raise RuntimeError(f"WORKTREE_EXISTS: isolated worktree path already exists: {worktree_path}")
    proc = subprocess.run(
        _safe_git_argv(root, ["worktree", "add", "--detach", str(worktree_path), base_commit], no_optional_locks=False),
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if proc.returncode != 0:
        err = proc.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"WORKTREE_CREATE_FAILED: {err or f'exit code {proc.returncode}'}")
    try:
        os.chmod(worktree_path, 0o700)
    except OSError:
        pass
    return {
        "worktree_path": os.path.realpath(str(worktree_path)),
        "base_ref": base_ref,
        "base_commit": base_commit,
    }


def remove_isolated_worktree(repo_root: str, worktree_path: Path) -> dict[str, Any]:
    """Remove ONLY the registered session worktree without running repo-wide prune."""
    root = resolve_repo_root(repo_root)
    wt_str = str(worktree_path)
    removed_via_git = False
    if is_git_repo(root):
        proc = subprocess.run(
            _safe_git_argv(root, ["worktree", "remove", "--force", wt_str], no_optional_locks=False),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            check=False,
        )
        if proc.returncode == 0:
            removed_via_git = True
        else:
            # If the worktree directory was already manually deleted, remove ONLY its specific
            # admin dir inside .git/worktrees/<name> (never repo-wide prune).
            git_common_proc = _run_git(root, ["rev-parse", "--git-common-dir"])
            if git_common_proc.returncode == 0:
                common_dir = Path(git_common_proc.stdout.decode("utf-8", errors="replace").strip())
                if not common_dir.is_absolute():
                    common_dir = (Path(root) / common_dir).resolve()
                wt_admin_root = common_dir / "worktrees"
                if wt_admin_root.is_dir():
                    target_real = os.path.realpath(wt_str)
                    for child in wt_admin_root.iterdir():
                        gitdir_file = child / "gitdir"
                        if gitdir_file.is_file():
                            try:
                                recorded = gitdir_file.read_text(encoding="utf-8", errors="replace").strip()
                                rec_wt = os.path.realpath(str(Path(recorded).parent))
                                if rec_wt == target_real:
                                    shutil.rmtree(child, ignore_errors=True)
                                    removed_via_git = True
                            except OSError:
                                pass
    if worktree_path.exists():
        shutil.rmtree(worktree_path, ignore_errors=True)
    return {"removed": not worktree_path.exists(), "removed_via_git": removed_via_git, "worktree_path": wt_str}


def export_worktree_patch(worktree_path: str, base_commit: str) -> dict[str, Any]:
    """Export lossless binary+untracked patch from worktree using a temporary index file.

    Never mutates the live worktree's index or snapshot_id!
    """
    wt = resolve_repo_root(worktree_path)
    with tempfile.TemporaryDirectory(prefix="rt-idx-") as tmpdir:
        tmp_index = Path(tmpdir) / "index"
        env = os.environ.copy()
        env["GIT_INDEX_FILE"] = str(tmp_index)

        p_read = subprocess.run(
            _safe_git_argv(wt, ["read-tree", base_commit], no_optional_locks=True),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        if p_read.returncode != 0:
            raise RuntimeError(
                f"PATCH_EXPORT_FAILED (read-tree): {p_read.stderr.decode('utf-8', errors='replace').strip()}"
            )

        p_add = subprocess.run(
            _safe_git_argv(wt, ["add", "-A"], no_optional_locks=True),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        if p_add.returncode != 0:
            raise RuntimeError(
                f"PATCH_EXPORT_FAILED (add -A): {p_add.stderr.decode('utf-8', errors='replace').strip()}"
            )

        p_names = subprocess.run(
            _safe_git_argv(wt, ["diff", "--cached", "--name-status", "-z", base_commit], no_optional_locks=True),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        if p_names.returncode != 0:
            raise RuntimeError(
                f"PATCH_EXPORT_FAILED (name-status): {p_names.stderr.decode('utf-8', errors='replace').strip()}"
            )

        touched: list[str] = []
        toks = p_names.stdout.split(b"\x00")
        i = 0
        while i < len(toks):
            st_b = toks[i]
            i += 1
            if not st_b:
                continue
            status_code = st_b.decode("ascii", errors="replace")
            if status_code.startswith(("R", "C")):
                if i + 1 < len(toks):
                    p1 = toks[i].decode("utf-8", errors="surrogateescape")
                    p2 = toks[i + 1].decode("utf-8", errors="surrogateescape")
                    touched.extend([p1, p2])
                    i += 2
            else:
                if i < len(toks):
                    p1 = toks[i].decode("utf-8", errors="surrogateescape")
                    touched.append(p1)
                    i += 1

        p_diff = subprocess.run(
            _safe_git_argv(wt, ["diff", "--binary", "--cached", base_commit], no_optional_locks=True),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            check=False,
        )
        if p_diff.returncode != 0:
            raise RuntimeError(
                f"PATCH_EXPORT_FAILED (diff): {p_diff.stderr.decode('utf-8', errors='replace').strip()}"
            )

        patch_bytes = p_diff.stdout
        return {
            "base_commit": base_commit,
            "touched_paths": sorted(set(touched)),
            "patch_bytes": patch_bytes,
            "patch_sha256": hashlib.sha256(patch_bytes).hexdigest(),
        }


def apply_worktree_patch(
    repo_root: str,
    patch_bytes: bytes,
    touched_paths: list[str],
    expected_base_head: str | None = None,
) -> dict[str, Any]:
    """Preflight and apply lossless patch onto original repo_root without touching its staged index."""
    root = resolve_repo_root(repo_root)
    if expected_base_head:
        cur_head = resolve_git_ref(root, "HEAD")
        if cur_head != expected_base_head:
            raise RuntimeError(
                f"APPLY_CONFLICT: target repo HEAD moved ({expected_base_head} -> {cur_head})"
            )

    if not patch_bytes:
        return {"applied": True, "empty": True, "touched_paths": []}

    # Check tracked/untracked collisions on target repo_root
    status_proc = _run_git(root, ["status", "--porcelain=v1", "-z", "-uall"])
    if status_proc.returncode != 0:
        raise RuntimeError(f"APPLY_CONFLICT: git status failed on target repo")
    dirty_entries = _parse_porcelain_z(status_proc.stdout)
    dirty_paths: set[str] = set()
    for e in dirty_entries:
        dirty_paths.add(e["path"])
        if e.get("orig_path"):
            dirty_paths.add(e["orig_path"])

    collisions = sorted(set(touched_paths) & dirty_paths)
    if collisions:
        raise RuntimeError(
            f"APPLY_CONFLICT: target repo has dirty or untracked overlapping file(s): {', '.join(collisions)}"
        )

    # Check if any newly added path already exists on disk (e.g., ignored file)
    # Plain `git apply --check` catches this and preserves staged index (NO --3way!).
    p_check = subprocess.run(
        _safe_git_argv(root, ["apply", "--check", "-"], no_optional_locks=True),
        input=patch_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_check.returncode != 0:
        err = p_check.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"APPLY_CONFLICT: git apply --check failed: {err}")

    p_apply = subprocess.run(
        _safe_git_argv(root, ["apply", "-"], no_optional_locks=False),
        input=patch_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_apply.returncode != 0:
        err = p_apply.stderr.decode("utf-8", errors="replace").strip()
        raise RuntimeError(f"APPLY_FAILED: git apply failed: {err}")

    return {"applied": True, "empty": False, "touched_paths": list(touched_paths)}


def check_patch_apply_state(repo_root: str, patch_bytes: bytes) -> str:
    """Distinguish whether an interrupted patch was already applied, not yet applied, or conflicted."""
    if not patch_bytes:
        return "already_applied"
    root = resolve_repo_root(repo_root)
    p_rev = subprocess.run(
        _safe_git_argv(root, ["apply", "--reverse", "--check", "-"], no_optional_locks=True),
        input=patch_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_rev.returncode == 0:
        return "already_applied"
    p_fwd = subprocess.run(
        _safe_git_argv(root, ["apply", "--check", "-"], no_optional_locks=True),
        input=patch_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        check=False,
    )
    if p_fwd.returncode == 0:
        return "not_applied"
    return "conflict"


def compute_ref_diff(
    repo_root: str,
    base_commit: str,
    current_snap: dict[str, Any],
    max_bytes: int = 16384,
) -> dict[str, Any]:
    """Compute diff between a pinned base commit and current worktree for standalone review mode."""
    root = Path(resolve_repo_root(repo_root))
    proc_names = _run_git(str(root), ["diff", "--name-only", "-z", base_commit])
    tracked_changed = [
        p.decode("utf-8", errors="surrogateescape")
        for p in proc_names.stdout.split(b"\x00")
        if p
    ]
    untracked = list(current_snap.get("untracked_files") or [])
    all_changed = sorted(set(tracked_changed) | set(untracked))

    binary_files: list[str] = []
    symlink_files: list[str] = []
    diff_chunks: list[str] = []

    for rel in all_changed:
        p_before = _run_git(str(root), ["show", f"{base_commit}:{rel}"])
        before_bytes = p_before.stdout if p_before.returncode == 0 else None
        after_bytes, special_note = _read_safe_worktree_bytes(root, rel)

        if special_note is not None:
            symlink_files.append(rel)
            diff_chunks.append(
                f"--- {base_commit[:8]}/{rel}\n+++ current/{rel}\n[special path not read for safety: {special_note}]\n"
            )
            continue

        if (before_bytes and _is_probably_binary(before_bytes)) or (after_bytes and _is_probably_binary(after_bytes)):
            binary_files.append(rel)
            diff_chunks.append(
                f"--- {base_commit[:8]}/{rel}\n+++ current/{rel}\n[binary file changed: before={len(before_bytes or b'')}B after={len(after_bytes or b'')}B]\n"
            )
            continue

        before_lines = (before_bytes or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        after_lines = (after_bytes or b"").decode("utf-8", errors="replace").splitlines(keepends=True)
        udiff = "".join(
            difflib.unified_diff(
                before_lines,
                after_lines,
                fromfile=f"{base_commit[:8]}/{rel}",
                tofile=f"current/{rel}",
                n=3,
            )
        )
        if udiff:
            diff_chunks.append(udiff)

    full_diff = "\n".join(diff_chunks)
    encoded = full_diff.encode("utf-8")
    truncated = False
    if len(encoded) > max_bytes:
        full_diff = (
            encoded[:max_bytes].decode("utf-8", errors="ignore")
            + "\n... [diff truncated to budget; inspect files directly in repo] ...\n"
        )
        truncated = True

    return {
        "baseline_snapshot_id": base_commit[:16],
        "current_snapshot_id": current_snap.get("snapshot_id"),
        "meeting_changed_files": all_changed,
        "overlapping_with_user_baseline": [],
        "preexisting_untouched_files": [],
        "new_untracked_files": untracked,
        "binary_files": binary_files,
        "symlink_files": symlink_files,
        "diff_text": full_diff,
        "diff_truncated": truncated,
    }
