"""Schema-driven TOML configuration loader, validator, and comment-preserving editor.

Python 3.10 standard-library only (zero external dependencies).
"""

from __future__ import annotations

import contextlib
import contextvars
import math
import os
import re
import stat
import tempfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator

from .platform_compat import (
    IS_WINDOWS,
    MAX_WAIT_SECONDS,
    O_BINARY,
    SUPPORTS_DIR_FD,
    directory_lock,
    harden_private_dir,
    harden_private_tree,
    harden_private_tree_at,
    is_link_like,
    owner_is_repairable,
    lock_fd,
    private_dir_problem,
    read_is_ignore_all,
    replace_file,
)
from .platform_compat import lstat_is_link_like  # Junction-aware on Windows
from .security import assert_safe_runtime_location

from .adapters import all_host_env_names, all_host_env_prefixes, list_adapters
from .constants import (
    DEFAULT_BLIND_ROUNDS,
    DEFAULT_HOST,
    DEFAULT_LIMITS,
    DEFAULT_REVIEW_POLICY,
    EFFORT_LEVELS_BY_CLI,
    MAX_BLIND_ROUNDS,
    MIN_BLIND_ROUNDS,
    MODEL_NAME_RE,
    MODES,
    PARTICIPANTS,
    PROFILE_PRESETS,
    PROFILES,
    RECIPE_DEFINITIONS,
    RECIPES,
    REVIEW_POLICIES,
    SECRET_PATTERNS,
    SUB_CLIS,
    redact_secrets,
    redact_secrets_deep,
    resolve_participants,
)

REPO_CONFIG_FILENAME = ".roundtable.toml"
REPO_STATE_DIRNAME = ".roundtable-tmp"
SUPPORTED_SYNTAX_NOTE = (
    "Supported TOML subset: [section] / [a.b] tables, # comments, quoted strings, "
    "integers, floats, booleans (true/false), and single-line string arrays."
)

CLI_HOST_ENV_NAMES = all_host_env_names()
CLI_HOST_ENV_PREFIXES = all_host_env_prefixes()
_CLI_ENV_KEYS = frozenset(f"cli.{cli}_env" for cli in PARTICIPANTS)
_CLI_ENV_NAME = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_CLI_SECRET_ENV_NAME = re.compile(r"(?:^|_)(?:KEY|TOKEN|PASSWORD|SECRET|CREDENTIALS?)(?:_|$)")
_CLI_ENV_PROTECTED_NAMES = CLI_HOST_ENV_NAMES | {
    "APPDATA", "BASH_ENV", "COMSPEC", "ENV", "HOME", "HOMEDRIVE", "HOMEPATH", "LOCALAPPDATA",
    "NODEFAULTCURRENTDIRECTORYINEXEPATH", "PATH", "PATHEXT", "SYSTEMROOT", "USERPROFILE", "WINDIR",
}
_CLI_ENV_PROTECTED_PREFIXES = CLI_HOST_ENV_PREFIXES + ("ROUNDTABLE_", "LD_", "DYLD_", "NODE_", "PYTHON")


@dataclass(frozen=True)
class ConfigOption:
    key: str
    section: str
    name: str
    value_type: str  # "str" | "int" | "float" | "bool" | "str_list"
    default: Any
    description: str
    repo_policy: str  # "safe" | "lower_only" | "manual_only" | "trusted_only" | "forbidden"
    choices: tuple[str, ...] | None = None
    min_value: int | float | None = None
    example: Any = None
    env_var: str | None = None
    nullable: bool = True
    max_value: int | float | None = None


CONFIG_SCHEMA: tuple[ConfigOption, ...] = (
    ConfigOption(
        key="approval.mode",
        section="approval",
        name="mode",
        value_type="str",
        default="manual",
        choices=("manual", "auto"),
        nullable=False,
        description="Roundtable approval mode. Only the user or init flag can enable auto.",
        repo_policy="manual_only",
    ),
    # [storage]
    ConfigOption(
        key="storage.state_dir",
        section="storage",
        name="state_dir",
        value_type="str",
        default=None,
        description=(
            "Directory for live session state and locks. "
            "Unset defaults to <repo>/.roundtable-tmp inside a Git repository, or "
            "$XDG_STATE_HOME/roundtable (~/.local/state/roundtable) outside Git. "
            "Set an external directory here or via $ROUNDTABLE_STATE_DIR to override."
        ),
        repo_policy="forbidden",
        example="~/.local/state/roundtable",
        env_var="ROUNDTABLE_STATE_DIR",
    ),
    # [export]
    ConfigOption(
        key="export.dir",
        section="export",
        name="dir",
        value_type="str",
        default=None,
        description=(
            "Optional default destination under <repo>/.roundtable/ for `roundtable export --to-repo` "
            "(for example: .roundtable/archive). Must remain strictly inside .roundtable/."
        ),
        repo_policy="trusted_only",
        example=".roundtable/sessions",
    ),
    # [defaults]
    ConfigOption(
        key="defaults.host",
        section="defaults",
        name="host",
        value_type="str",
        default=DEFAULT_HOST,
        description="Default interactive host CLI (orchestrator and moderator; agy, codex, or claude).",
        repo_policy="trusted_only",
        choices=PARTICIPANTS,
        example="agy",
        nullable=False,
    ),
    ConfigOption(
        key="defaults.participants",
        section="defaults",
        name="participants",
        value_type="str_list",
        default=None,
        description=(
            "Default sub-CLI meeting participant roster (at least 2 of agy, codex, claude). "
            "Unset defaults to [agy, codex, claude]."
        ),
        repo_policy="trusted_only",
        choices=PARTICIPANTS,
        example=["agy", "codex", "claude"],
    ),
    ConfigOption(
        key="defaults.mode",
        section="defaults",
        name="mode",
        value_type="str",
        default="full",
        description="Default meeting workflow mode (full, discuss, plan, or review).",
        repo_policy="safe",
        choices=MODES,
        example="full",
        nullable=False,
    ),
    ConfigOption(
        key="defaults.blind_rounds",
        section="defaults",
        name="blind_rounds",
        value_type="int",
        default=DEFAULT_BLIND_ROUNDS,
        description="Number of sequential blind opening rounds. Set to 0 to disable. Ignored in review mode.",
        repo_policy="safe",
        min_value=MIN_BLIND_ROUNDS,
        max_value=MAX_BLIND_ROUNDS,
        example=DEFAULT_BLIND_ROUNDS,
        nullable=False,
    ),
    ConfigOption(
        key="defaults.profile",
        section="defaults",
        name="profile",
        value_type="str",
        default="balanced",
        description="Default operational budget and exploration profile (fast, balanced, or deep).",
        repo_policy="safe",
        choices=PROFILES,
        example="balanced",
        nullable=False,
    ),
    ConfigOption(
        key="defaults.review_policy",
        section="defaults",
        name="review_policy",
        value_type="str",
        default=DEFAULT_REVIEW_POLICY,
        description="Default reviewer assignment. Use all to assign every eligible participant when reviewers are omitted.",
        repo_policy="safe",
        choices=REVIEW_POLICIES,
        nullable=False,
    ),
    ConfigOption(
        key="defaults.review_base",
        section="defaults",
        name="review_base",
        value_type="str",
        default=None,
        description="Default base ref for standalone review mode (for example: HEAD, main, or dirty).",
        repo_policy="safe",
        example="HEAD",
    ),
    ConfigOption(
        key="defaults.test_timeout",
        section="defaults",
        name="test_timeout",
        value_type="int",
        default=None,
        description="Timeout in seconds for host-executed `roundtable run-test` commands (unset allows any duration).",
        repo_policy="lower_only",
        min_value=1,
        max_value=MAX_WAIT_SECONDS,
        example=300,
    ),
    ConfigOption(
        key="defaults.status_interval",
        section="defaults",
        name="status_interval",
        value_type="float",
        default=1.0,
        description="Default polling interval in seconds for `roundtable status --watch`.",
        repo_policy="safe",
        min_value=0.1,
        example=1.0,
        nullable=False,
    ),
    # [models]
    *(
        ConfigOption(
            key=f"models.{adapter.id}",
            section="models",
            name=adapter.id,
            value_type="str",
            default=None,
            description=adapter.model_description,
            repo_policy="safe",
            example=adapter.model_example,
        )
        for adapter in list_adapters()
    ),
    # [effort]
    *(
        ConfigOption(
            key=f"effort.{adapter.id}",
            section="effort",
            name=adapter.id,
            value_type="str",
            default=None,
            description=adapter.effort_description,
            repo_policy="safe",
            choices=adapter.effort_levels,
            example=adapter.effort_example,
        )
        for adapter in list_adapters()
    ),
    # [limits]
    ConfigOption(
        key="limits.max_total_calls",
        section="limits",
        name="max_total_calls",
        value_type="int",
        default=None,
        description="Maximum total participant calls across the meeting (unset inherits from profile; balanced=36).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_total_calls"],
    ),
    ConfigOption(
        key="limits.max_discussion_calls",
        section="limits",
        name="max_discussion_calls",
        value_type="int",
        default=None,
        description="Maximum calls during the discuss phase (unset inherits from profile; balanced=18).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_discussion_calls"],
    ),
    ConfigOption(
        key="limits.max_moderator_checks",
        section="limits",
        name="max_moderator_checks",
        value_type="int",
        default=None,
        description="Maximum moderator stall checks per meeting (unset inherits from profile; balanced=10).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_moderator_checks"],
    ),
    ConfigOption(
        key="limits.max_revisions",
        section="limits",
        name="max_revisions",
        value_type="int",
        default=None,
        description="Maximum REQUEST_CHANGES rework cycles (unset inherits from profile; balanced=3).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_revisions"],
    ),
    ConfigOption(
        key="limits.max_no_progress",
        section="limits",
        name="max_no_progress",
        value_type="int",
        default=None,
        description="Consecutive no-progress moderator checks before stall pause (unset inherits from profile; balanced=3).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_no_progress"],
    ),
    ConfigOption(
        key="limits.max_total_seconds",
        section="limits",
        name="max_total_seconds",
        value_type="int",
        default=None,
        description=(
            "Maximum recorded work time in seconds for participant calls and host run-test commands. "
            "Excludes idle time and user waits. Unset disables the work time cap."
        ),
        repo_policy="lower_only",
        min_value=1,
        max_value=MAX_WAIT_SECONDS,
        example=2700,
    ),
    ConfigOption(
        key="limits.max_call_seconds",
        section="limits",
        name="max_call_seconds",
        value_type="int",
        default=None,
        description="Seconds without stdout or stderr before stopping a sub-CLI (default 600 for all profiles).",
        repo_policy="lower_only",
        min_value=1,
        max_value=MAX_WAIT_SECONDS,
        example=DEFAULT_LIMITS["max_call_seconds"],
    ),
    ConfigOption(
        key="limits.max_input_bytes",
        section="limits",
        name="max_input_bytes",
        value_type="int",
        default=None,
        description="Maximum UTF-8 prompt bytes transmitted per sub-CLI call (unset inherits from profile; balanced=32768).",
        repo_policy="lower_only",
        min_value=512,
        example=DEFAULT_LIMITS["max_input_bytes"],
    ),
    ConfigOption(
        key="limits.max_readonly_retries",
        section="limits",
        name="max_readonly_retries",
        value_type="int",
        default=None,
        description="Transient retry count for read-only sub-CLI calls (unset inherits from profile; balanced=1).",
        repo_policy="lower_only",
        min_value=1,
        example=DEFAULT_LIMITS["max_readonly_retries"],
    ),
    # [token_budgets.<adapter>]
    *(
        opt
        for adapter in list_adapters()
        for opt in (
            ConfigOption(
                key=f"token_budgets.{adapter.id}.max_tokens",
                section=f"token_budgets.{adapter.id}",
                name="max_tokens",
                value_type="int",
                default=None,
                description=adapter.token_budget_max_description,
                repo_policy="lower_only",
                min_value=1,
                example=100000,
            ),
            ConfigOption(
                key=f"token_budgets.{adapter.id}.strict",
                section=f"token_budgets.{adapter.id}",
                name="strict",
                value_type="bool",
                default=False,
                description=adapter.token_budget_strict_description,
                repo_policy="trusted_only",
                example=False,
                nullable=False,
            ),
        )
    ),
    # [cli]
    *(
        ConfigOption(
            key=f"cli.{adapter.id}_bin",
            section="cli",
            name=f"{adapter.id}_bin",
            value_type="str",
            default=None,
            description=adapter.bin_description,
            repo_policy="forbidden",
            example=adapter.default_binary,
            env_var=adapter.bin_env_var,
        )
        for adapter in list_adapters()
    ),
    *(
        ConfigOption(
            key=f"cli.{adapter.id}_env",
            section="cli",
            name=f"{adapter.id}_env",
            value_type="str_list",
            default=None,
            description=adapter.env_description,
            repo_policy="forbidden",
            example=list(adapter.env_example),
        )
        for adapter in list_adapters()
    ),
    *(
        ConfigOption(
            key=adapter.usage_scope_config_key,
            section="cli",
            name=adapter.usage_scope_config_name,
            value_type="str",
            default=None,
            description=adapter.usage_scope_description or "",
            repo_policy="forbidden",
            choices=("per_call", "session_cumulative"),
            example="session_cumulative",
            env_var=adapter.usage_scope_env_var,
        )
        for adapter in list_adapters()
        if adapter.usage_scope_config_key and adapter.usage_scope_config_name
    ),
    *(
        ConfigOption(
            key=adapter.windows_sandbox_config_key,
            section="cli",
            name=adapter.windows_sandbox_config_name,
            value_type="str",
            default=None,
            description=adapter.windows_sandbox_description or "",
            repo_policy="forbidden",
            choices=adapter.windows_sandbox_choices,
            example=adapter.windows_sandbox_choices[0],
            env_var=adapter.windows_sandbox_env_var,
        )
        for adapter in list_adapters()
        if adapter.windows_sandbox_config_key and adapter.windows_sandbox_config_name
    ),
)

