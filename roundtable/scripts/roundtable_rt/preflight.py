"""Host access preflight (``roundtable verify --host-access``).

Checks, from the host process only, the accesses a participant turn depends on before any charged
model call is made:

* repository read/traverse (and Git read where the folder is inside a Git boundary);
* meeting-state and private-temp write, using a disposable anonymous file only inside an existing,
  validated, Roundtable-dedicated state directory and the private temp directory the runner uses;
* each participant's resolved executable and its effective CLI home path (path access only),
  resolved against the same work-tree root the meeting uses;
* whether the host process may create TCP sockets, per address family.

Guarantees: no provider request, no participant or repository program is run (Git runs with the
hardened argv from ``git_ops``), no credential file is opened, and no directory is created and no
permission or DACL is changed (on Windows too). Paths that would need creation or repair are
reported as ``advisory``; so is every access that is not actually exercised. A host-side result
never proves what a participant's own child sandbox may do; that is listed under ``unverified``.
"""

from __future__ import annotations

import errno
import os
import socket
import stat
import subprocess
import tempfile
from pathlib import Path
from typing import Any

from .constants import PARTICIPANTS, redact_secrets
from .platform_compat import IS_WINDOWS, is_link_like, private_dir_problem

# Per-CLI login/cache home: env override name and default relative to the child's home directory.
# Only path metadata is inspected; nothing below these directories is opened.
CLI_HOME_HINTS: dict[str, tuple[str | None, str]] = {
    "agy": (None, ".gemini/antigravity-cli"),
    "claude": ("CLAUDE_CONFIG_DIR", ".claude"),
    "codex": ("CODEX_HOME", ".codex"),
}
# Paths not documented by the CLI itself; reported as estimates.
_ESTIMATED_HOMES = frozenset({"agy"})

UNVERIFIED_BY_HOST = (
    "provider reachability (DNS, proxy, TLS) - TCP socket creation is not a connection",
    "login validity and quota for each participant CLI",
    "access inside each participant CLI's own child sandbox (it may differ from the host's)",
    "repository reads performed by the participant model at run time",
)

# Windows socket calls raise a plain OSError whose errno is the Winsock code (WSAEACCES, 10013),
# not EACCES (13), so it must be listed explicitly to be classified as a permission denial.
_PERMISSION_ERRNOS = {errno.EPERM, errno.EACCES, errno.EROFS} | (
    {errno.WSAEACCES} if hasattr(errno, "WSAEACCES") else set()
)
_UNSUPPORTED_ERRNOS = {errno.EAFNOSUPPORT, getattr(errno, "EPROTONOSUPPORT", -1)}


def _safe_error(exc: BaseException) -> dict[str, Any]:
    if isinstance(exc, OSError):
        code = exc.errno
        name = errno.errorcode.get(code) if isinstance(code, int) else None
        message = exc.strerror or exc.__class__.__name__
        return {"errno": name, "error": redact_secrets(str(message))}
    return {"errno": None, "error": redact_secrets(f"{exc.__class__.__name__}: {exc}")[:512]}


def _status_for_error(exc: BaseException) -> str:
    if isinstance(exc, PermissionError):
        return "denied"
    if isinstance(exc, OSError) and exc.errno in _PERMISSION_ERRNOS:
        return "denied"
    if isinstance(exc, (FileNotFoundError, NotADirectoryError)):
        return "missing"
    return "error"


def _check(
    check: str,
    operation: str,
    *,
    path: str | None = None,
    participant: str | None = None,
    status: str = "ok",
    confidence: str = "confirmed",
    exc: BaseException | None = None,
    detail: str | None = None,
) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "check": check,
        "actor": "host",
        "operation": operation,
        "path": redact_secrets(path) if path else None,
        "status": status,
        "confidence": confidence,
        "errno": None,
        "error": None,
    }
    if participant is not None:
        entry["participant"] = participant
    if exc is not None:
        entry.update(_safe_error(exc))
    if detail:
        entry["detail"] = redact_secrets(detail)
    return entry


def _failed(check: str, operation: str, exc: BaseException, **kw: Any) -> dict[str, Any]:
    return _check(check, operation, status=_status_for_error(exc), exc=exc, **kw)


# --------------------------------------------------------------------------- repository


def _git_rev_parse(path: str) -> subprocess.CompletedProcess[bytes]:
    """Hardened, read-only ``git rev-parse`` with its raw exit code and stderr (seam for tests)."""
    from .git_ops import _run_git

    return _run_git(path, ["rev-parse", "--is-inside-work-tree", "--show-toplevel"])


