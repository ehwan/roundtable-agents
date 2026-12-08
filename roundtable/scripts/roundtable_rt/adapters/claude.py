"""Anthropic Claude Code CLI adapter."""

from __future__ import annotations

import json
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

CLAUDE_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")


class ClaudeAdapter(AgentAdapter):
    """Built-in adapter for the official Claude Code CLI (``claude``)."""

    id = "claude"
    label = "Claude"
    display_name = "Claude Code"
    default_binary = "claude"
    effort_levels = CLAUDE_EFFORT_LEVELS

    schema_delivery = "inline"
    needs_last_message_file = False
    input_includes_cache = False

    host_env_names = frozenset({"CLAUDECODE", "CLAUDE_CODE_ENTRYPOINT"})
    host_env_prefixes = ()
    global_skill_subpath = (".claude", "skills", "roundtable")
    local_skill_subpath = (".claude", "skills", "roundtable")

    auth_error_markers = ("please run `claude login`",)
    synthetic_parse_errors = frozenset({"Invalid JSON output from Claude CLI"})

    capabilities = AdapterCapabilities(
        enforces_readonly_sandbox=True,
        supports_structured_output=True,
        supports_resume=True,
        can_be_host=True,
        supports_usage_scope_override=False,
    )

    model_description = (
        "Explicit Claude Code sub-CLI model passed via `claude --model <model>`. "
        "Unset uses Claude Code's own default."
    )
    model_example = "claude-sonnet-4-6"
    effort_description = (
        "Claude Code thinking effort passed via `--effort <level>` "
        "(low, medium, high, xhigh, or max). Unset uses the profile/turn default tier, "
        "then the Claude Code default."
    )
    effort_example = "high"
    token_budget_max_description = "Optional cumulative reported token cap for Claude Code sub-CLI calls."
    token_budget_strict_description = (
        "When true, block the next Claude call if a previous call returned unmeasured token usage."
    )
    bin_description = (
        "Optional path or binary name for the Claude Code CLI (trusted user config or env only)."
    )
    bin_env_var = "ROUNDTABLE_CLAUDE_BIN"
    env_description = "Environment assignments (NAME=value) for Claude Code subprocesses."
    env_example = ("CLAUDE_CONFIG_DIR=/path/to/claude-config",)

    def build_command(self, ctx: CommandContext) -> list[str]:
        if ctx.schema_text is None:
            raise ValueError("ClaudeAdapter requires inline schema_text")
        schema_compact = json.dumps(json.loads(ctx.schema_text), separators=(",", ":"))
        cmd = [
            ctx.binary,
            "-p",
            "--output-format",
            "stream-json",
            "--verbose",
            "--json-schema",
            schema_compact,
            "--permission-prompts",
            "none",
            "--strict-mcp-config",
            "--disable-slash-commands",
            # Load only trusted user settings (OAuth stays intact); repository project/local settings
            # cannot add hooks, permissions, or ambient context. Never --bare: it disables OAuth.
            "--setting-sources",
            "user",
            "--no-chrome",
        ]
        if ctx.mode == "read-only":
            cmd.extend(
                [
                    "--restricted",
                    "--tools",
                    "Read,Glob,Grep",
                    "--disallowedTools",
                    "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent",
                    "--permission-mode",
                    "plan",
                ]
            )
        else:
            cmd.extend(
                [
                    "--tools",
                    "Read,Glob,Grep,Edit,Write,Bash",
                    "--disallowedTools",
                    "Agent,WebFetch,WebSearch",
                    "--permission-mode",
                    "acceptEdits",
                ]
            )
        if ctx.model:
            cmd.extend(["--model", ctx.model])
        if ctx.effort:
            cmd.extend(["--effort", ctx.effort])
        if ctx.native_session_id:
            cmd.extend(["--resume", ctx.native_session_id])
        return cmd

    def parse_activity(self, event: dict[str, Any]) -> Iterator[RawActivityEvent]:
        if event.get("type") != "assistant" or not isinstance(event.get("message"), dict):
            return
        blocks = event["message"].get("content")
        if not isinstance(blocks, list):
            return
        for block in blocks:
            if not isinstance(block, dict) or block.get("type") != "tool_use":
                continue
            tool = block.get("name")
            inputs = block.get("input")
            inputs = inputs if isinstance(inputs, dict) else {}
            if tool in ("Read", "Edit", "Write", "NotebookEdit"):
                raw_path = inputs.get("file_path") or inputs.get("notebook_path")
                raw_paths: tuple[Any, ...] = (raw_path,) if raw_path is not None else ()
            elif tool in ("Glob", "Grep"):
                raw_path = inputs.get("path")
                raw_paths = (raw_path,) if raw_path is not None else ()
            elif tool == "Bash":
                raw_paths = ()
            else:
                continue
            yield RawActivityEvent(tool=tool, summary="requested", raw_paths=raw_paths)

    def parse_usage(
        self,
        raw: Any,
        *,
        default_scope: str = "per_call",
    ) -> dict[str, Any] | None:
        """Extract Claude usage from `--output-format json` / stream-json result payload."""
        if not isinstance(raw, dict):
            return None
        u = raw.get("usage")
        if not isinstance(u, dict):
            return None
        if not any(
            k in u
            for k in (
                "input_tokens",
                "output_tokens",
                "cache_read_input_tokens",
                "cache_creation_input_tokens",
            )
        ):
            return None
        scope = raw.get("usage_scope") or u.get("scope") or "per_call"
        return {
            "scope": scope,
            "input_includes_cache": bool(u.get("input_includes_cache", False)),
            "input_tokens": int(u.get("input_tokens", 0) or 0),
            "cached_input_tokens": int(
                u.get("cache_read_input_tokens", u.get("cached_input_tokens", 0)) or 0
            ),
            "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens", 0) or 0),
            "output_tokens": int(u.get("output_tokens", 0) or 0),
            "reasoning_tokens": int(u.get("reasoning_tokens", 0) or 0),
        }

    def parse_output(self, stdout: str, ctx: ParseContext) -> dict[str, Any]:
        raw = stdout.strip()
        payload: dict[str, Any] | None = None
        sid: str | None = None
        events: list[Any] = []
        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    if obj.get("type") in (None, "result"):
                        payload = obj
                    else:
                        events = [obj]
                elif isinstance(obj, list):
                    events = obj
            except (ValueError, RecursionError):
                for line in split_lines(raw):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        events.append(json.loads(line))
                    except (ValueError, RecursionError):
                        continue

        for event in events:
            if not isinstance(event, dict):
                continue
            if event.get("type") == "result":
                payload = event
            elif (
                event.get("type") == "system"
                and event.get("subtype") == "init"
                and isinstance(event.get("session_id"), str)
            ):
                sid = event["session_id"]

        if payload is None:
            return {
                "native_session_id": sid,
                "speech_act": None,
                "raw_text": raw,
                "usage": None,
                "is_error": True,
                "error_messages": ["Invalid JSON output from Claude CLI"],
            }

        result_sid = payload.get("session_id")
        if isinstance(result_sid, str) and result_sid:
            sid = result_sid
        is_error = bool(payload.get("is_error", False))
        try:
            usage = self.parse_usage(payload)
        except (TypeError, ValueError, OverflowError):
            usage = None
        if ctx.metadata_only:
            return {"native_session_id": sid, "usage": usage}

        speech_act: dict[str, Any] | None = None
        if isinstance(payload.get("structured_output"), dict):
            speech_act = payload["structured_output"]
        elif isinstance(payload.get("result"), dict):
            speech_act = payload["result"]
        elif isinstance(payload.get("result"), str):
            speech_act = extract_json_object(payload["result"])

        errs: list[str] = []
        if is_error:
            errs.append(
                str(payload.get("result") or payload.get("error") or "Claude returned is_error=true")
            )

        return {
            "native_session_id": sid,
            "speech_act": speech_act,
            "raw_text": str(payload.get("result") or ""),
            "usage": usage,
            "is_error": is_error,
            "error_messages": errs,
        }