SCHEMA_BY_KEY: dict[str, ConfigOption] = {opt.key: opt for opt in CONFIG_SCHEMA}

SECTION_ORDER: tuple[str, ...] = (
    "storage",
    "export",
    "approval",
    "defaults",
    "models",
    "effort",
    "limits",
    *(f"token_budgets.{adapter.id}" for adapter in list_adapters()),
    "cli",
)

SECTION_HEADERS: dict[str, str] = {
    "storage": "Live session storage (trusted user config only)",
    "export": "Redacted Markdown export to <repo>/.roundtable/",
    "approval": "Roundtable approval mode",
    "defaults": "Default session options (overridden by CLI flags on `roundtable init`)",
    "models": "Default sub-CLI models",
    "effort": "Default sub-CLI thinking / reasoning effort levels",
    "limits": "Operational budget overrides (unset keys inherit from the resolved profile preset)",
    **{
        f"token_budgets.{adapter.id}": f"Optional cumulative token budget for {adapter.display_name} sub-CLI"
        for adapter in list_adapters()
    },
    "cli": "Sub-CLI binary overrides and accounting (trusted user config or env only)",
}

_SECTION_RE = re.compile(r"^\[([A-Za-z0-9_]+(?:\.[A-Za-z0-9_]+)*)\]$")
_KEY_RE = re.compile(r"^[A-Za-z0-9_]+$")
_INT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)$")
_FLOAT_RE = re.compile(r"^[+-]?(?:0|[1-9][0-9]*)\.[0-9]+$")
_DATE_LIKE_RE = re.compile(r"^\d{4}-\d{2}-\d{2}")


def get_user_config_path() -> Path:
    """Resolve user-level config file path ($ROUNDTABLE_CONFIG > $XDG_CONFIG_HOME > ~/.config)."""
    override = os.environ.get("ROUNDTABLE_CONFIG")
    if override:
        return Path(override).expanduser()
    xdg = os.environ.get("XDG_CONFIG_HOME")
    if xdg:
        return Path(xdg).expanduser() / "roundtable" / "config.toml"
    return Path.home() / ".config" / "roundtable" / "config.toml"


def get_repo_config_path(repo_root: str | Path) -> Path:
    """Return the optional repository-local config path (<repo>/.roundtable.toml)."""
    return Path(repo_root).expanduser() / REPO_CONFIG_FILENAME


def validate_model_name(cli: str, model: str) -> str:
    if cli not in SUB_CLIS:
        raise ValueError(f"Unknown sub-CLI for model: {cli!r}")
    if not isinstance(model, str) or not model.strip():
        raise ValueError(f"Empty model name for {cli}")
    cleaned = model.strip()
    if _contains_secret(cleaned):
        raise ValueError(f"SECRET_VALUE_FORBIDDEN: model value for {cli} matches a credential pattern")
    if not MODEL_NAME_RE.match(cleaned):
        raise ValueError(
            f"INVALID_MODEL_NAME: {cleaned!r} must match {MODEL_NAME_RE.pattern} and cannot start with '-'"
        )
    return cleaned


def validate_effort_level(cli: str, effort: str) -> str:
    if cli not in EFFORT_LEVELS_BY_CLI:
        raise ValueError(f"Unknown sub-CLI for effort: {cli!r}")
    if not isinstance(effort, str) or not effort.strip():
        raise ValueError(f"Empty effort level for {cli}")
    cleaned = effort.strip()
    allowed = EFFORT_LEVELS_BY_CLI[cli]
    if cleaned not in allowed:
        raise ValueError(
            f"INVALID_EFFORT_LEVEL: {cleaned!r} for {cli}; expected one of {', '.join(allowed)}"
        )
    return cleaned


def validate_export_dir(export_dir: str) -> str:
    if not isinstance(export_dir, str) or not export_dir.strip():
        raise ValueError("export.dir must be a non-empty relative path under .roundtable/")
    cleaned = export_dir.strip()
    p = Path(cleaned)
    if p.is_absolute() or cleaned.startswith("~"):
        raise ValueError("export.dir must be a relative path under .roundtable/")
    parts = p.parts
    if not parts or parts[0] != ".roundtable" or len(parts) < 2:
        raise ValueError("export.dir must be a subdirectory under .roundtable/ (for example: .roundtable/sessions)")
    if any(part in ("..", ".", ".git") for part in parts):
        raise ValueError("export.dir cannot contain '.', '..', or '.git' path components")
    return "/".join(parts)