def _git_boundary_exists(path: str) -> bool:
    from .git_ops import _git_boundary

    return _git_boundary(path)[1] or any(name in os.environ for name in ("GIT_DIR", "GIT_WORK_TREE"))


def _git_stderr_excerpt(raw: bytes) -> str:
    from .cli_runner import sanitize_diagnostic_text

    return sanitize_diagnostic_text(raw.decode("utf-8", errors="replace"), 256, keep_tail=False)


def check_git_access(repo: Path) -> tuple[list[dict[str, Any]], Path]:
    """Return Git read checks and the work-tree root the meeting would use (``repo`` if not Git)."""
    from .git_ops import GitUnavailableError

    path = str(repo)
    op = "git rev-parse --is-inside-work-tree --show-toplevel"
    try:
        has_boundary = _git_boundary_exists(path)
    except OSError as exc:
        return [_failed("git", "locate Git boundary", exc, path=path)], repo
    try:
        proc = _git_rev_parse(path)
    except GitUnavailableError as exc:
        status = "error" if has_boundary else "not_applicable"
        return [_check("git", op, path=path, status=status, exc=exc)], repo
    except OSError as exc:
        return [_failed("git", op, exc, path=path)], repo

    lines = proc.stdout.decode("utf-8", errors="replace").splitlines()
    if proc.returncode == 0 and lines and lines[0].strip() == "true":
        top = Path(lines[1].strip()) if len(lines) > 1 and lines[1].strip() else repo
        detail = None if top == repo else f"meeting work root is the Git top level {top}"
        return [_check("git", op, path=path, detail=detail)], top
    if not has_boundary:
        return [_check("git", op, path=path, status="not_applicable",
                       detail="no Git boundary; Git read checks skipped")], repo
    # A Git boundary exists but Git cannot read it: never report it as a plain folder.
    excerpt = _git_stderr_excerpt(proc.stderr or b"")
    lowered = excerpt.lower()
    status = "denied" if ("permission denied" in lowered or "operation not permitted" in lowered) else "error"
    if "dubious ownership" in lowered:
        excerpt += " (Git safe.directory ownership check)"
    entry = _check("git", op, path=path, status=status,
                   detail=f"exit code {proc.returncode}: {excerpt}" if excerpt else f"exit code {proc.returncode}")
    entry["errno"] = "EACCES" if status == "denied" else None
    return [entry], repo


def check_repo_access(repo: Path) -> tuple[list[dict[str, Any]], Path]:
    out: list[dict[str, Any]] = []
    path = str(repo)
    try:
        info = os.stat(repo)
        if not stat.S_ISDIR(info.st_mode):
            raise NotADirectoryError(errno.ENOTDIR, "not a directory", path)
        with os.scandir(repo) as entries:
            next(entries, None)
        out.append(_check("repo", "open+list directory", path=path))
    except OSError as exc:
        out.append(_failed("repo", "open+list directory", exc, path=path))
        return out, repo

    if not IS_WINDOWS:
        traversable = os.access(repo, os.X_OK)
        out.append(_check(
            "repo", "traverse directory", path=path,
            status="ok" if traversable else "denied",
            **({} if traversable else {"exc": PermissionError(errno.EACCES, "search permission denied", path)}),
        ))
    # The participant (not the host) writes the worktree; report only the host's advisory view.
    out.append(_check(
        "repo", "write worktree (not probed)", path=path,
        status="ok" if os.access(repo, os.W_OK) else "denied", confidence="advisory",
    ))
    git_checks, work_root = check_git_access(repo)
    out += git_checks
    return out, work_root


# --------------------------------------------------------------------------- state / temp


def _disposable_write(directory: str | None) -> None:
    """Create and drop an anonymous/unnamed temp file in ``directory`` (removed on close)."""
    with tempfile.TemporaryFile(prefix=".rt-preflight-", dir=directory):
        pass


def _windows_roundtable_dir() -> Path:
    """Path of ``%LOCALAPPDATA%\\roundtable`` computed exactly like ``windows_lock_dir`` but never created."""
    base = os.environ.get("LOCALAPPDATA")
    root = Path(base) if base and os.path.isabs(base) else Path.home() / "AppData" / "Local"
    return root / "roundtable"


def _may_be_repo_local_state(state_root: Path) -> bool:
    """True when ``validate_state_root`` could treat ``state_root`` as a repository's own state dir.

    That validator only considers a repository owner for a path (as configured or resolved) named
    ``.roundtable-tmp``; every other path goes to the external validator, which takes no lock.
    """
    from .config import REPO_STATE_DIRNAME

    if state_root.name == REPO_STATE_DIRNAME:
        return True
    try:
        return state_root.resolve().name == REPO_STATE_DIRNAME
    except (OSError, RuntimeError):
        return True  # Cannot rule it out: treat as repository-local.


