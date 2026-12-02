"""Runtime trust-boundary guards: self-location check and safe executable resolution."""

from __future__ import annotations

import os
import zipimport
from pathlib import Path

from .platform_compat import candidate_executables, is_executable_file


def get_runtime_path() -> Path:
    """Return the resolved filesystem path of the running zipapp archive or package file."""
    loader = globals().get("__loader__")
    if isinstance(loader, zipimport.zipimporter):
        return Path(os.path.realpath(loader.archive))
    return Path(os.path.realpath(__file__))


def is_zipapp_runtime() -> bool:
    return isinstance(globals().get("__loader__"), zipimport.zipimporter)


def is_path_within(child: Path, parent: Path) -> bool:
    """Return True if ``child`` equals or is inside ``parent`` after realpath resolution."""
    try:
        resolved_child = Path(os.path.realpath(str(child)))
        resolved_parent = Path(os.path.realpath(str(parent)))
        return resolved_child == resolved_parent or resolved_parent in resolved_child.parents
    except OSError:
        return False


def assert_safe_runtime_location(repo_root: str | Path | None) -> None:
    """Fail closed if the executing Roundtable runtime resides inside the target repository.

    Contributors developing inside the Roundtable checkout itself may opt in with
    ``ROUNDTABLE_DEV=1``.
    """
    if repo_root is None:
        return
    if os.environ.get("ROUNDTABLE_DEV") == "1":
        return
    runtime_path = get_runtime_path()
    repo_path = Path(os.path.realpath(os.path.expanduser(str(repo_root))))
    if is_path_within(runtime_path, repo_path):
        raise PermissionError(
            "RUNTIME_IN_REPO_FORBIDDEN: refusing to execute Roundtable runtime located inside "
            f"target repository ({runtime_path} is within {repo_path}). Install Roundtable in "
            "user space (~/.local/bin/roundtable; roundtable.cmd on Windows) or set ROUNDTABLE_DEV=1 for local development."
        )


def _lexically_within(path: Path, parent: Path) -> bool:
    """``path`` as named (no link following) equals or is inside ``parent`` (as named or resolved)."""
    child = os.path.normcase(os.path.normpath(os.path.abspath(str(path))))
    for base in {os.path.abspath(str(parent)), os.path.realpath(str(parent))}:
        base = os.path.normcase(os.path.normpath(base))
        try:
            if os.path.commonpath([child, base]) == base:
                return True
        except ValueError:  # Different drives on Windows.
            continue
    return False


def _validate_candidate_not_in_repo(candidate: Path, repo_root: Path | None, label: str) -> str:
    """Check ``candidate`` against the repository boundary and return the exact path to launch.

    The returned path is the checked one, unresolved: a symlink (for example a virtualenv's
    ``python``) is started as itself. ``..`` components are refused because after a symlink they
    reach a different file than their lexically normalised form, so check and launch could differ.
    """
    if ".." in Path(candidate).parts:
        raise ValueError(f"UNSAFE_RELATIVE_BINARY: executable path must not contain '..' components, got {label!r}")
    abs_raw = Path(os.path.abspath(str(candidate)))
    resolved = Path(os.path.realpath(str(candidate)))
    if repo_root is not None:
        # Both directions: a link located in the repository (even one pointing outside) and an
        # outside link pointing into the repository are refused.
        if _lexically_within(abs_raw, repo_root) or is_path_within(resolved, repo_root):
            raise PermissionError(
                f"UNSAFE_BINARY_IN_REPO: refusing to execute {label!r} located or resolving inside "
                f"target repository ({abs_raw} -> {resolved}; repository {repo_root})"
            )
    return str(candidate if candidate.is_absolute() else abs_raw)


def resolve_safe_executable(
    name_or_path: str,
    *,
    repo_root: str | Path | None = None,
    env_path: str | None = None,
) -> str | None:
    """Resolve an executable strictly from absolute paths, rejecting repo-local binaries and relative PATH entries."""
    raw = (name_or_path or "").strip()
    if not raw or "\x00" in raw:
        return None
    # Keep the repository path as named; the checks compare against both it and its realpath.
    repo_path = Path(os.path.abspath(os.path.expanduser(str(repo_root)))) if repo_root is not None else None

    expanded = os.path.expanduser(raw)
    # A drive-qualified name such as ``C:python`` has no separator yet is relative to that drive's cwd.
    if "/" in expanded or os.sep in expanded or os.path.splitdrive(expanded)[0]:
        if not os.path.isabs(expanded):
            raise ValueError(
                f"UNSAFE_RELATIVE_BINARY: executable path must be absolute or a bare command name, got {name_or_path!r}"
            )
        for candidate in candidate_executables(Path(expanded)):
            if is_executable_file(candidate):
                return _validate_candidate_not_in_repo(candidate, repo_path, name_or_path)
        return None

    path_value = os.environ.get("PATH", "") if env_path is None else env_path
    for entry in path_value.split(os.pathsep):
        # Skip empty or relative PATH entries (e.g. "", ".", "./bin") so CWD can never shadow binaries.
        if not entry or not os.path.isabs(entry):
            continue
        dir_path = Path(entry)
        for candidate in candidate_executables(dir_path / expanded):
            if is_executable_file(candidate):
                return _validate_candidate_not_in_repo(candidate, repo_path, name_or_path)
    return None