def validate_state_root(
    state_root: str | Path,
    repo_root: str | Path | None = None,
    *,
    initialize: bool = False,
    require_initialized: bool = False,
    allow_project_override: bool = False,
    preflight: bool = False,
) -> bool:
    """Validate storage and return whether it is the repository's dedicated state directory.

    ``preflight`` (the read-only check ``init`` runs before resolving configuration) tolerates a
    Windows permission problem that the subsequent ``initialize=True`` call will repair.
    """
    from .git_ops import git_path_is_tracked, is_git_repo, resolve_main_git_root, resolve_repo_root

    configured = Path(state_root).expanduser()
    resolved = configured.resolve()
    target = Path(repo_root).expanduser().resolve() if repo_root is not None else None

    # Check both parents so links through the reserved name cannot turn it into external storage.
    candidates = dict.fromkeys(
        path.parent.resolve() for path in (configured, resolved) if path.name == REPO_STATE_DIRNAME
    )
    owner = next(
        (parent for parent in candidates if is_git_repo(str(parent)) and resolve_repo_root(str(parent)) == str(parent)),
        None,
    )
    if owner is None:
        if target is None or not resolved.is_relative_to(target):
            _validate_external_state_root(configured, initialize=initialize, preflight=preflight)
            return False
        raise ValueError(
            f"STATE_DIR_INSIDE_REPO: use an external state directory or set ROUNDTABLE_STATE_DIR "
            f"to the absolute path of {target / REPO_STATE_DIRNAME} in a Git repository."
        )

    local = owner / REPO_STATE_DIRNAME
    if not allow_project_override or not configured.is_absolute():
        raise ValueError(f"STATE_DIR_INSIDE_REPO: set ROUNDTABLE_STATE_DIR to the absolute path {local}")
    if target is not None and target != owner:
        target_main = resolve_main_git_root(str(target)) if target.exists() else None
        if target_main != owner:
            raise ValueError(f"STATE_DIR_INSIDE_REPO: {local} is reserved for its own repository ({owner})")
    if configured.name != REPO_STATE_DIRNAME or resolved != local or lstat_is_link_like(configured):
        raise ValueError(f"UNSAFE_REPO_STATE_DIR: use the real directory {local} without a state-directory symlink")
    if git_path_is_tracked(str(owner), REPO_STATE_DIRNAME):
        raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} has tracked or staged contents")

    if initialize:
        try:
            local.mkdir(mode=0o700, exist_ok=True)
        except FileExistsError as exc:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} must be a real directory") from exc
    if not SUPPORTS_DIR_FD:
        return _validate_repo_state_dir_by_path(
            local, initialize=initialize, require_initialized=require_initialized, preflight=preflight,
        )
    try:
        directory = os.open(local, os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW)
    except FileNotFoundError as exc:
        if require_initialized:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: missing Roundtable state directory {local}") from exc
        return True
    except OSError as exc:
        raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} must be a real directory: {exc.strerror}") from exc

    # Same policy as the Windows path-based validator; descriptor-relative mechanism.
    try:
        lock_fd(directory, shared=not initialize)
        info = os.fstat(directory)
        entries = set(os.listdir(directory))
        if info.st_uid != os.geteuid() or ".git" in entries:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} must be owned by the user and dedicated to Roundtable")
        children: list[str] = []
        for name in ("sessions", "locks"):
            if name in entries:
                if not stat.S_ISDIR(os.stat(name, dir_fd=directory, follow_symlinks=False).st_mode):
                    raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local / name} must be a real directory")
                children.append(name)
        ignore_valid = False
        if ".gitignore" in entries:
            flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
            try:
                with os.fdopen(os.open(".gitignore", flags, dir_fd=directory), "rb") as handle:
                    ignore_valid = stat.S_ISREG(os.fstat(handle.fileno()).st_mode) and read_is_ignore_all(handle)
            except OSError:
                ignore_valid = False

        def tree_problem(include_sessions: bool) -> str | None:
            return _posix_tree_problem(directory, children, include_sessions=include_sessions)

        # Repair only a directory confirmed to be Roundtable's own; a rejected init never changes modes.
        dedicated = ignore_valid or (not entries and initialize)
        problem = tree_problem(initialize or preflight)
        repairable = problem is not None and dedicated
        if repairable and initialize:
            harden_private_tree_at(directory)  # Descriptor-anchored; never re-resolves the path.
            problem = tree_problem(True)
        elif repairable and preflight:
            problem = None  # The init that follows repairs it.
        if ".gitignore" in entries and not ignore_valid:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} needs private permissions and a .gitignore containing only '*'")
        if ".gitignore" not in entries and (entries or require_initialized):
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} is missing its Roundtable .gitignore")
        if problem is not None:
            raise ValueError(
                f"UNSAFE_REPO_STATE_DIR: {local} is not private to the current user ({problem}). "
                "Run 'roundtable init' once to repair a directory you own, or use an external state directory."
            )
        if ".gitignore" not in entries and initialize:
            flags = os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW
            with os.fdopen(os.open(".gitignore", flags, 0o600, dir_fd=directory), "wb") as handle:
                handle.write(b"*\n")
    finally:
        os.close(directory)
    return True


_EXTERNAL_STATE_ENTRIES = frozenset({"sessions", "locks"})


def _state_tree_problem(
    root: Path, children: set[str] | frozenset[str], *, include_sessions: bool = False,
) -> str | None:
    """First privacy problem in a state root (strict: owner + protected DACL) or its sessions/locks
    (which may only inherit from it), so ``init`` can decide on one repair for the whole tree."""
    problem = private_dir_problem(root)
    if problem is not None:
        return problem
    for name in sorted(children):
        child_problem = private_dir_problem(root / name, require_protected=False)
        if child_problem is not None:
            return f"{name}: {child_problem}"
    if include_sessions and "sessions" in children:
        # init (and its preflight) also scan every session so they can be repaired; ordinary access
        # checks only the selected session (storage.check_state_access), so an unsafe sibling never
        # blocks work on a healthy one.
        for entry in sorted((root / "sessions").iterdir()):
            if is_link_like(os.lstat(entry)) or not entry.is_dir():
                continue  # Links are never repaired; readers refuse them.
            session_problem = private_dir_problem(entry, require_protected=False)
            if session_problem is not None:
                return f"sessions/{entry.name}: {session_problem}"
    return None


def _posix_tree_problem(dir_fd: int, children: list[str] | set[str], *, include_sessions: bool) -> str | None:
    """POSIX privacy of a state tree held open as ``dir_fd`` (owner + no group/other bits).

    Checks the root itself, its ``sessions``/``locks`` children and, for init and its preflight
    only, every session directory, all through descriptors (no path re-resolution).
    """
    euid = os.geteuid()

    def describe(label: str, info: os.stat_result) -> str | None:
        if info.st_uid != euid:
            return f"{label}: owned by uid {info.st_uid}, not the current user"
        if info.st_mode & 0o077:
            return f"{label}: mode {stat.S_IMODE(info.st_mode):04o} grants group/other access"
        return None

    root_info = os.fstat(dir_fd)
    if root_info.st_uid != euid:
        return f"owned by uid {root_info.st_uid}, not the current user"
    if root_info.st_mode & 0o077:
        return f"mode {stat.S_IMODE(root_info.st_mode):04o} grants group/other access"
    for child_name in sorted(children):
        problem = describe(child_name, os.stat(child_name, dir_fd=dir_fd, follow_symlinks=False))
        if problem is not None:
            return problem
    if include_sessions and "sessions" in children:
        sessions_fd = os.open("sessions", os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW, dir_fd=dir_fd)
        try:
            for session_name in sorted(os.listdir(sessions_fd)):
                info = os.stat(session_name, dir_fd=sessions_fd, follow_symlinks=False)
                if stat.S_ISDIR(info.st_mode):
                    problem = describe(f"sessions/{session_name}", info)
                    if problem is not None:
                        return problem
        finally:
            os.close(sessions_fd)
    return None


def _validate_external_state_root_fd(root: Path, *, initialize: bool, preflight: bool) -> str | None:
    """POSIX external-root check and init repair anchored to one O_NOFOLLOW directory descriptor.

    Returns the remaining problem (``None`` when private). Raises for links or non-directories.
    """
    flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
    try:
        fd = os.open(root, flags)
    except FileNotFoundError:
        if not initialize:
            return None  # Nothing to protect yet; only init creates it (privately).
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(root, flags)
    except OSError as exc:
        raise ValueError(f"UNSAFE_STATE_DIR: {root} must be a real directory: {exc.strerror}") from exc
    try:
        entries = set(os.listdir(fd))
        children = _EXTERNAL_STATE_ENTRIES & entries
        for name in children:
            if not stat.S_ISDIR(os.stat(name, dir_fd=fd, follow_symlinks=False).st_mode):
                raise ValueError(f"UNSAFE_STATE_DIR: {root / name} must be a real directory")
        problem = _posix_tree_problem(fd, children, include_sessions=initialize or preflight)
        dedicated = entries <= _EXTERNAL_STATE_ENTRIES
        repairable = problem is not None and dedicated and os.fstat(fd).st_uid == os.geteuid()
        if repairable and initialize:
            harden_private_tree_at(fd)  # The very directory that was just validated.
            problem = _posix_tree_problem(fd, children, include_sessions=True)
        elif repairable and preflight:
            problem = None  # init repairs it right after this preflight.
        return problem
    except OSError as exc:
        raise ValueError(f"UNSAFE_STATE_DIR: cannot verify permissions of {root}: {exc}") from exc
    finally:
        os.close(fd)