def _capture_state_root(work_root: Path) -> tuple[Path, bool]:
    """Resolve the effective state root and project-override flag from ONE read of env + user config.

    Same precedence as ``config.get_configured_state_root`` / ``validate_configured_state_root``,
    but captured once so classification, validation and the write probe all use the same path.
    """
    from .config import _load_trusted_user_config_silent, resolve_default_state_root

    env_value = os.environ.get("ROUNDTABLE_STATE_DIR")
    user_value = _load_trusted_user_config_silent().get("storage.state_dir")
    configured = env_value or user_value
    if configured:
        state_root = Path(configured).expanduser()
    else:
        state_root, _, _ = resolve_default_state_root(work_root)
    allow_project_override = bool(env_value) or not bool(user_value)
    return state_root.expanduser(), allow_project_override


def _validate_captured_state_root(
    state_root: Path, work_root: Path, *, allow_project_override: bool, preflight: bool,
) -> None:
    """Non-mutating validation of exactly ``state_root`` (never re-read from configuration)."""
    from .config import _validate_external_state_root, validate_state_root

    if not IS_WINDOWS:
        validate_state_root(
            state_root, work_root, allow_project_override=allow_project_override, preflight=preflight,
        )
        return
    # Windows, known external root (repository-local candidates never get here). Apply the same
    # in-repository check as validate_state_root, then the lock-free external validator directly,
    # so the path cannot be reclassified into the repository-state validator that creates locks.
    resolved = state_root.resolve()
    target = work_root.expanduser().resolve()
    if resolved.is_relative_to(target):
        raise ValueError(
            f"STATE_DIR_INSIDE_REPO: use an external state directory or set ROUNDTABLE_STATE_DIR "
            f"to the absolute path of {target / '.roundtable-tmp'} in a Git repository."
        )
    _validate_external_state_root(state_root, initialize=False, preflight=preflight)


def check_state_access(work_root: Path) -> list[dict[str, Any]]:
    try:
        state_root, allow_project_override = _capture_state_root(work_root)
    except (OSError, ValueError) as exc:
        return [_failed("state", "resolve state directory", exc)]
    path = str(state_root)

    def validate(preflight: bool) -> None:
        _validate_captured_state_root(
            state_root, work_root, allow_project_override=allow_project_override, preflight=preflight,
        )

    if IS_WINDOWS and _may_be_repo_local_state(state_root):
        # The Windows repository-state validator takes a shared lock on a per-directory file under
        # %LOCALAPPDATA%\roundtable\locks opened with O_CREAT (and may create that directory with a
        # DACL). Any existence pre-check would race with deletion, so never call it from preflight.
        return [_check(
            "state", "validate state directory (not probed)", path=path, status="not_probed",
            confidence="advisory",
            detail="repository-local state on Windows: validation would create a Roundtable lock file",
        )]

    try:
        # Strict, non-mutating validation: never initialize or repair from a diagnostic command.
        validate(False)
    except ValueError as strict_exc:
        try:
            validate(True)
        except (ValueError, OSError) as exc:
            return [_check("state", "validate state directory", path=path, status="error", exc=exc)]
        # Only 'roundtable init' may repair it; do not write into a directory that is not private yet.
        return [_check(
            "state", "validate state directory", path=path, status="repairable", confidence="advisory",
            exc=strict_exc, detail="'roundtable init' repairs this dedicated directory; write not probed",
        )]
    except OSError as exc:
        return [_failed("state", "validate state directory", exc, path=path)]

    if not state_root.exists():
        parent = state_root
        while not parent.exists() and parent != parent.parent:
            parent = parent.parent
        # Not Roundtable's directory yet: never write into an arbitrary ancestor.
        return [_check(
            "state", "create state directory (not probed)", path=str(parent),
            status="ok" if os.access(parent, os.W_OK | (0 if IS_WINDOWS else os.X_OK)) else "denied",
            confidence="advisory",
            detail=f"state directory {path} does not exist yet; reported nearest existing ancestor",
        )]
    try:
        _disposable_write(path)
    except OSError as exc:
        return [_failed("state", "create+delete temporary file", exc, path=path)]
    return [_check("state", "create+delete temporary file", path=path)]


