"""OpenAI Codex CLI adapter."""

from __future__ import annotations

import json
import os
import re
from typing import Any, Iterator

from .base import (
    AdapterCapabilities,
    AgentAdapter,
    CommandContext,
    ParseContext,
    RawActivityEvent,
    extract_json_object,
    split_lines,
)

CODEX_EFFORT_LEVELS: tuple[str, ...] = ("none", "minimal", "low", "medium", "high", "xhigh")

_CODEX_VERSION_RE = re.compile(r"codex-cli\s+(\d+)\.(\d+)\.(\d+)")

# Native Windows: without a sandbox backend, `codex exec` rejects every shell command with
# "blocked by policy", so a participant cannot read the repository. Roundtable never picks a
# backend on its own (Codex may load one from config sources Roundtable cannot see); the user
# opts in with `cli.codex_windows_sandbox`, and a blocked call produces a warning.
CODEX_WINDOWS_SANDBOX_CHOICES: tuple[str, ...] = ("unelevated", "elevated")

# Codex's own tool-router log line for a command refused before it starts. Codex writes it to
# stderr; model text never goes there under `--json`. Observed verbatim in codex-cli 0.172.0 and
# 0.173.0 (tests/fixtures/codex_windows_blocked_0173):
#   <ts> ERROR codex_core::tools::router: error=exec_command failed: CreateProcess { message:
#   "Rejected(\"`<command>` rejected: blocked by policy\")" }
# The pattern requires that prefix and anchors the refusal reason at the end of the line, so a
# command or file name that merely contains the phrase, with another failure reason, never matches.
_CODEX_POLICY_REJECTION_RE = re.compile(
    r"\bERROR codex_core::tools::router: error=exec_command failed: CreateProcess \{ message: "
    r'"Rejected\(\\"`.*` rejected: blocked by policy\\"\)" \}\s*$'
)


def codex_commands_blocked_without_sandbox(stdout: str, stderr: str) -> bool:
    """Best-effort hint: Codex logged a policy refusal and no shell command started at all.

    A refusal alone is not enough, because a policy can refuse one command while others run.
    A refused command emits no ``command_execution`` event (observed in 0.172.0 and 0.173.0), so
    any such event, started or completed and with or without an exit code, proves that commands
    can launch, and the hint is suppressed.
    """
    if not any(_CODEX_POLICY_REJECTION_RE.search(line) for line in split_lines(stderr)):
        return False
    for line in split_lines(stdout):
        line = line.strip()
        if not line.startswith("{") or '"command_execution"' not in line:
            continue
        try:
            event = json.loads(line)
        except (ValueError, RecursionError):
            continue
        item = event.get("item") if isinstance(event, dict) else None
        if isinstance(item, dict) and item.get("type") == "command_execution":
            return False
    return True