def _validate_external_state_root(root: Path, *, initialize: bool, preflight: bool = False) -> None:
    """Privacy check for a state root outside any repository (XDG default or explicit override).

    Same policy as the repository state directory, on every platform: the root must be private to
    the current user (POSIX: owned, no group/other bits; Windows: owned, protected owner-only DACL
    for the user, SYSTEM and Administrators), and ``sessions``/``locks`` must be real, private
    directories. ``init`` creates a missing root with that
    DACL, and repairs an existing one only when it holds nothing but Roundtable's own entries and
    is owned by the user (or Administrators, after an elevated shell); anything else fails closed
    untouched. ``preflight`` tolerates a problem that the following ``init`` will repair.
    """
    if SUPPORTS_DIR_FD:
        problem = _validate_external_state_root_fd(root, initialize=initialize, preflight=preflight)
        if problem is None:
            return
        raise ValueError(
            f"UNSAFE_STATE_DIR: {root} is not private to the current user ({problem}). Run 'roundtable init' "
            "to repair a dedicated Roundtable state directory, or choose a private directory."
        )
    try:
        info = os.lstat(root)
    except FileNotFoundError:
        if initialize:
            root.mkdir(mode=0o700, parents=True, exist_ok=True)
            harden_private_dir(root)
            info = os.lstat(root)
        else:
            return  # Nothing to protect yet; only init creates it (privately).
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"UNSAFE_STATE_DIR: {root} must be a real directory")
    scan_sessions = initialize or preflight
    try:
        entries = set(os.listdir(root))
        dedicated = entries <= _EXTERNAL_STATE_ENTRIES
        for name in _EXTERNAL_STATE_ENTRIES & entries:
            child = os.lstat(root / name)
            if is_link_like(child) or not stat.S_ISDIR(child.st_mode):
                raise ValueError(f"UNSAFE_STATE_DIR: {root / name} must be a real directory")
        problem = _state_tree_problem(root, _EXTERNAL_STATE_ENTRIES & entries, include_sessions=scan_sessions)
        repairable = problem is not None and dedicated and owner_is_repairable(root)
        if repairable and initialize:
            harden_private_tree(root)
            problem = _state_tree_problem(root, _EXTERNAL_STATE_ENTRIES & entries, include_sessions=True)
        elif repairable and preflight:
            return  # init repairs the root and resets its children right after this preflight.
    except OSError as exc:
        raise ValueError(f"UNSAFE_STATE_DIR: cannot verify permissions of {root}: {exc}") from exc
    if problem is not None:
        raise ValueError(
            f"UNSAFE_STATE_DIR: {root} is not private to the current user ({problem}). Run 'roundtable init' "
            "to repair a dedicated Roundtable state directory, or choose a private directory."
        )


def _validate_repo_state_dir_by_path(
    local: Path, *, initialize: bool, require_initialized: bool, preflight: bool = False,
) -> bool:
    """Path-based variant of the repository state-directory checks for platforms without dir_fd (Windows).

    Windows has no POSIX owner/mode bits, so privacy is enforced through the owner SID and DACL
    (see ``platform_compat.private_dir_problem``): the root must be owned by the user with a
    protected owner-only DACL, and ``sessions``/``locks`` may only inherit from it. ``initialize``
    (``roundtable init``) repairs an inherited/permissive DACL on a directory the user owns; every
    other command fails closed. Reparse points (symlinks, junctions) are rejected at every level.
    """
    try:
        info = os.lstat(local)
    except FileNotFoundError as exc:
        if require_initialized:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: missing Roundtable state directory {local}") from exc
        return True
    if is_link_like(info) or not stat.S_ISDIR(info.st_mode):
        raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} must be a real directory")

    with directory_lock(local, shared=not initialize):
        entries = set(os.listdir(local))
        if ".git" in entries:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} must be owned by the user and dedicated to Roundtable")
        for name in ("sessions", "locks"):
            if name in entries:
                child = os.lstat(local / name)
                if is_link_like(child) or not stat.S_ISDIR(child.st_mode):
                    raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local / name} must be a real directory")
        ignore = local / ".gitignore"
        ignore_valid = False
        if ".gitignore" in entries:
            try:
                ignore_info = os.lstat(ignore)
                ignore_valid = not is_link_like(ignore_info) and stat.S_ISREG(ignore_info.st_mode)
                if ignore_valid:
                    with open(ignore, "rb") as handle:
                        ignore_valid = read_is_ignore_all(handle)
            except OSError:
                ignore_valid = False
        # Repair permissions only once the directory is confirmed to be Roundtable's own (valid
        # marker, or empty and about to be initialised); a rejected init never touches its ACL.
        dedicated = ignore_valid or (not entries and initialize)
        children = {"sessions", "locks"} & entries
        scan_sessions = initialize or preflight
        try:
            problem = _state_tree_problem(local, children, include_sessions=scan_sessions)
            repairable = problem is not None and dedicated and owner_is_repairable(local)
            if repairable and initialize:
                harden_private_tree(local)
                problem = _state_tree_problem(local, children, include_sessions=True)
            elif repairable and preflight:
                problem = None  # The init that follows repairs it.
        except OSError as exc:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: cannot verify permissions of {local}: {exc}") from exc
        if ".gitignore" in entries and not ignore_valid:
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} needs private permissions and a .gitignore containing only '*'")
        if ".gitignore" not in entries and (entries or require_initialized):
            raise ValueError(f"UNSAFE_REPO_STATE_DIR: {local} is missing its Roundtable .gitignore")
        if problem is not None:
            raise ValueError(
                f"UNSAFE_REPO_STATE_DIR: {local} is not private to the current user ({problem}). "
                "Run 'roundtable init' once to repair a directory you own, or use an external state directory."
            )
        if ".gitignore" not in entries and initialize:
            fd = os.open(ignore, os.O_WRONLY | os.O_CREAT | os.O_EXCL | O_BINARY, 0o600)
            with os.fdopen(fd, "wb") as handle:
                handle.write(b"*\n")
    return True


_ACTIVE_REPO_ROOT: contextvars.ContextVar[Path | None] = contextvars.ContextVar(
    "roundtable_active_repo_root",
    default=None,
)


@contextlib.contextmanager
def scoped_repo_root(repo_root: str | Path | None) -> Iterator[None]:
    """Bind a target repository root for default project-local state resolution."""
    if repo_root is None:
        yield
        return
    token = _ACTIVE_REPO_ROOT.set(Path(repo_root).expanduser().resolve())
    try:
        yield
    finally:
        _ACTIVE_REPO_ROOT.reset(token)


def get_external_fallback_state_root() -> tuple[Path, str]:
    """Return the global external fallback state root and its source label."""
    if xdg := os.environ.get("XDG_STATE_HOME"):
        return Path(xdg).expanduser() / "roundtable", "env"
    return Path.home() / ".local" / "state" / "roundtable", "default"


def resolve_default_state_root(repo_root: str | Path | None = None) -> tuple[Path, str, bool]:
    """Resolve the default state root: <repo>/.roundtable-tmp in Git repos, else XDG/home fallback."""
    from .git_ops import resolve_main_git_root

    candidate: Path | None
    if repo_root is not None:
        candidate = Path(repo_root).expanduser()
    elif active := _ACTIVE_REPO_ROOT.get():
        candidate = active
    else:
        try:
            candidate = Path(os.getcwd())
        except OSError:
            candidate = None

    if candidate is not None and candidate.exists():
        main_root = resolve_main_git_root(str(candidate))
        if main_root is not None:
            return main_root / REPO_STATE_DIRNAME, "default", True

    fallback, source = get_external_fallback_state_root()
    return fallback, source, False


def probe_state_root_writability(state_root: str | Path) -> dict[str, Any]:
    """Check whether state_root (or its nearest existing ancestor) is writable without mutating the tree."""
    path = Path(state_root).expanduser()
    parent = path
    while not parent.exists() and parent != parent.parent:
        parent = parent.parent
    try:
        with tempfile.TemporaryFile(dir=parent):
            pass
    except OSError as exc:
        return {
            "writable": False,
            "probe_dir": str(parent),
            "error": exc.strerror or str(exc),
        }
    return {
        "writable": True,
        "probe_dir": str(parent),
        "error": None,
    }


def validate_configured_state_root(
    repo_root: str | Path | None = None,
    *,
    initialize: bool = False,
    require_initialized: bool = False,
    preflight: bool = False,
) -> bool:
    effective_repo = repo_root if repo_root is not None else _ACTIVE_REPO_ROOT.get()
    explicit_env = bool(os.environ.get("ROUNDTABLE_STATE_DIR"))
    explicit_user = bool(_load_trusted_user_config_silent().get("storage.state_dir"))
    allow_project = explicit_env or (not explicit_user)
    return validate_state_root(
        get_configured_state_root(repo_root=effective_repo, resolve=False),
        effective_repo,
        initialize=initialize,
        require_initialized=require_initialized,
        allow_project_override=allow_project,
        preflight=preflight,
    )


def _contains_secret(text: str) -> bool:
    return any(pattern.search(text) for pattern, _ in SECRET_PATTERNS)


def _strip_toml_comment(line: str) -> str:
    """Strip an unquoted `# ...` comment from a single TOML line."""
    in_double = False
    in_single = False
    escaped = False
    for idx, ch in enumerate(line):
        if in_double:
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
            elif ch == "'":
                in_single = True
            elif ch == "#":
                return line[:idx]
    return line


def _parse_basic_string(raw: str, line_no: int) -> str:
    if raw.startswith('"""'):
        raise ValueError(f"Line {line_no}: multiline strings are not supported in roundtable config")
    if len(raw) < 2 or not raw.endswith('"'):
        raise ValueError(f"Line {line_no}: unterminated double-quoted string")
    inner = raw[1:-1]
    out: list[str] = []
    idx = 0
    while idx < len(inner):
        ch = inner[idx]
        if ch == "\\":
            idx += 1
            if idx >= len(inner):
                raise ValueError(f"Line {line_no}: trailing escape in string")
            esc = inner[idx]
            if esc == '"':
                out.append('"')
            elif esc == "\\":
                out.append("\\")
            elif esc == "n":
                out.append("\n")
            elif esc == "t":
                out.append("\t")
            elif esc == "r":
                out.append("\r")
            else:
                raise ValueError(f"Line {line_no}: unsupported escape sequence \\{esc}")
        elif ch == '"':
            raise ValueError(f"Line {line_no}: unescaped quote inside string")
        else:
            out.append(ch)
        idx += 1
    return "".join(out)