def check_temp_access() -> list[dict[str, Any]]:
    if not IS_WINDOWS:
        # POSIX runner temp files live in the platform temp dir with 0600 files (private_temp_dir() is None).
        try:
            shown = tempfile.gettempdir()
        except OSError as exc:
            return [_failed("temp", "locate temporary directory", exc)]
        try:
            _disposable_write(None)
        except OSError as exc:
            return [_failed("temp", "create+delete temporary file", exc, path=shown)]
        return [_check("temp", "create+delete temporary file", path=shown)]

    # Windows: inspect %LOCALAPPDATA%\roundtable\tmp without private_temp_dir(), which may create it
    # or repair its DACL.
    directory = _windows_roundtable_dir() / "tmp"
    shown = str(directory)
    try:
        info = os.lstat(directory)
    except FileNotFoundError:
        return [_check("temp", "create+delete temporary file (not probed)", path=shown, status="not_probed",
                       confidence="advisory", detail="private temp directory is created on first participant call")]
    except OSError as exc:
        return [_failed("temp", "inspect private temp directory", exc, path=shown)]
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        return [_check("temp", "inspect private temp directory", path=shown, status="error",
                       detail="must be a real directory")]
    try:
        problem = private_dir_problem(directory)
    except OSError as exc:
        return [_failed("temp", "inspect private temp directory", exc, path=shown)]
    if problem is not None:
        return [_check("temp", "inspect private temp directory", path=shown, status="repairable",
                       confidence="advisory",
                       detail=f"not private ({problem}); the next participant call repairs it; write not probed")]
    try:
        _disposable_write(shown)
    except OSError as exc:
        return [_failed("temp", "create+delete temporary file", exc, path=shown)]
    return [_check("temp", "create+delete temporary file", path=shown)]


# --------------------------------------------------------------------------- network


def check_socket_creation() -> list[dict[str, Any]]:
    """Create and close an unconnected TCP socket per address family; never connects or resolves names."""
    families = [(socket.AF_INET, "AF_INET")]
    if getattr(socket, "AF_INET6", None) is not None:
        families.append((socket.AF_INET6, "AF_INET6"))
    results: list[tuple[str, str, OSError | None]] = []
    for family, label in families:
        try:
            sock = socket.socket(family, socket.SOCK_STREAM)
        except OSError as exc:
            if exc.errno in _PERMISSION_ERRNOS:
                results.append((label, "denied", exc))
            elif exc.errno in _UNSUPPORTED_ERRNOS:
                results.append((label, "unsupported", exc))
            else:
                results.append((label, "error", exc))
            continue
        sock.close()
        results.append((label, "ok", None))

    available = [status for _, status, _ in results if status != "unsupported"]
    any_ok = "ok" in available
    # A permission denial is confirmed only when *every* available family was denied by permission.
    all_denied = bool(available) and all(status == "denied" for status in available)
    out: list[dict[str, Any]] = []
    for label, status, exc in results:
        op = f"create TCP socket ({label})"
        if status == "ok":
            detail = "host socket creation only; reachability, login and quota are not verified"
            out.append(_check("network", op, detail=detail))
        elif status == "unsupported":
            out.append(_check("network", op, status="unsupported", exc=exc,
                              detail="address family not available on this host"))
        elif any_ok:
            # Another family works: the provider may still be reachable through it.
            out.append(_check("network", op, status=status, exc=exc, confidence="advisory",
                              detail="this host process cannot create sockets of this family; other families work"))
        elif status == "denied":
            detail = (
                "every available family is denied by permission: this host process cannot create TCP "
                "sockets, and participants launched from it likely cannot either"
                if all_denied else
                "permission denied for this family; another family failed for a non-permission reason"
            )
            out.append(_check("network", op, status="denied", exc=exc,
                              confidence="confirmed" if all_denied else "advisory", detail=detail))
        else:
            # Non-permission failure (e.g. EMFILE/ENOBUFS) with no working family: a real host error,
            # but not evidence of a network permission policy.
            out.append(_check("network", op, status="error", exc=exc,
                              detail="socket creation failed for a non-permission reason"))
    return out


# --------------------------------------------------------------------------- participants


def _cli_home_path(participant: str, env: dict[str, str], work_root: Path) -> tuple[Path | None, str]:
    """Resolve the CLI home as the child sees it: values are literal (no ``~``/shell expansion), and
    relative values are joined to the child's cwd (the meeting work root)."""
    var, default_rel = CLI_HOME_HINTS.get(participant, (None, ""))
    if var and env.get(var):
        raw = Path(env[var])
        if raw.is_absolute():
            return raw, f"${var}"
        return work_root / raw, f"${var} (relative; joined to the work root, passed literally without ~ expansion)"
    home = env.get("USERPROFILE" if IS_WINDOWS else "HOME") or env.get("HOME")
    if not home:
        return None, "home directory"
    base = Path(home)
    if not base.is_absolute():
        base = work_root / base
    source = f"default ~/{default_rel}" if default_rel else "home directory"
    if participant in _ESTIMATED_HOMES:
        source += " (estimated path)"
    return (base / default_rel if default_rel else base), source