class CodexAdapter(AgentAdapter):
    """Built-in adapter for the official Codex CLI (``codex``)."""

    id = "codex"
    label = "Codex"
    display_name = "Codex"
    default_binary = "codex"
    effort_levels = CODEX_EFFORT_LEVELS

    schema_delivery = "file"
    needs_last_message_file = True
    input_includes_cache = True

    host_env_names = frozenset({"CODEX_THREAD_ID"})
    host_env_prefixes = ("CODEX_SANDBOX",)
    global_skill_subpath = (".agents", "skills", "roundtable")
    local_skill_subpath = (".agents", "skills", "roundtable")

    auth_error_markers = ("please run `codex login`",)
    synthetic_parse_errors = frozenset()

    capabilities = AdapterCapabilities(
        enforces_readonly_sandbox=True,
        supports_structured_output=True,
        supports_resume=True,
        can_be_host=True,
        supports_usage_scope_override=True,
    )

    model_description = (
        "Explicit Codex sub-CLI model passed via `codex exec -m <model>`. "
        "Unset uses Codex CLI's own default."
    )
    model_example = "gpt-5.4"
    effort_description = (
        "Codex reasoning effort passed via `-c model_reasoning_effort=<level>` "
        "(none, minimal, low, medium, high, or xhigh). Unset uses the profile/turn default tier, "
        "then the Codex CLI default."
    )
    effort_example = "medium"
    token_budget_max_description = "Optional cumulative reported token cap for Codex sub-CLI calls."
    token_budget_strict_description = (
        "When true, block the next Codex call if a previous call returned unmeasured token usage."
    )
    bin_description = (
        "Optional path or binary name for the Codex CLI (trusted user config or env only)."
    )
    bin_env_var = "ROUNDTABLE_CODEX_BIN"
    env_description = "Environment assignments (NAME=value) for Codex subprocesses."
    env_example = ("CODEX_HOME=/path/to/codex-home",)

    usage_scope_config_key = "cli.codex_usage_scope"
    usage_scope_config_name = "codex_usage_scope"
    usage_scope_description = (
        "Override Codex token usage scope detection (per_call or session_cumulative). "
        "Unset auto-detects from the Codex CLI version."
    )
    usage_scope_env_var = "ROUNDTABLE_CODEX_USAGE_SCOPE"
    usage_scope_cache_env_key = "CODEX_HOME"

    windows_sandbox_config_key = "cli.codex_windows_sandbox"
    windows_sandbox_config_name = "codex_windows_sandbox"
    windows_sandbox_env_var = "ROUNDTABLE_CODEX_WINDOWS_SANDBOX"
    windows_sandbox_choices = CODEX_WINDOWS_SANDBOX_CHOICES
    windows_sandbox_description = (
        "Native Windows only: Codex sandbox backend passed as `-c windows.sandbox=<value>` "
        "(unelevated or elevated). Unset passes nothing, so Codex uses its own config. Without "
        "any backend, Codex rejects every shell command and cannot read the repository."
    )

    def build_command(self, ctx: CommandContext) -> list[str]:
        sandbox = "read-only" if ctx.mode == "read-only" else "workspace-write"
        cmd: list[str] = [ctx.binary, "exec", "-s", sandbox, "-C", ctx.repo_root]
        if ctx.effort:
            # Strict single-key allowlist: never allow generic `-c` passthrough.
            cmd.extend(["-c", f"model_reasoning_effort={ctx.effort}"])
        if ctx.windows_sandbox in CODEX_WINDOWS_SANDBOX_CHOICES:
            cmd.extend(["-c", f"windows.sandbox={ctx.windows_sandbox}"])
        if ctx.native_session_id:
            cmd.append("resume")
        cmd.extend(["--json", "--output-schema", str(ctx.schema_path)])
        if ctx.last_message_path is not None:
            cmd.extend(["-o", str(ctx.last_message_path)])
        if ctx.model:
            cmd.extend(["-m", ctx.model])
        if ctx.native_session_id:
            cmd.append(ctx.native_session_id)
        # `-` tells codex exec / codex exec resume to read prompt from stdin
        cmd.append("-")
        return cmd

    def parse_activity(self, event: dict[str, Any]) -> Iterator[RawActivityEvent]:
        event_type = event.get("type")
        if event_type not in ("item.started", "item.completed"):
            return
        item = event.get("item")
        if not isinstance(item, dict):
            return
        tool = item.get("type")
        if tool not in ("command_execution", "file_change", "mcp_tool_call", "web_search"):
            return
        paths = item.get("changes") if tool == "file_change" else None
        paths = paths if isinstance(paths, list) else []
        candidates = tuple(row.get("path") for row in paths[:20] if isinstance(row, dict))
        summary = "started" if event_type == "item.started" else "completed"
        if item.get("status") == "failed":
            summary = "failed"
        yield RawActivityEvent(tool=tool, summary=summary, raw_paths=candidates)

    def commands_blocked_without_sandbox(self, stdout: str, stderr: str) -> bool:
        return codex_commands_blocked_without_sandbox(stdout, stderr)

    def version_probe_argv(self, binary: str, *, is_windows: bool = False) -> list[str] | None:
        base = os.path.basename(binary)
        if is_windows:
            stem, ext = os.path.splitext(base)
            base = stem if ext.lower() in (".exe", ".cmd", ".bat", ".com") else base
        if base != "codex":
            return None
        return [binary, "--version"]

    def usage_scope_from_version(self, returncode: int, stdout: bytes, stderr: bytes) -> str:
        if returncode != 0:
            return "per_call"
        ver_out = (stdout + b"\n" + stderr).decode("utf-8", errors="replace").lower()
        m = _CODEX_VERSION_RE.search(ver_out)
        if m:
            ver_tuple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            # Verified empirically on codex-cli 0.172.0: turn.completed.usage is session-cumulative on resume
            if ver_tuple >= (0, 170, 0):
                return "session_cumulative"
        return "per_call"

    def parse_usage(
        self,
        raw: Any,
        *,
        default_scope: str = "per_call",
    ) -> dict[str, Any] | None:
        """Extract Codex usage from JSONL events without double-counting cached or cumulative values."""
        if not isinstance(raw, list):
            return None
        if default_scope not in ("per_call", "session_cumulative"):
            default_scope = "per_call"

        explicit_per_call = {
            "input_tokens": 0,
            "cached_input_tokens": 0,
            "output_tokens": 0,
            "reasoning_tokens": 0,
        }
        found_explicit_per_call = False
        unscoped_events: list[dict[str, int]] = []
        cumulative_usage: dict[str, int] | None = None

        for ev in raw:
            if not isinstance(ev, dict):
                continue
            ev_type = ev.get("type", "")
            u = ev.get("usage")
            if not isinstance(u, dict) or not any(key in u for key in (
                "input_tokens", "cached_input_tokens", "output_tokens", "reasoning_output_tokens", "reasoning_tokens",
            )):
                continue
            scope = ev.get("usage_scope") or u.get("scope")
            try:
                row = {
                    "input_tokens": int(u.get("input_tokens", 0) or 0),
                    "cached_input_tokens": int(u.get("cached_input_tokens", 0) or 0),
                    "output_tokens": int(u.get("output_tokens", 0) or 0),
                    "reasoning_tokens": int(
                        u.get("reasoning_output_tokens", u.get("reasoning_tokens", 0)) or 0
                    ),
                }
            except (TypeError, ValueError, OverflowError):
                continue
            if scope == "session_cumulative" or ev_type == "session.usage":
                cumulative_usage = row
                continue
            if scope == "per_call":
                found_explicit_per_call = True
                for k in explicit_per_call:
                    explicit_per_call[k] += row[k]
                continue
            if ev_type in ("turn.completed", "response.completed", "usage") or "input_tokens" in u:
                unscoped_events.append(row)

        if cumulative_usage is not None:
            return {
                "scope": "session_cumulative",
                "input_includes_cache": True,
                **cumulative_usage,
                "cache_creation_input_tokens": 0,
            }
        if found_explicit_per_call:
            return {
                "scope": "per_call",
                "input_includes_cache": True,
                **explicit_per_call,
                "cache_creation_input_tokens": 0,
            }
        if unscoped_events:
            if default_scope == "session_cumulative":
                return {
                    "scope": "session_cumulative",
                    "input_includes_cache": True,
                    **unscoped_events[-1],
                    "cache_creation_input_tokens": 0,
                }
            summed = {
                k: sum(r[k] for r in unscoped_events)
                for k in ("input_tokens", "cached_input_tokens", "output_tokens", "reasoning_tokens")
            }
            return {
                "scope": "per_call",
                "input_includes_cache": True,
                **summed,
                "cache_creation_input_tokens": 0,
            }
        return None

    def parse_output(self, stdout: str, ctx: ParseContext) -> dict[str, Any]:
        events: list[dict[str, Any]] = []
        thread_id: str | None = None
        last_agent_text: str | None = None
        error_messages: list[str] = []

        for raw in split_lines(stdout):
            line = raw.strip()
            if not line:
                continue
            try:
                ev = json.loads(line)
            except (ValueError, RecursionError):
                continue
            if not isinstance(ev, dict):
                continue
            events.append(ev)
            ev_type = ev.get("type", "")
            if ev_type == "thread.started" and isinstance(ev.get("thread_id"), str):
                thread_id = ev["thread_id"]
            elif ctx.metadata_only:
                continue
            elif ev_type == "item.completed":
                item = ev.get("item") or {}
                if isinstance(item, dict) and item.get("type") in (
                    "agent_message",
                    "message",
                    "assistant_message",
                ):
                    txt = item.get("text")
                    if isinstance(txt, str) and txt.strip():
                        last_agent_text = txt
            elif ev_type in ("error", "turn.failed"):
                err = ev.get("message") or (ev.get("error") or {}).get("message") or json.dumps(ev)
                error_messages.append(str(err))

        if ctx.last_message_text:
            file_txt = ctx.last_message_text.strip()
            if file_txt:
                last_agent_text = file_txt

        usage = self.parse_usage(events, default_scope=ctx.default_usage_scope)
        if ctx.metadata_only:
            return {"native_session_id": thread_id, "usage": usage}
        speech_act = extract_json_object(last_agent_text or "")
        return {
            "native_session_id": thread_id,
            "speech_act": speech_act,
            "raw_text": last_agent_text,
            "usage": usage,
            "error_messages": error_messages,
            "event_count": len(events),
        }