def _parse_literal_string(raw: str, line_no: int) -> str:
    if raw.startswith("'''"):
        raise ValueError(f"Line {line_no}: multiline strings are not supported in roundtable config")
    if len(raw) < 2 or not raw.endswith("'"):
        raise ValueError(f"Line {line_no}: unterminated single-quoted string")
    inner = raw[1:-1]
    if "'" in inner:
        raise ValueError(f"Line {line_no}: unescaped single quote inside literal string")
    return inner


def _split_array_items(inner: str, line_no: int) -> list[str]:
    items: list[str] = []
    buf: list[str] = []
    in_double = False
    in_single = False
    escaped = False
    for ch in inner:
        if in_double:
            buf.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_double = False
        elif in_single:
            buf.append(ch)
            if ch == "'":
                in_single = False
        else:
            if ch == '"':
                in_double = True
                buf.append(ch)
            elif ch == "'":
                in_single = True
                buf.append(ch)
            elif ch in "[]{}":
                raise ValueError(f"Line {line_no}: nested arrays and inline tables are not supported")
            elif ch == ",":
                token = "".join(buf).strip()
                if not token:
                    raise ValueError(f"Line {line_no}: empty array element")
                items.append(token)
                buf = []
            else:
                buf.append(ch)
    if in_double or in_single:
        raise ValueError(f"Line {line_no}: unterminated string inside array")
    tail = "".join(buf).strip()
    if tail:
        items.append(tail)
    return items


def _parse_toml_value(raw: str, line_no: int) -> Any:
    val = raw.strip()
    if not val:
        raise ValueError(f"Line {line_no}: missing value")
    if val.startswith("{") or val.endswith("}"):
        raise ValueError(f"Line {line_no}: inline tables are not supported")
    if val.startswith('"'):
        return _parse_basic_string(val, line_no)
    if val.startswith("'"):
        return _parse_literal_string(val, line_no)
    if val.startswith("["):
        if not val.endswith("]"):
            raise ValueError(f"Line {line_no}: multiline or unterminated arrays are not supported")
        inner = val[1:-1].strip()
        if not inner:
            return []
        result: list[str] = []
        for token in _split_array_items(inner, line_no):
            parsed = _parse_toml_value(token, line_no)
            if not isinstance(parsed, str):
                raise ValueError(f"Line {line_no}: arrays may contain strings only")
            result.append(parsed)
        return result
    if val == "true":
        return True
    if val == "false":
        return False
    if _DATE_LIKE_RE.match(val):
        raise ValueError(f"Line {line_no}: dates and timestamps are not supported")
    if _INT_RE.match(val):
        return int(val)
    if _FLOAT_RE.match(val):
        return float(val)
    raise ValueError(f"Line {line_no}: unsupported TOML value {val!r}")


def parse_toml_subset(text: str) -> dict[str, Any]:
    """Parse strict roundtable TOML subset into flat dotted keys (e.g. 'models.codex')."""
    flat: dict[str, Any] = {}
    seen_sections: set[str] = set()
    current_section: str | None = None

    for line_no, raw_line in enumerate(text.splitlines(), start=1):
        stripped = _strip_toml_comment(raw_line).strip()
        if not stripped:
            continue
        if stripped.startswith("[["):
            raise ValueError(f"Line {line_no}: array-of-tables syntax is not supported")
        if stripped.startswith("["):
            match = _SECTION_RE.match(stripped)
            if not match:
                raise ValueError(f"Line {line_no}: invalid section header {stripped!r}")
            section = match.group(1)
            if section in seen_sections:
                raise ValueError(f"Line {line_no}: duplicate section [{section}]")
            seen_sections.add(section)
            current_section = section
            continue

        if "=" not in stripped:
            raise ValueError(f"Line {line_no}: expected 'key = value' assignment")
        lhs, rhs = stripped.split("=", 1)
        key_name = lhs.strip()
        if not _KEY_RE.match(key_name):
            raise ValueError(f"Line {line_no}: invalid key name {key_name!r}")
        if current_section is None:
            raise ValueError(f"Line {line_no}: top-level keys outside a [section] are not supported ({key_name!r})")
        full_key = f"{current_section}.{key_name}"
        if full_key in flat:
            raise ValueError(f"Line {line_no}: duplicate key {full_key!r}")
        flat[full_key] = _parse_toml_value(rhs, line_no)

    return flat


def format_toml_value(value: Any) -> str:
    """Format a validated Python value into strict TOML syntax."""
    if isinstance(value, bool):
        return "true" if value else "false"
    if isinstance(value, int):
        return str(value)
    if isinstance(value, float):
        return repr(value)
    if isinstance(value, str):
        escaped = (
            value.replace("\\", "\\\\")
            .replace('"', '\\"')
            .replace("\n", "\\n")
            .replace("\t", "\\t")
            .replace("\r", "\\r")
        )
        return f'"{escaped}"'
    if isinstance(value, (list, tuple)):
        return "[" + ", ".join(format_toml_value(str(item)) for item in value) + "]"
    raise ValueError(f"Unsupported TOML value type: {type(value).__name__}")


def parse_cli_config_value(key: str, raw_value: str) -> Any:
    """Convert a string argument from `config set KEY VALUE` according to CONFIG_SCHEMA."""
    opt = SCHEMA_BY_KEY.get(key)
    if opt is None:
        raise ValueError(f"Unknown config key: {key!r}")
    if opt.value_type == "str":
        return raw_value
    if opt.value_type == "bool":
        lowered = raw_value.strip().lower()
        if lowered in ("true", "1", "yes"):
            return True
        if lowered in ("false", "0", "no"):
            return False
        raise ValueError(f"{key}: expected boolean (true or false), got {raw_value!r}")
    if opt.value_type == "int":
        if not _INT_RE.match(raw_value.strip()):
            raise ValueError(f"{key}: expected integer, got {raw_value!r}")
        return int(raw_value.strip())
    if opt.value_type == "float":
        try:
            num = float(raw_value.strip())
        except ValueError as exc:
            raise ValueError(f"{key}: expected number, got {raw_value!r}") from exc
        if not math.isfinite(num):
            raise ValueError(f"{key}: expected finite number, got {raw_value!r}")
        return num
    if opt.value_type == "str_list":
        stripped = raw_value.strip()
        if stripped.startswith("["):
            parsed = _parse_toml_value(stripped, 1)
            if not isinstance(parsed, list):
                raise ValueError(f"{key}: expected string array or comma-separated list")
            return parsed
        if key in _CLI_ENV_KEYS:
            return [raw_value]
        return [part.strip() for part in raw_value.split(",")]
    raise ValueError(f"Unsupported schema type for {key}: {opt.value_type}")


def _parse_cli_environment(key: str, assignments: list[str]) -> dict[str, str]:
    env: dict[str, str] = {}
    for assignment in assignments:
        name, separator, value = assignment.partition("=")
        if not separator or not _CLI_ENV_NAME.fullmatch(name) or "\0" in value:
            raise ValueError(f"{key}: expected NAME=value without NUL characters")
        upper_name = name.upper()
        if upper_name in _CLI_ENV_PROTECTED_NAMES or upper_name.startswith(_CLI_ENV_PROTECTED_PREFIXES):
            raise ValueError(f"{key}: protected environment variable {name}")
        if _CLI_SECRET_ENV_NAME.search(upper_name) or _contains_secret(assignment):
            raise ValueError(f"{key}: SECRET_VALUE_FORBIDDEN (credential-like environment assignment)")
        env_name = upper_name if IS_WINDOWS else name
        if env_name in env:
            raise ValueError(f"{key}: duplicate environment variable {name}")
        env[env_name] = value
    return env


def validate_config_entry(key: str, value: Any) -> Any:
    """Validate one config key/value pair against CONFIG_SCHEMA and security rules."""
    opt = SCHEMA_BY_KEY.get(key)
    if opt is None:
        raise ValueError(f"{key}: unknown configuration key")

    if value is None:
        if not opt.nullable:
            raise ValueError(f"{key}: value cannot be null")
        return None

    if opt.value_type == "bool":
        if not isinstance(value, bool):
            raise ValueError(f"{key}: expected boolean, got {type(value).__name__}")
        return value

    if opt.value_type == "int":
        if isinstance(value, bool) or not isinstance(value, int):
            raise ValueError(f"{key}: expected integer, got {type(value).__name__}")
        if opt.min_value is not None and value < opt.min_value:
            raise ValueError(f"{key}: must be >= {opt.min_value}, got {value}")
        if opt.max_value is not None and value > opt.max_value:
            raise ValueError(f"{key}: must be <= {opt.max_value}, got {value}")
        return value

    if opt.value_type == "float":
        if isinstance(value, bool) or not isinstance(value, (int, float)):
            raise ValueError(f"{key}: expected number, got {type(value).__name__}")
        num = float(value)
        if not math.isfinite(num) or (opt.min_value is not None and num < opt.min_value):
            raise ValueError(f"{key}: must be a finite number >= {opt.min_value}, got {value}")
        if opt.max_value is not None and num > opt.max_value:
            raise ValueError(f"{key}: must be <= {opt.max_value}, got {value}")
        return num

    if opt.value_type == "str":
        if not isinstance(value, str) or not value.strip():
            raise ValueError(f"{key}: expected non-empty string")
        cleaned = value.strip()
        if _contains_secret(cleaned):
            raise ValueError(f"{key}: SECRET_VALUE_FORBIDDEN (value matches a credential pattern)")
        if opt.choices is not None and cleaned not in opt.choices:
            raise ValueError(f"{key}: invalid value {cleaned!r}; expected one of {', '.join(opt.choices)}")
        if key.startswith("models."):
            return validate_model_name(key.split(".", 1)[1], cleaned)
        if key.startswith("effort."):
            return validate_effort_level(key.split(".", 1)[1], cleaned)
        if key == "export.dir":
            return validate_export_dir(cleaned)
        return cleaned

    if opt.value_type == "str_list":
        if not isinstance(value, list) or not all(isinstance(item, str) for item in value):
            raise ValueError(f"{key}: expected array of strings")
        if key in _CLI_ENV_KEYS:
            _parse_cli_environment(key, value)
            return value
        cleaned_list = [item.strip() for item in value]
        if not cleaned_list:
            raise ValueError(f"{key}: array cannot be empty")
        for item in cleaned_list:
            if _contains_secret(item):
                raise ValueError(f"{key}: SECRET_VALUE_FORBIDDEN (value matches a credential pattern)")
        if key == "defaults.participants":
            resolve_participants(None, ",".join(cleaned_list))
        for item in cleaned_list:
            if not item:
                raise ValueError(f"{key}: empty element is not allowed")
            if opt.choices is not None and item not in opt.choices:
                raise ValueError(f"{key}: invalid item {item!r}; expected one of {', '.join(opt.choices)}")
        return cleaned_list

    raise ValueError(f"{key}: unsupported type {opt.value_type}")