def check_participant(participant: str, work_root: Path, *, explicit: bool) -> list[dict[str, Any]]:
    from .cli_runner import build_cli_environment, resolve_cli_binary

    out: list[dict[str, Any]] = []
    try:
        binary = resolve_cli_binary(participant, repo_root=work_root)
    except (OSError, ValueError) as exc:
        # Policy refusals (e.g. UNSAFE_BINARY_IN_REPO, INV-1) carry no errno; keep their reason.
        reason = None if getattr(exc, "errno", None) else str(exc)
        out.append(_check("executable", "resolve executable", participant=participant,
                          status=_status_for_error(exc) if isinstance(exc, OSError) else "error", exc=exc,
                          detail=reason))
    else:
        if not binary:
            out.append(_check(
                "executable", "resolve executable", participant=participant,
                status="missing", confidence="confirmed" if explicit else "advisory",
                detail="not found on absolute PATH entries or cli.<name>_bin",
            ))
        else:
            ok = os.access(binary, os.X_OK) if not IS_WINDOWS else os.path.isfile(binary)
            out.append(_check(
                "executable", "stat+access executable (not run)", path=binary, participant=participant,
                status="ok" if ok else "denied",
                **({} if ok else {"exc": PermissionError(errno.EACCES, "execute permission denied", binary)}),
            ))

    try:
        env = build_cli_environment(participant, include_subcli_markers=False)
    except (OSError, ValueError) as exc:
        out.append(_check("cli_home", "build child environment", participant=participant, status="error", exc=exc))
        return out
    home, source = _cli_home_path(participant, env, work_root)
    if home is None:
        out.append(_check("cli_home", "locate CLI home", participant=participant, status="missing",
                          confidence="advisory", detail="no HOME/USERPROFILE in the child environment"))
        return out
    # An estimated path (e.g. AGY's) may simply be wrong, so none of its results can fail the check.
    estimated = participant in _ESTIMATED_HOMES and source.startswith("default")
    try:
        info = os.stat(home)
    except OSError as exc:
        entry = _failed("cli_home", "stat CLI home", exc, path=str(home), participant=participant,
                        detail=f"from {source}")
        entry["confidence"] = "advisory" if (estimated or entry["status"] == "missing") else "confirmed"
        out.append(entry)
        return out
    if not stat.S_ISDIR(info.st_mode):
        out.append(_check("cli_home", "stat CLI home", path=str(home), participant=participant,
                          status="error", confidence="advisory" if estimated else "confirmed",
                          detail=f"from {source}; not a directory"))
        return out
    mode = os.R_OK | os.W_OK | (0 if IS_WINDOWS else os.X_OK)
    accessible = os.access(home, mode)
    # os.access ignores ACLs/sandbox policy, so the result is advisory; nothing inside is opened.
    out.append(_check(
        "cli_home", "read/write/traverse CLI home (not probed)", path=str(home), participant=participant,
        status="ok" if accessible else "denied", confidence="advisory",
        detail=f"from {source}; login/cache contents not read",
    ))
    return out


# --------------------------------------------------------------------------- entry point


def verify_host_access(repo_root: str | Path | None, participants: list[str] | None = None) -> dict[str, Any]:
    repo = Path(repo_root or os.getcwd()).expanduser()
    try:
        repo = repo.resolve()
    except OSError:
        pass
    explicit = participants is not None
    selected = list(participants) if participants is not None else list(PARTICIPANTS)
    unknown = [p for p in selected if p not in PARTICIPANTS]
    if unknown:
        raise ValueError(f"Unknown participant(s): {', '.join(unknown)} (known: {', '.join(PARTICIPANTS)})")

    checks, work_root = check_repo_access(repo)
    checks += check_state_access(work_root)
    checks += check_temp_access()
    checks += check_socket_creation()
    for participant in selected:
        checks += check_participant(participant, work_root, explicit=explicit)

    failing = {"denied", "error", "missing"}
    failures = [c for c in checks if c["confidence"] == "confirmed" and c["status"] in failing]
    advisories = [c for c in checks if c["confidence"] == "advisory" and c["status"] != "ok"]
    return {
        "ok": not failures,
        "repo": str(repo),
        "work_root": str(work_root),
        "participants": selected,
        "checks": checks,
        "failures": len(failures),
        "advisories": len(advisories),
        "unverified": list(UNVERIFIED_BY_HOST),
    }
