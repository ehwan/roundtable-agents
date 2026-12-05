"""Abstract base class and normalized value types for built-in Roundtable CLI adapters.

Adapters are pure leaf modules: they must import only the Python standard library
and sibling modules inside ``roundtable_rt.adapters``. Subprocess execution,
filesystem I/O, temp-file lifecycle, caching, binary safety validation, and secret
redaction stay in ``cli_runner``.
"""

from __future__ import annotations

import json
from abc import ABC, abstractmethod
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Iterator, Literal


@dataclass(frozen=True)
class AdapterCapabilities:
    """Declarative capabilities of a Roundtable CLI adapter."""

    enforces_readonly_sandbox: bool = False
    supports_structured_output: bool = False
    supports_resume: bool = True
    can_be_host: bool = True
    supports_usage_scope_override: bool = False


@dataclass(frozen=True)
class CommandContext:
    """Normalized invocation inputs passed from ``cli_runner`` to an adapter."""

    binary: str
    repo_root: str
    mode: str  # "read-only" | "write"
    native_session_id: str | None = None
    schema_path: Path | None = None
    schema_text: str | None = None
    last_message_path: Path | None = None
    model: str | None = None
    effort: str | None = None
    # Native Windows only: sandbox backend the user chose for this CLI, or None to pass nothing.
    windows_sandbox: str | None = None


@dataclass(frozen=True)
class ParseContext:
    """Normalized post-run inputs passed from ``cli_runner`` to an adapter."""

    last_message_text: str | None = None
    default_usage_scope: str = "per_call"
    metadata_only: bool = False


@dataclass(frozen=True)
class RawActivityEvent:
    """Unnormalized display-only activity event emitted by an adapter.

    ``cli_runner`` normalizes ``raw_paths`` against ``repo_root`` and applies
    secret redaction before publishing live status events.
    """

    tool: str
    summary: str
    raw_paths: tuple[Any, ...] = ()


def split_lines(text: str) -> list[str]:
    """Split CLI JSONL or log text into physical lines on ``\n`` only (``\r`` is left for callers to strip).

    ``str.splitlines`` also breaks on U+2028, U+2029, U+0085, and ASCII separators, which JSON
    allows raw inside strings and which Rust and Node CLIs emit unescaped, so it would cut one
    valid JSONL record into undecodable fragments.
    """
    return text.split("\n")


def extract_json_object(text: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw model output (tolerating an optional fenced block)."""
    s = text.strip()
    if not s:
        return None
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    if s.startswith("```"):
        lines = split_lines(s)
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            inner = "\n".join(lines[1:-1]).strip()
            try:
                parsed = json.loads(inner)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return None


class AgentAdapter(ABC):
    """Unified pure-function contract wrapping CLI-specific Roundtable protocols."""

    # Identity & display metadata
    id: str = ""
    label: str = ""
    display_name: str = ""
    default_binary: str = ""
    effort_levels: tuple[str, ...] = ()

    # Runner protocol declarations (side effects remain in cli_runner)
    schema_delivery: Literal["file", "inline"] = "file"
    needs_last_message_file: bool = False
    input_includes_cache: bool = False

    # Host environment isolation & thin-skill installation paths
    host_env_names: frozenset[str] = frozenset()
    host_env_prefixes: tuple[str, ...] = ()
    global_skill_subpath: tuple[str, ...] | None = None
    local_skill_subpath: tuple[str, ...] | None = None

    # Diagnostic hints
    auth_error_markers: tuple[str, ...] = ()
    synthetic_parse_errors: frozenset[str] = frozenset()

    # Capabilities
    capabilities: AdapterCapabilities = AdapterCapabilities()

    # Config schema metadata
    model_description: str = ""
    model_example: str = ""
    effort_description: str = ""
    effort_example: str = ""
    token_budget_max_description: str = ""
    token_budget_strict_description: str = ""
    bin_description: str = ""
    bin_env_var: str = ""
    env_description: str = ""
    env_example: tuple[str, ...] = ()

    # Optional usage-scope override / version-probe metadata
    usage_scope_config_key: str | None = None
    usage_scope_config_name: str | None = None
    usage_scope_description: str | None = None
    usage_scope_env_var: str | None = None
    usage_scope_cache_env_key: str | None = None

    # Optional user-selected native Windows sandbox backend (opt-in; never auto-selected)
    windows_sandbox_config_key: str | None = None
    windows_sandbox_config_name: str | None = None
    windows_sandbox_env_var: str | None = None
    windows_sandbox_choices: tuple[str, ...] = ()
    windows_sandbox_description: str | None = None

    @abstractmethod
    def build_command(self, ctx: CommandContext) -> list[str]:
        """Build verified non-interactive argv for read-only or write mode."""

    def encode_stdin(self, prompt_text: str) -> bytes:
        """Encode the prompt string for the subprocess stdin stream."""
        return prompt_text.encode("utf-8")

    @abstractmethod
    def parse_activity(self, event: dict[str, Any]) -> Iterator[RawActivityEvent]:
        """Yield display-only raw activity events from one parsed stdout JSON event."""

    @abstractmethod
    def parse_output(self, stdout: str, ctx: ParseContext) -> dict[str, Any]:
        """Normalize CLI stdout into session ID, speech act dict, usage, and errors."""

    @abstractmethod
    def parse_usage(
        self,
        raw: Any,
        *,
        default_scope: str = "per_call",
    ) -> dict[str, Any] | None:
        """Normalize provider token usage payload without double-counting."""

    def version_probe_argv(self, binary: str, *, is_windows: bool = False) -> list[str] | None:
        """Return argv to probe CLI version for usage-scope detection, or None if not needed."""
        return None

    def usage_scope_from_version(self, returncode: int, stdout: bytes, stderr: bytes) -> str:
        """Derive default usage scope from a version probe's exit code and output."""
        return "per_call"

    def commands_blocked_without_sandbox(self, stdout: str, stderr: str) -> bool:
        """Return True when the CLI's own logs show every shell command refused by policy.

        Used only on native Windows while no sandbox backend is selected, to explain a
        participant that could not read the repository. Must not match model-authored text.
        """
        return False