def unknown_config_key_warning(key: str, path: Path | str | None = None) -> str:
    """Warning text for a key this runtime does not know (ignored, never fatal).

    Key names and paths come from config files and are shown to hosts verbatim, so the whole
    message is redacted: a credential-shaped identifier never reaches init/config output.
    """
    where = f" in {path}" if path is not None else ""
    return redact_secrets(f"UNKNOWN_CONFIG_KEY: {key}{where} is not a known configuration key and was ignored")


def validate_config_dict(
    data: dict[str, Any],
    *,
    is_repo_config: bool = False,
    trust_repo_config: bool = False,
    warnings: list[str] | None = None,
    source_path: Path | str | None = None,
) -> tuple[dict[str, Any], list[str]]:
    """Validate all parsed entries and return (normalized_dict, error_messages).

    Unknown keys are ignored with a warning (appended to ``warnings`` when given) so removed or
    newer keys never break config loading. Policy, secret, type, and range violations stay errors.
    """
    normalized: dict[str, Any] = {}
    errors: list[str] = []

    for key, raw_val in data.items():
        opt = SCHEMA_BY_KEY.get(key)
        if opt is None:
            if warnings is not None:
                warnings.append(unknown_config_key_warning(key, source_path))
            continue
        if is_repo_config:
            if opt.repo_policy == "forbidden":
                target = "user config or env" if opt.env_var else "user config"
                errors.append(
                    f"{key}: forbidden in repository config ({REPO_CONFIG_FILENAME}); set in {target} instead"
                )
                continue
            if opt.repo_policy == "trusted_only" and not trust_repo_config:
                errors.append(
                    f"{key}: blocked in untrusted repository config (pass --trust-repo-config or set in user config)"
                )
                continue
        try:
            val = validate_config_entry(key, raw_val)
            if is_repo_config and opt.repo_policy == "manual_only" and val != "manual":
                raise ValueError(f"REPO_CONFIG_FORBIDDEN_VALUE: {key} can only be manual in repository config")
        except ValueError as exc:
            errors.append(str(exc))
            continue
        normalized[key] = val

    host = normalized.get("defaults.host")
    parts = normalized.get("defaults.participants")
    if parts is not None:
        try:
            resolve_participants(host, ",".join(parts))
        except ValueError as exc:
            errors.append(f"defaults.participants: {exc}")

    return normalized, errors


def load_config_file(
    path: Path,
    *,
    is_repo_config: bool = False,
    trust_repo_config: bool = False,
    warnings: list[str] | None = None,
) -> dict[str, Any]:
    """Read, parse, and validate one config file. Returns {} when missing."""
    if not path.exists():
        return {}
    if lstat_is_link_like(path):
        raise ValueError(f"CONFIG_SYMLINK_FORBIDDEN: config file must not be a symlink ({path})")
    if not path.is_file():
        raise ValueError(f"CONFIG_NOT_A_FILE: {path} is not a regular file")
    text = path.read_text(encoding="utf-8")
    parsed = parse_toml_subset(text)
    normalized, errors = validate_config_dict(
        parsed,
        is_repo_config=is_repo_config,
        trust_repo_config=trust_repo_config,
        warnings=warnings,
        source_path=path,
    )
    if errors:
        raise ValueError(f"Invalid config in {path}:\n" + "\n".join(f"  - {e}" for e in errors))
    return normalized


def _load_trusted_user_config_silent() -> dict[str, Any]:
    """Load user config for early resolvers (state_dir, cli binaries); raises on malformed user config."""
    path = get_user_config_path()
    if not path.exists():
        return {}
    return load_config_file(path, is_repo_config=False)


def get_configured_state_root(repo_root: str | Path | None = None, *, resolve: bool = True) -> Path:
    """Resolve state root: ROUNDTABLE_STATE_DIR > user config storage.state_dir > <repo>/.roundtable-tmp > XDG/home."""
    configured = os.environ.get("ROUNDTABLE_STATE_DIR") or _load_trusted_user_config_silent().get("storage.state_dir")
    if configured:
        path = Path(configured).expanduser()
    else:
        path, _, _ = resolve_default_state_root(repo_root)
    return path.resolve() if resolve else path


def get_configured_cli_setting(key: str) -> str | None:
    """Read a trusted user-only CLI setting (cli.<name>_bin, cli.codex_usage_scope, cli.codex_windows_sandbox)."""
    opt = SCHEMA_BY_KEY[key]
    if opt.env_var:
        env_val = os.environ.get(opt.env_var)
        if env_val:
            return env_val
    cfg = _load_trusted_user_config_silent()
    val = cfg.get(key)
    return str(val) if val is not None else None


def get_configured_cli_environment(participant: str) -> dict[str, str]:
    """Read the subprocess environment overrides for one CLI from trusted user config."""
    key = f"cli.{participant}_env"
    return _parse_cli_environment(key, _load_trusted_user_config_silent().get(key) or [])


def validate_recipe_name(recipe: str | None) -> str | None:
    """Validate an optional built-in workflow recipe name."""
    if recipe is None:
        return None
    if not isinstance(recipe, str) or recipe not in RECIPES:
        raise ValueError(f"Invalid recipe: {recipe!r}. Must be one of {RECIPES}")
    return recipe


