"""Antigravity (AGY) CLI adapter."""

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

AGY_EFFORT_LEVELS: tuple[str, ...] = ("low", "medium", "high", "xhigh", "max")

_AGY_FILE_TOOLS = (
    "read_file",
    "write_file",
    "edit_file",
    "write_to_file",
    "replace_file_content",
    "multi_replace_file_content",
    "view_file",
    "view_file_outline",
    "view_code_item",
    "list_dir",
    "find_by_name",
    "grep_search",
)

_AGY_OTHER_TOOLS = ("run_command", "search_web", "read_url_content", "invoke_subagent")


class AgyAdapter(AgentAdapter):
    """Built-in adapter for the official Antigravity CLI (``agy``)."""

    id = "agy"
    label = "AGY"
    display_name = "Antigravity"
    default_binary = "agy"
    effort_levels = AGY_EFFORT_LEVELS

    schema_delivery = "file"
    needs_last_message_file = False
    input_includes_cache = False

    host_env_names = frozenset()
    host_env_prefixes = ("ANTIGRAVITY_",)
    global_skill_subpath = (".gemini", "config", "skills", "roundtable")
    local_skill_subpath = None

    auth_error_markers = ()
    synthetic_parse_errors = frozenset({"Invalid JSON output from AGY CLI"})

    capabilities = AdapterCapabilities(
        enforces_readonly_sandbox=True,
        supports_structured_output=True,
        supports_resume=True,
        can_be_host=True,
        supports_usage_scope_override=False,
    )

    model_description = (
        "Explicit Antigravity sub-CLI model passed via `agy --model <model>`. "
        "Unset uses Antigravity CLI's own default."
    )
    model_example = "gemini-4-neon-high"
    effort_description = (
        "Antigravity reasoning effort passed via `--effort <level>` "
        "(low, medium, high, xhigh, or max). Unset uses the profile/turn default tier, "
        "then the Antigravity CLI default."
    )
    effort_example = "high"
    token_budget_max_description = "Optional cumulative reported token cap for Antigravity sub-CLI calls."
    token_budget_strict_description = (
        "When true, block the next Antigravity call if a previous call returned unmeasured token usage."
    )
    bin_description = (
        "Optional path or binary name for the Antigravity CLI (trusted user config or env only)."
    )
    bin_env_var = "ROUNDTABLE_AGY_BIN"
    env_description = "Environment assignments (NAME=value) for Antigravity subprocesses."
    env_example = ("TZ=UTC",)

    def build_command(self, ctx: CommandContext) -> list[str]:
        if ctx.mode == "read-only":
            agy_settings: dict[str, Any] = {
                "agentMode": "",
                "toolPermission": "request-review",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "permissions": {
                    "deny": [
                        "write_file(*)",
                        "command(*)",
                        "read_url(*)",
                        "execute_url(*)",
                        "mcp(*)",
                    ]
                },
            }
        else:
            agy_settings = {
                "agentMode": "accept-edits",
                "toolPermission": "proceed-in-sandbox",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "permissions": {
                    "deny": [
                        "read_url(*)",
                        "execute_url(*)",
                        "mcp(*)",
                    ]
                },
            }
        cmd = [
            ctx.binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--json-schema",
            str(ctx.schema_path),
            "--settings",
            json.dumps(agy_settings, separators=(",", ":")),
            "--disable-slash-commands",
            "--sandbox",
        ]
        if ctx.mode == "write":
            cmd.extend(["--mode", "accept-edits"])
        if ctx.model:
            cmd.extend(["--model", ctx.model])
        if ctx.effort:
            cmd.extend(["--effort", ctx.effort])
        if ctx.native_session_id:
            cmd.extend(["--conversation", ctx.native_session_id])
        return cmd

    def encode_stdin(self, prompt_text: str) -> bytes:
        return (
            json.dumps({"event": "user", "message": {"content": prompt_text}}, ensure_ascii=False)
            + "\n"
        ).encode("utf-8")

    def parse_activity(self, event: dict[str, Any]) -> Iterator[RawActivityEvent]:
        if event.get("event") != "step_update":
            return
        step = event.get("step_update")
        if not isinstance(step, dict) or step.get("step_type") != "tool":
            return
        state = step.get("state")
        if state not in ("ACTIVE", "DONE"):
            return
        tool = step.get("tool_name")
        tool_info = step.get("tool_info")
        tool_info = tool_info if isinstance(tool_info, dict) else {}
        params = tool_info.get("parameters")
        params = params if isinstance(params, dict) else {}
        if tool in _AGY_FILE_TOOLS:
            raw_path = (
                params.get("Path")
                or params.get("TargetFile")
                or params.get("AbsolutePath")
                or params.get("DirectoryPath")
                or params.get("SearchPath")
                or params.get("SearchDirectory")
                or params.get("path")
            )
            raw_paths: tuple[Any, ...] = (raw_path,) if raw_path is not None else ()
        elif tool in _AGY_OTHER_TOOLS:
            raw_paths = ()
        else:
            return
        summary = (
            "started"
            if state == "ACTIVE"
            else ("failed" if tool_info.get("error") else "completed")
        )
        yield RawActivityEvent(tool=tool, summary=summary, raw_paths=raw_paths)

    def parse_usage(
        self,
        raw: Any,
        *,
        default_scope: str = "per_call",
    ) -> dict[str, Any] | None:
        """Extract AGY usage from stream-json/json result payload without double-counting.

        Empirically verified against `agy --output-format stream-json`: `result.usage` reports
        session-cumulative totals across `--conversation` resumes, and `input_tokens` excludes
        `cache_read_tokens` (`total_tokens == input_tokens + output_tokens`).
        """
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
                "cache_read_tokens",
                "cached_input_tokens",
                "thinking_tokens",
                "total_tokens",
            )
        ):
            return None
        scope = raw.get("usage_scope") or u.get("scope") or "session_cumulative"
        return {
            "scope": scope,
            "input_includes_cache": bool(u.get("input_includes_cache", False)),
            "input_tokens": int(u.get("input_tokens", 0) or 0),
            "cached_input_tokens": int(
                u.get("cache_read_tokens", u.get("cached_input_tokens", 0)) or 0
            ),
            "cache_creation_input_tokens": int(u.get("cache_creation_input_tokens", 0) or 0),
            "output_tokens": int(u.get("output_tokens", 0) or 0),
            "reasoning_tokens": int(u.get("thinking_tokens", u.get("reasoning_tokens", 0)) or 0),
        }

    def parse_output(self, stdout: str, ctx: ParseContext) -> dict[str, Any]:
        raw = stdout.strip()
        conv_id: str | None = None
        payload: dict[str, Any] | None = None

        if raw:
            try:
                obj = json.loads(raw)
                if isinstance(obj, dict):
                    if obj.get("event") == "result" and isinstance(obj.get("result"), dict):
                        payload = obj["result"]
                    elif obj.get("event") == "init" and isinstance(obj.get("conversation_id"), str):
                        conv_id = obj["conversation_id"]
                    elif "status" in obj or "structured_output" in obj or "response" in obj:
                        payload = obj
            except (ValueError, RecursionError):
                for line in split_lines(raw):
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        item = json.loads(line)
                    except (ValueError, RecursionError):
                        continue
                    if not isinstance(item, dict):
                        continue
                    ev = item.get("event")
                    if (
                        ev == "init"
                        and isinstance(item.get("conversation_id"), str)
                        and item["conversation_id"]
                    ):
                        conv_id = item["conversation_id"]
                    elif ev == "result" and isinstance(item.get("result"), dict):
                        payload = item["result"]

        if payload is None:
            return {
                "native_session_id": conv_id,
                "speech_act": None,
                "raw_text": raw,
                "usage": None,
                "is_error": True,
                "error_messages": ["Invalid JSON output from AGY CLI"],
            }

        res_conv = payload.get("conversation_id")
        if isinstance(res_conv, str) and res_conv:
            conv_id = res_conv

        try:
            usage = self.parse_usage(payload)
        except (TypeError, ValueError, OverflowError):
            usage = None
        if ctx.metadata_only:
            return {"native_session_id": conv_id, "usage": usage}

        status = str(payload.get("status") or "").upper()
        is_error = status != "SUCCESS"

        speech_act: dict[str, Any] | None = None
        if isinstance(payload.get("structured_output"), dict):
            speech_act = payload["structured_output"]
        elif isinstance(payload.get("response"), str):
            speech_act = extract_json_object(payload["response"])

        errs: list[str] = []
        if is_error:
            err_text = payload.get("error") or f"AGY returned status={status or 'UNKNOWN'}"
            errs.append(str(err_text))

        return {
            "native_session_id": conv_id,
            "speech_act": speech_act,
            "raw_text": str(payload.get("response") or ""),
            "usage": usage,
            "is_error": is_error,
            "error_messages": errs,
        }