def resolve_effective_config(
    *,
    repo_root: str | Path | None = None,
    cli_overrides: dict[str, Any] | None = None,
    recipe: str | None = None,
    trust_repo_config: bool = False,
    use_repo_config: bool = True,
) -> dict[str, Any]:
    """Resolve layered configuration with exact source attribution per key.

    Precedence: CLI flags > --recipe > env vars > repo .roundtable.toml (allowlisted) > user config > profile/defaults.
    """
    validated_recipe = validate_recipe_name(recipe)
    assert_safe_runtime_location(repo_root)
    user_path = get_user_config_path()
    config_warnings: list[str] = []
    user_cfg = (
        load_config_file(user_path, is_repo_config=False, warnings=config_warnings)
        if user_path.exists()
        else {}
    )
    if (
        user_cfg.get("approval.mode") == "auto" and repo_root is not None
        and user_path.resolve().is_relative_to(Path(repo_root).resolve())
    ):
        raise ValueError("REPO_CONFIG_FORBIDDEN_VALUE: repository files cannot enable auto through the user config path")

    repo_path = get_repo_config_path(repo_root) if (repo_root and use_repo_config) else None
    repo_cfg: dict[str, Any] = {}
    repo_skipped: list[dict[str, str]] = []
    if repo_path is not None and repo_path.exists():
        if lstat_is_link_like(repo_path):
            raise ValueError(f"CONFIG_SYMLINK_FORBIDDEN: repository config must not be a symlink ({repo_path})")
        if not repo_path.is_file():
            raise ValueError(f"CONFIG_NOT_A_FILE: {repo_path} is not a regular file")
        raw_repo = parse_toml_subset(repo_path.read_text(encoding="utf-8"))
        for key, raw_val in raw_repo.items():
            opt = SCHEMA_BY_KEY.get(key)
            if opt is None:
                config_warnings.append(unknown_config_key_warning(key, repo_path))
                continue
            if opt.repo_policy == "forbidden":
                raise ValueError(
                    f"REPO_CONFIG_FORBIDDEN_KEY: {key} is never allowed in {REPO_CONFIG_FILENAME}"
                )
            val = validate_config_entry(key, raw_val)
            if opt.repo_policy == "manual_only" and val != "manual":
                raise ValueError(f"REPO_CONFIG_FORBIDDEN_VALUE: {key} can only be manual in repository config")
            if opt.repo_policy == "trusted_only" and not trust_repo_config:
                repo_skipped.append({"key": key, "reason": "requires --trust-repo-config"})
                continue
            repo_cfg[key] = val

    values: dict[str, Any] = {opt.key: opt.default for opt in CONFIG_SCHEMA}
    sources: dict[str, str] = {opt.key: "default" for opt in CONFIG_SCHEMA}

    for key, val in user_cfg.items():
        values[key] = val
        sources[key] = "user"

    base_profile = str(values["defaults.profile"])
    base_profile_limits = dict(PROFILE_PRESETS[base_profile]["limits"])
    base_effective_limits: dict[str, int | None] = {
        k: values[f"limits.{k}"] if values[f"limits.{k}"] is not None else base_profile_limits[k]
        for k in DEFAULT_LIMITS
    }
    base_test_timeout = values["defaults.test_timeout"]
    base_token_caps: dict[str, int | None] = {
        cli: values[f"token_budgets.{cli}.max_tokens"] for cli in SUB_CLIS
    }

    repo_applied: list[str] = []
    for key, val in repo_cfg.items():
        opt = SCHEMA_BY_KEY[key]
        if opt.repo_policy == "lower_only" and not trust_repo_config:
            if key.startswith("limits."):
                lim_name = key.split(".", 1)[1]
                ceiling = base_effective_limits[lim_name]
                if ceiling is not None and (val is None or val > ceiling):
                    repo_skipped.append(
                        {
                            "key": key,
                            "reason": f"repo value ({val}) exceeds effective ceiling ({ceiling}); requires --trust-repo-config",
                        }
                    )
                    continue
            elif key == "defaults.test_timeout":
                if base_test_timeout is not None and (val is None or val > base_test_timeout):
                    repo_skipped.append(
                        {
                            "key": key,
                            "reason": f"repo value ({val}) exceeds effective ceiling ({base_test_timeout}); requires --trust-repo-config",
                        }
                    )
                    continue
            elif key.startswith("token_budgets.") and key.endswith(".max_tokens"):
                cli_name = key.split(".")[1]
                ceiling_tok = base_token_caps[cli_name]
                if ceiling_tok is not None and int(val) > ceiling_tok:
                    repo_skipped.append(
                        {
                            "key": key,
                            "reason": f"repo value ({val}) exceeds user token cap ({ceiling_tok}); requires --trust-repo-config",
                        }
                    )
                    continue
        values[key] = val
        sources[key] = "repo"
        repo_applied.append(key)

    for opt in CONFIG_SCHEMA:
        if opt.env_var:
            env_val = os.environ.get(opt.env_var)
            if env_val:
                values[opt.key] = validate_config_entry(opt.key, env_val)
                sources[opt.key] = "env"

    base_values = dict(values)
    base_sources = dict(sources)
    recipe_overrides: list[str] = []
    if validated_recipe is not None:
        for key, val in RECIPE_DEFINITIONS[validated_recipe]["overrides"].items():
            if key == "approval.mode":
                continue
            values[key] = validate_config_entry(key, val)
            sources[key] = "recipe"
            recipe_overrides.append(key)

    for key, val in (cli_overrides or {}).items():
        if val is None:
            continue
        values[key] = validate_config_entry(key, val)
        sources[key] = "flag"

    # A repository may require a human decision for work on that repository.
    if repo_cfg.get("approval.mode") == "manual":
        values["approval.mode"] = "manual"
        sources["approval.mode"] = "repo"

    resolved_profile = str(values["defaults.profile"])
    preset_limits = dict(PROFILE_PRESETS[resolved_profile]["limits"])
    effective_limits: dict[str, int | None] = {}
    limit_sources: dict[str, str] = {}
    for lim_name, preset_val in preset_limits.items():
        full_key = f"limits.{lim_name}"
        explicit_val = values[full_key]
        if explicit_val is not None:
            effective_limits[lim_name] = int(explicit_val)
            limit_sources[lim_name] = sources[full_key]
        else:
            ceiling = base_effective_limits[lim_name]
            if sources["defaults.profile"] == "repo" and not trust_repo_config and ceiling is not None and (
                preset_val is None or preset_val > ceiling
            ):
                effective_limits[lim_name] = ceiling
                limit_sources[lim_name] = "profile(clamped)"
            else:
                effective_limits[lim_name] = preset_val
                limit_sources[lim_name] = "profile"

    if values["storage.state_dir"] is not None:
        resolved_state_path = Path(str(values["storage.state_dir"])).expanduser().resolve()
        project_local_state = False
        if repo_root is not None:
            from .git_ops import resolve_main_git_root

            main_git = resolve_main_git_root(str(repo_root))
            project_local_state = bool(main_git and resolved_state_path == (main_git / REPO_STATE_DIRNAME).resolve())
    else:
        default_state_path, default_src, project_local_state = resolve_default_state_root(repo_root)
        resolved_state_path = default_state_path.resolve()
        sources["storage.state_dir"] = default_src
    resolved_state_dir = str(resolved_state_path)
    writability = probe_state_root_writability(resolved_state_path)
    state_dir_info = {
        "path": resolved_state_dir,
        "source": sources["storage.state_dir"],
        "project_local": project_local_state,
        "writable": writability["writable"],
        "error": writability["error"],
    }

    participant_models: dict[str, str] = {}
    participant_efforts: dict[str, str] = {}
    token_budgets: dict[str, dict[str, Any]] = {}
    for cli_name in SUB_CLIS:
        if values[f"models.{cli_name}"] is not None:
            participant_models[cli_name] = str(values[f"models.{cli_name}"])
        if values[f"effort.{cli_name}"] is not None:
            participant_efforts[cli_name] = str(values[f"effort.{cli_name}"])
        max_tok = values[f"token_budgets.{cli_name}.max_tokens"]
        if max_tok is not None:
            token_budgets[cli_name] = {
                "max_tokens": int(max_tok),
                "strict": bool(values[f"token_budgets.{cli_name}.strict"]),
            }

    return {
        "recipe": validated_recipe,
        "recipe_overrides": recipe_overrides,
        "values": values,
        "sources": sources,
        "base_values": base_values,
        "base_sources": base_sources,
        "effective_limits": effective_limits,
        "limit_sources": limit_sources,
        "resolved_state_dir": resolved_state_dir,
        "state_dir": state_dir_info,
        "participant_models": participant_models,
        "participant_efforts": participant_efforts,
        "token_budgets": token_budgets,
        "files": {
            "user": {"path": str(user_path), "exists": user_path.exists()},
            "repo": {
                "path": str(repo_path) if repo_path else None,
                "exists": bool(repo_path and repo_path.exists()),
                "trusted": trust_repo_config,
            },
        },
        "repo_applied": sorted(repo_applied),
        "repo_skipped": repo_skipped,
        "warnings": config_warnings,
    }


def render_config_template(scope: str = "user") -> str:
    """Generate the fully commented TOML template directly from CONFIG_SCHEMA.

    All options are commented out by default so an untouched file contributes zero overrides.
    """
    if scope not in ("user", "repo"):
        raise ValueError(f"Invalid template scope: {scope!r}; expected 'user' or 'repo'")

    lines: list[str] = [
        "# Roundtable Agents Configuration File",
        "#",
        f"# Scope: {'User global config (~/.config/roundtable/config.toml)' if scope == 'user' else 'Repository-local config (<repo>/.roundtable.toml)'}",
        "# Precedence: CLI flags > environment variables > repo .roundtable.toml > user config.toml > profile/defaults",
        f"# {SUPPORTED_SYNTAX_NOTE}",
        "#",
        "# Every option below is commented out by default so built-in defaults and profile presets apply.",
        "# Uncomment and edit any setting you want to configure explicitly, or use `roundtable config set <key> <value>`.",
        "# Never store API keys, tokens, or credentials in this file.",
        "",
    ]

    for section in SECTION_ORDER:
        opts = [opt for opt in CONFIG_SCHEMA if opt.section == section]
        if scope == "repo":
            opts = [opt for opt in opts if opt.repo_policy != "forbidden"]
        if not opts:
            continue
        lines.append(f"# {SECTION_HEADERS[section]}")
        lines.append(f"[{section}]")
        for opt in opts:
            meta_parts: list[str] = [f"type: {opt.value_type}"]
            if opt.choices:
                choices = ("manual",) if scope == "repo" and opt.repo_policy == "manual_only" else opt.choices
                meta_parts.append("allowed: " + " | ".join(choices))
            if opt.min_value is not None:
                meta_parts.append(f"min: {opt.min_value}")
            if opt.max_value is not None:
                meta_parts.append(f"max: {opt.max_value}")
            default_repr = "unset" if opt.default is None else format_toml_value(opt.default)
            meta_parts.append(f"default: {default_repr}")
            if opt.env_var:
                meta_parts.append(f"env: ${opt.env_var}")
            if scope == "repo":
                policy_note = {
                    "safe": "repo: auto-allowed",
                    "lower_only": "repo: may lower only (raising needs --trust-repo-config)",
                    "manual_only": "repo: may require manual approval",
                    "trusted_only": "repo: requires --trust-repo-config",
                }[opt.repo_policy]
                meta_parts.append(policy_note)
            lines.append(f"# {opt.description}")
            lines.append(f"# ({'; '.join(meta_parts)})")
            example_val = opt.example if opt.example is not None else opt.default
            lines.append(f"# {opt.name} = {format_toml_value(example_val)}")
            lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _atomic_write_config_file(path: Path, text: str, *, is_repo_config: bool) -> None:
    """Write a config file atomically without ever chmodding a repository root."""
    if lstat_is_link_like(path):
        raise ValueError(f"CONFIG_SYMLINK_FORBIDDEN: refusing to overwrite symlink {path}")
    if is_repo_config:
        if not path.parent.is_dir():
            raise FileNotFoundError(f"Repository directory does not exist: {path.parent}")
        file_mode = 0o644
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        try:
            os.chmod(path.parent, 0o700)
        except OSError:
            pass
        file_mode = 0o600

    fd, tmp_name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    try:
        os.chmod(tmp_name, file_mode)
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


def init_config_file(
    *,
    repo_root: str | Path | None = None,
    is_repo_config: bool = False,
    force: bool = False,
) -> dict[str, Any]:
    """Create a commented config file from CONFIG_SCHEMA."""
    if is_repo_config:
        if not repo_root:
            raise ValueError("--repo requires a target repository directory")
        target = get_repo_config_path(repo_root)
    else:
        target = get_user_config_path()

    if target.exists() and not force:
        raise FileExistsError(f"Config file already exists: {target} (pass --force to overwrite)")
    content = render_config_template("repo" if is_repo_config else "user")
    _atomic_write_config_file(target, content, is_repo_config=is_repo_config)
    return {
        "created": True,
        "scope": "repo" if is_repo_config else "user",
        "path": str(target),
    }


def _find_section_bounds(lines: list[str], section: str) -> tuple[int, int] | None:
    """Return (header_idx, end_idx_exclusive) for [section], or None if absent."""
    start: int | None = None
    for idx, line in enumerate(lines):
        stripped = _strip_toml_comment(line).strip()
        m = _SECTION_RE.match(stripped)
        if m:
            if start is not None:
                return start, idx
            if m.group(1) == section:
                start = idx
    if start is not None:
        return start, len(lines)
    return None


def set_config_value(
    *,
    key: str,
    raw_value: str,
    repo_root: str | Path | None = None,
    is_repo_config: bool = False,
) -> dict[str, Any]:
    """Validate and update one key in place while preserving comments and formatting."""
    opt = SCHEMA_BY_KEY.get(key)
    if opt is None:
        raise ValueError(f"Unknown configuration key: {key!r}")
    if is_repo_config:
        assert_safe_runtime_location(repo_root)
    if is_repo_config and opt.repo_policy == "forbidden":
        raise ValueError(
            f"REPO_CONFIG_FORBIDDEN_KEY: {key} cannot be set in {REPO_CONFIG_FILENAME}; use user config instead"
        )

    parsed_val = parse_cli_config_value(key, raw_value)
    validated_val = validate_config_entry(key, parsed_val)

    if is_repo_config:
        if not repo_root:
            raise ValueError("--repo requires a target repository directory")
        target = get_repo_config_path(repo_root)
    else:
        target = get_user_config_path()

    if target.exists():
        if lstat_is_link_like(target):
            raise ValueError(f"CONFIG_SYMLINK_FORBIDDEN: {target} is a symlink")
        existing_text = target.read_text(encoding="utf-8")
        parse_toml_subset(existing_text)
    else:
        existing_text = render_config_template("repo" if is_repo_config else "user")

    lines = existing_text.splitlines()
    formatted_line = f"{opt.name} = {format_toml_value(validated_val)}"
    bounds = _find_section_bounds(lines, opt.section)

    active_key_re = re.compile(rf"^(\s*){re.escape(opt.name)}\s*=")
    commented_key_re = re.compile(rf"^(\s*#\s*){re.escape(opt.name)}\s*=")

    if bounds is not None:
        start, end = bounds
        replaced = False
        for idx in range(start + 1, end):
            code = _strip_toml_comment(lines[idx]).strip()
            if code and active_key_re.match(code):
                lines[idx] = formatted_line
                replaced = True
                break
        if not replaced:
            for idx in range(start + 1, end):
                if commented_key_re.match(lines[idx]):
                    lines[idx] = formatted_line
                    replaced = True
                    break
        if not replaced:
            insert_at = end
            while insert_at > start + 1 and not lines[insert_at - 1].strip():
                insert_at -= 1
            lines.insert(insert_at, formatted_line)
    else:
        if lines and lines[-1].strip():
            lines.append("")
        lines.append(f"[{opt.section}]")
        lines.append(formatted_line)

    new_text = "\n".join(lines).rstrip() + "\n"
    reparsed = parse_toml_subset(new_text)
    set_warnings: list[str] = []
    _, errs = validate_config_dict(
        reparsed,
        is_repo_config=is_repo_config,
        trust_repo_config=True,
        warnings=set_warnings,
        source_path=target,
    )
    if errs:
        raise ValueError("Validation failed after edit:\n" + "\n".join(f"  - {e}" for e in errs))

    _atomic_write_config_file(target, new_text, is_repo_config=is_repo_config)
    return {
        "updated": True,
        "scope": "repo" if is_repo_config else "user",
        "path": str(target),
        "key": key,
        "value": redact_secrets_deep(validated_val),
        "warnings": set_warnings,
    }


def unset_config_value(
    *,
    key: str,
    repo_root: str | Path | None = None,
    is_repo_config: bool = False,
) -> dict[str, Any]:
    """Comment out an explicit key in place while preserving surrounding documentation comments."""
    opt = SCHEMA_BY_KEY.get(key)
    if opt is None:
        raise ValueError(f"Unknown configuration key: {key!r}")

    target = get_repo_config_path(repo_root) if (is_repo_config and repo_root) else get_user_config_path()
    if not target.exists():
        return {"unset": False, "path": str(target), "key": key, "reason": "config file does not exist"}
    if lstat_is_link_like(target):
        raise ValueError(f"CONFIG_SYMLINK_FORBIDDEN: {target} is a symlink")

    existing_text = target.read_text(encoding="utf-8")
    parse_toml_subset(existing_text)
    lines = existing_text.splitlines()
    bounds = _find_section_bounds(lines, opt.section)
    active_key_re = re.compile(rf"^(\s*){re.escape(opt.name)}\s*=")

    changed = False
    if bounds is not None:
        start, end = bounds
        for idx in range(start + 1, end):
            code = _strip_toml_comment(lines[idx]).strip()
            if code and active_key_re.match(code):
                lines[idx] = f"# {lines[idx].strip()}"
                changed = True
                break

    if changed:
        new_text = "\n".join(lines).rstrip() + "\n"
        _atomic_write_config_file(target, new_text, is_repo_config=is_repo_config)

    return {
        "unset": changed,
        "scope": "repo" if is_repo_config else "user",
        "path": str(target),
        "key": key,
    }


def validate_config_files(
    *,
    repo_root: str | Path | None = None,
    file_path: str | Path | None = None,
    trust_repo_config: bool = False,
) -> dict[str, Any]:
    """Validate explicit file or default user (+ optional repo) config files."""
    checked: list[dict[str, Any]] = []
    all_errors: list[str] = []
    all_warnings: list[str] = []

    def _check_one(path: Path, is_repo: bool) -> None:
        if not path.exists():
            checked.append({"path": str(path), "exists": False, "ok": True, "errors": [], "warnings": []})
            return
        errs: list[str] = []
        warns: list[str] = []
        if lstat_is_link_like(path):
            errs.append(f"{path}: symlink config files are forbidden")
        elif not path.is_file():
            errs.append(f"{path}: not a regular file")
        else:
            try:
                parsed = parse_toml_subset(path.read_text(encoding="utf-8"))
                _, val_errs = validate_config_dict(
                    parsed,
                    is_repo_config=is_repo,
                    trust_repo_config=trust_repo_config,
                    warnings=warns,
                    source_path=path,
                )
                errs.extend(val_errs)
                if not is_repo and repo_root and parsed.get("storage.state_dir"):
                    try:
                        validate_state_root(parsed["storage.state_dir"], repo_root)
                    except ValueError as exc:
                        errs.append(f"storage.state_dir: {exc}")
            except Exception as exc:
                errs.append(str(exc))
        checked.append(
            {"path": str(path), "exists": True, "ok": len(errs) == 0, "errors": errs, "warnings": warns}
        )
        all_errors.extend(errs)
        all_warnings.extend(warns)

    if file_path is not None:
        target = Path(file_path).expanduser()
        is_repo = target.name == REPO_CONFIG_FILENAME
        _check_one(target, is_repo)
    else:
        _check_one(get_user_config_path(), False)
        if repo_root is not None:
            _check_one(get_repo_config_path(repo_root), True)

    return {
        "ok": len(all_errors) == 0,
        "checked": checked,
        "errors": all_errors,
        "warnings": all_warnings,
    }


def format_effective_config_table(
    resolved: dict[str, Any],
    *,
    show_sources: bool = False,
    keys: tuple[str, ...] | None = None,
) -> str:
    """Render effective configuration cleanly with optional source labels and secret redaction."""
    lines: list[str] = []
    files = resolved["files"]
    user_info = files["user"]
    repo_info = files["repo"]
    lines.append(f"User config : {user_info['path']} ({'loaded' if user_info['exists'] else 'not found'})")
    if repo_info["path"]:
        trust_note = ", trusted" if repo_info["trusted"] else ""
        status = f"loaded{trust_note}" if repo_info["exists"] else "not found"
        lines.append(f"Repo config : {repo_info['path']} ({status})")
    lines.append(f"State dir   : {resolved['resolved_state_dir']}")
    if resolved.get("recipe"):
        lines.append(f"Recipe      : {resolved['recipe']}")
    lines.append("")

    values = resolved["values"]
    sources = resolved["sources"]
    eff_limits = resolved["effective_limits"]
    lim_sources = resolved["limit_sources"]

    selected_keys = SCHEMA_BY_KEY if keys is None else keys
    for key in selected_keys:
        if key == "storage.state_dir":
            val = resolved["resolved_state_dir"]
            src = sources[key]
        elif key.startswith("limits."):
            lim_name = key.split(".", 1)[1]
            val = eff_limits[lim_name]
            src = lim_sources[lim_name]
        else:
            val = values[key]
            src = sources[key]
        rendered_val = "(unset)" if val is None else redact_secrets(format_toml_value(val))
        if show_sources:
            lines.append(f"{key:<34} = {rendered_val:<28} [{src}]")
        else:
            lines.append(f"{key:<34} = {rendered_val}")

    if resolved.get("repo_skipped"):
        lines.append("")
        lines.append("Skipped repo config keys (pass --trust-repo-config to opt in):")
        for item in resolved["repo_skipped"]:
            lines.append(f"  - {item['key']}: {item['reason']}")

    return "\n".join(lines)
