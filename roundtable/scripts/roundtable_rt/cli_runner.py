"""Safe subprocess execution for official Antigravity, Codex, and Claude Code CLIs."""

from __future__ import annotations

import json
import os
import re
import queue
import selectors
import shutil
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from .config import (
    CLI_HOST_ENV_NAMES,
    CLI_HOST_ENV_PREFIXES,
    get_configured_cli_environment,
    get_configured_cli_setting,
    validate_effort_level,
    validate_model_name,
)
from .constants import redact_secrets, validate_speech_act
from .platform_compat import (
    IS_WINDOWS,
    ContainmentError,
    kill_process_tree,
    prepare_argv,
    private_temp_dir,
    release_process_job,
    run_contained,
    spawn_contained,
)
from .resources import load_schema_text, materialize_schema_file
from .security import resolve_safe_executable
from .usage import parse_agy_usage, parse_claude_usage, parse_codex_usage

MAX_STDOUT_BYTES = 16 * 1024 * 1024
MAX_STDERR_BYTES = 64 * 1024


AUTH_ERROR_MARKERS = (
    "not logged in",
    "login required",
    "authentication required",
    "authentication failed",
    "unauthorized",
    "invalid_api_key",
    "token expired",
    "session expired",
    "please run `claude login`",
    "please run `codex login`",
    "auth status",
)

QUOTA_ERROR_MARKERS = (
    "rate limit",
    "quota exceeded",
    "insufficient_quota",
    "usage limit",
    "credit balance",
    "too many requests",
    "429",
)

SESSION_LOST_MARKERS = (
    "session not found",
    "thread not found",
    "conversation not found",
    "no conversation found",
    "could not find session",
    "unknown session",
    "invalid session",
)

TRANSIENT_ERROR_MARKERS = (
    "econnreset",
    "etimedout",
    "temporarily unavailable",
    "502 bad gateway",
    "503 service unavailable",
    "504 gateway timeout",
    "overloaded",
    "connection reset",
)


def resolve_cli_binary(participant: str, *, repo_root: str | Path | None = None) -> str | None:
    key_map = {
        "agy": "cli.agy_bin",
        "codex": "cli.codex_bin",
        "claude": "cli.claude_bin",
    }
    if participant not in key_map:
        raise ValueError(f"Unsupported sub-CLI participant: {participant}")
    override = get_configured_cli_setting(key_map[participant])
    if override:
        return resolve_safe_executable(override, repo_root=repo_root)
    return resolve_safe_executable(participant, repo_root=repo_root)


def build_cli_environment(participant: str, *, include_subcli_markers: bool = True) -> dict[str, str]:
    """Prepare an isolated child environment with the user's per-CLI overrides."""
    env = {
        key: value
        for key, value in os.environ.items()
        if key not in CLI_HOST_ENV_NAMES and not key.startswith(CLI_HOST_ENV_PREFIXES)
    }
    env.update(get_configured_cli_environment(participant))
    if include_subcli_markers:
        env["ROUNDTABLE_SUBCLI"] = "1"
        env["ROUNDTABLE_PARTICIPANT"] = participant
    if IS_WINDOWS:
        # Stop cmd.exe/SearchPath from resolving bare commands in the repository cwd (INV-1).
        guard = "NoDefaultCurrentDirectoryInExePath"
        env.pop(guard.upper(), None)
        env[guard] = "1"
    return env


def classify_cli_error(returncode: int, stderr: str, stdout: str) -> str:
    combined = (stderr + "\n" + stdout).lower()
    if any(m in combined for m in AUTH_ERROR_MARKERS):
        return "AUTH_EXPIRED"
    if any(m in combined for m in QUOTA_ERROR_MARKERS):
        return "QUOTA_EXCEEDED"
    if any(m in combined for m in SESSION_LOST_MARKERS):
        return "SESSION_NOT_FOUND"
    if any(m in combined for m in TRANSIENT_ERROR_MARKERS):
        return "TRANSIENT_ERROR"
    if returncode == 127:
        return "CLI_UNAVAILABLE"
    return "CLI_ERROR"


def _extract_json_object(text: str) -> dict[str, Any] | None:
    """Parse a JSON object from raw model output (tolerating optional fenced block)."""
    s = text.strip()
    if not s:
        return None
    try:
        parsed = json.loads(s)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    # Fallback: strip ```json ... ``` fences if present
    if s.startswith("```"):
        lines = s.splitlines()
        if len(lines) >= 3 and lines[-1].strip().startswith("```"):
            inner = "\n".join(lines[1:-1]).strip()
            try:
                parsed = json.loads(inner)
                if isinstance(parsed, dict):
                    return parsed
            except json.JSONDecodeError:
                pass
    return None


def _activity_path(root: Path, value: Any) -> str | None:
    if not isinstance(value, str) or not value or len(value) > 4096:
        return None
    if any(unicodedata.category(char).startswith("C") for char in value):
        return None
    try:
        rel = (root / value).resolve().relative_to(root).as_posix()
    except (OSError, ValueError, RuntimeError):
        return None
    if len(rel) > 256 or any(unicodedata.category(char).startswith("C") for char in rel):
        return None
    return redact_secrets(rel)


def _activity_events(participant: str, event: dict[str, Any], root: Path):
    """Derive display-only activity from known fields, never from free-form output."""
    if participant == "agy":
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
        file_tools = (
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
        if tool in file_tools:
            raw_path = (
                params.get("Path")
                or params.get("TargetFile")
                or params.get("AbsolutePath")
                or params.get("DirectoryPath")
                or params.get("SearchPath")
                or params.get("SearchDirectory")
                or params.get("path")
            )
            path = _activity_path(root, raw_path)
        elif tool in ("run_command", "search_web", "read_url_content", "invoke_subagent"):
            path = None
        else:
            return
        summary = "started" if state == "ACTIVE" else ("failed" if tool_info.get("error") else "completed")
        yield {"tool": tool, "path": path, "summary": summary}
        return

    event_type = event.get("type")
    if participant == "codex":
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
        candidates = [row.get("path") for row in paths[:20] if isinstance(row, dict)]
        summary = "started" if event_type == "item.started" else "completed"
        if item.get("status") == "failed":
            summary = "failed"
        relative_paths = dict.fromkeys(
            path for value in candidates if (path := _activity_path(root, value)) is not None
        )
        for path in relative_paths or (None,):
            yield {"tool": tool, "path": path, "summary": summary}
        return

    if event_type != "assistant" or not isinstance(event.get("message"), dict):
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
            path = _activity_path(root, inputs.get("file_path") or inputs.get("notebook_path"))
        elif tool in ("Glob", "Grep"):
            path = _activity_path(root, inputs.get("path"))
        elif tool == "Bash":
            path = None
        else:
            continue
        yield {"tool": tool, "path": path, "summary": "requested"}


class _OutputLimitExceeded(Exception):
    pass


def _stream_process(
    proc: subprocess.Popen[bytes],
    prompt: bytes,
    timeout: int,
    on_line: Callable[[bytes], None] | None,
) -> tuple[bytearray, bytearray]:
    """Pipe stdin and stream stdout under one deadline while a thread drains stderr."""
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    if IS_WINDOWS:
        return _stream_process_threaded(proc, prompt, timeout, on_line)
    stderr_fd = proc.stderr.fileno()
    deadline = time.monotonic() + timeout
    stdout = bytearray()
    stderr = bytearray()
    stderr_done = threading.Event()
    stop = threading.Event()

    def drain_stderr() -> None:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(stderr_fd, selectors.EVENT_READ)
                while not stop.is_set():
                    if not selector.select(0.05):
                        continue
                    chunk = os.read(stderr_fd, 65536)
                    if not chunk:
                        break
                    stderr.extend(chunk[:MAX_STDERR_BYTES - len(stderr)])
        finally:
            stderr_done.set()

    def remaining() -> float:
        delay = deadline - time.monotonic()
        if delay <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return delay

    drainer = threading.Thread(target=drain_stderr)
    drainer.start()
    pending = memoryview(prompt)
    line_start = 0
    search_start = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
            while selector.get_map():
                for key, _ in selector.select(remaining()):
                    if key.fileobj is proc.stdin:
                        try:
                            pending = pending[os.write(key.fd, pending):]
                        except BlockingIOError:
                            continue
                        except BrokenPipeError:
                            pending = pending[:0]
                        if not pending:
                            selector.unregister(proc.stdin)
                            proc.stdin.close()
                        continue

                    chunk = os.read(key.fd, 65536)
                    if not chunk:
                        if on_line and line_start < len(stdout):
                            on_line(bytes(stdout[line_start:]))
                        selector.unregister(proc.stdout)
                        continue
                    if len(stdout) + len(chunk) > MAX_STDOUT_BYTES:
                        raise _OutputLimitExceeded
                    stdout.extend(chunk)
                    if on_line:
                        while (newline := stdout.find(b"\n", search_start)) >= 0:
                            remaining()
                            on_line(bytes(stdout[line_start:newline]))
                            line_start = search_start = newline + 1
                        search_start = len(stdout)
        proc.wait(timeout=remaining())
        if not stderr_done.wait(remaining()):
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return stdout, stderr
    except BaseException:
        kill_process_tree(proc)
        raise
    finally:
        stop.set()
        drainer.join()
        proc.stdin.close()
        proc.stdout.close()
        proc.stderr.close()


def _stream_process_threaded(
    proc: subprocess.Popen[bytes],
    prompt: bytes,
    timeout: int,
    on_line: Callable[[bytes], None] | None,
) -> tuple[bytearray, bytearray]:
    """Thread-based equivalent of ``_stream_process`` for Windows, where pipes cannot be selected."""
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    deadline = time.monotonic() + timeout
    stdout = bytearray()
    stderr = bytearray()
    # Bounded: the reader blocks (back-pressure) instead of buffering unbounded output in memory.
    chunks: queue.Queue[bytes | None] = queue.Queue(maxsize=64)
    stop = threading.Event()

    def put_chunk(item: bytes | None) -> bool:
        while not stop.is_set():
            try:
                chunks.put(item, timeout=0.1)
                return True
            except queue.Full:
                continue
        return False

    def feed_stdin() -> None:
        try:
            if prompt:
                proc.stdin.write(prompt)
                proc.stdin.flush()
        except (BrokenPipeError, OSError, ValueError):
            pass
        finally:
            try:
                proc.stdin.close()
            except OSError:
                pass

    def read_stdout() -> None:
        try:
            while True:
                chunk = proc.stdout.read1(65536)
                if not chunk or not put_chunk(chunk):
                    break
        except (OSError, ValueError):
            pass
        finally:
            put_chunk(None)

    def drain_stderr() -> None:
        try:
            while True:
                chunk = proc.stderr.read1(65536)
                if not chunk:
                    break
                stderr.extend(chunk[:MAX_STDERR_BYTES - len(stderr)])
        except (OSError, ValueError):
            pass

    def remaining() -> float:
        delay = deadline - time.monotonic()
        if delay <= 0:
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return delay

    threads = [
        threading.Thread(target=feed_stdin, daemon=True),
        threading.Thread(target=read_stdout, daemon=True),
        threading.Thread(target=drain_stderr, daemon=True),
    ]
    for thread in threads:
        thread.start()
    line_start = 0
    search_start = 0
    try:
        while True:
            try:
                chunk = chunks.get(timeout=remaining())
            except queue.Empty:
                raise subprocess.TimeoutExpired(proc.args, timeout) from None
            if chunk is None:
                if on_line and line_start < len(stdout):
                    on_line(bytes(stdout[line_start:]))
                break
            if len(stdout) + len(chunk) > MAX_STDOUT_BYTES:
                raise _OutputLimitExceeded
            stdout.extend(chunk)
            if on_line:
                while (newline := stdout.find(b"\n", search_start)) >= 0:
                    remaining()
                    on_line(bytes(stdout[line_start:newline]))
                    line_start = search_start = newline + 1
                search_start = len(stdout)
        proc.wait(timeout=remaining())
        threads[2].join(remaining())
        if threads[2].is_alive():
            raise subprocess.TimeoutExpired(proc.args, timeout)
        return stdout, stderr
    except BaseException:
        kill_process_tree(proc)
        raise
    finally:
        # Closing the Job Object reaps descendants that still hold the pipes open, so the
        # reader threads see EOF and the stream closes below cannot block.
        stop.set()
        release_process_job(proc)
        for thread in threads:
            thread.join(1.0)
        for stream in (proc.stdin, proc.stdout, proc.stderr):
            try:
                stream.close()
            except OSError:
                pass


def build_cli_command(
    participant: str,
    binary: str,
    repo_root: str,
    mode: str,
    native_session_id: str | None,
    schema_path: Path | None = None,
    last_message_path: Path | None = None,
    model: str | None = None,
    effort: str | None = None,
    schema_text: str | None = None,
) -> tuple[list[str], str]:
    """Build verified non-interactive command line for Antigravity, Codex, or Claude Code."""
    if mode not in ("read-only", "write"):
        raise ValueError(f"Invalid invocation mode: {mode}")

    validated_model = validate_model_name(participant, model) if model is not None else None
    validated_effort = validate_effort_level(participant, effort) if effort is not None else None

    if participant == "agy":
        if mode == "read-only":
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
            binary,
            "--input-format",
            "stream-json",
            "--output-format",
            "stream-json",
            "--json-schema",
            str(schema_path),
            "--settings",
            json.dumps(agy_settings, separators=(",", ":")),
            "--disable-slash-commands",
            "--sandbox",
        ]
        if mode == "write":
            cmd.extend(["--mode", "accept-edits"])
        if validated_model:
            cmd.extend(["--model", validated_model])
        if validated_effort:
            cmd.extend(["--effort", validated_effort])
        if native_session_id:
            cmd.extend(["--conversation", native_session_id])
        return cmd, repo_root

    if participant == "codex":
        sandbox = "read-only" if mode == "read-only" else "workspace-write"
        cmd: list[str] = [binary, "exec", "-s", sandbox, "-C", repo_root]
        if validated_effort:
            # Strict single-key allowlist: never allow generic `-c` passthrough.
            cmd.extend(["-c", f"model_reasoning_effort={validated_effort}"])
        if native_session_id:
            cmd.append("resume")
        cmd.extend(["--json", "--output-schema", str(schema_path)])
        if last_message_path is not None:
            cmd.extend(["-o", str(last_message_path)])
        if validated_model:
            cmd.extend(["-m", validated_model])
        if native_session_id:
            cmd.append(native_session_id)
        # `-` tells codex exec / codex exec resume to read prompt from stdin
        cmd.append("-")
        return cmd, repo_root

    if participant == "claude":
        raw_schema = schema_text if schema_text is not None else (
            schema_path.read_text(encoding="utf-8") if schema_path is not None else load_schema_text()
        )
        schema_compact = json.dumps(json.loads(raw_schema), separators=(",", ":"))
        cmd = [
            binary,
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
        ]
        if mode == "read-only":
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
        if validated_model:
            cmd.extend(["--model", validated_model])
        if validated_effort:
            cmd.extend(["--effort", validated_effort])
        if native_session_id:
            cmd.extend(["--resume", native_session_id])
        return cmd, repo_root

    raise ValueError(f"Unsupported participant: {participant}")


_CODEX_USAGE_SCOPE_CACHE: dict[tuple[str, str | None], str] = {}


def detect_codex_default_usage_scope(
    binary: str, repo_root: str | Path | None = None, *, env: dict[str, str]
) -> str:
    """Detect whether the resolved Codex binary emits session-cumulative turn.completed usage.

    Verified empirically: official `codex-cli` (e.g. 0.172.0) reports session-cumulative totals
    inside `turn.completed.usage` across `codex exec resume`. Non-codex-cli mocks/wrappers
    default to `per_call` unless overridden by ROUNDTABLE_CODEX_USAGE_SCOPE, user config, or explicit event scope.
    """
    configured_override = (get_configured_cli_setting("cli.codex_usage_scope") or "").strip().lower()
    if configured_override in ("per_call", "session_cumulative"):
        return configured_override
    # The standalone launcher can load a different Codex installation from each CODEX_HOME.
    codex_home = env.get("CODEX_HOME")
    if codex_home and not Path(codex_home).is_absolute():
        base_dir = Path(repo_root) if repo_root is not None else Path.cwd()
        cache_home: str | None = str((base_dir / codex_home).resolve())
    else:
        cache_home = codex_home
    cache_key = (binary, cache_home)
    cached = _CODEX_USAGE_SCOPE_CACHE.get(cache_key)
    if cached:
        return cached
    base = os.path.basename(binary)
    if IS_WINDOWS:
        stem, ext = os.path.splitext(base)
        base = stem if ext.lower() in (".exe", ".cmd", ".bat", ".com") else base
    if base != "codex":
        _CODEX_USAGE_SCOPE_CACHE[cache_key] = "per_call"
        return "per_call"
    scope = "per_call"
    try:
        argv = prepare_argv([binary, "--version"], repo_root=repo_root)
        if IS_WINDOWS and Path(argv[0]).suffix.lower() in (".cmd", ".bat"):
            # Never run an unrecognised batch wrapper just to sniff a version string.
            raise ValueError("batch launcher")
        proc = run_contained(
            argv,
            timeout=3,
            env=env,
            cwd=str(repo_root) if repo_root is not None else None,
        )
        ver_out = (proc.stdout + b"\n" + proc.stderr).decode("utf-8", errors="replace").lower()
        m = re.search(r"codex-cli\s+(\d+)\.(\d+)\.(\d+)", ver_out)
        if proc.returncode == 0 and m:
            ver_tuple = (int(m.group(1)), int(m.group(2)), int(m.group(3)))
            # Verified empirically on codex-cli 0.172.0: turn.completed.usage is session-cumulative on resume
            if ver_tuple >= (0, 170, 0):
                scope = "session_cumulative"
    except Exception:
        scope = "per_call"
    _CODEX_USAGE_SCOPE_CACHE[cache_key] = scope
    return scope


def parse_codex_output(
    stdout: str,
    last_message_path: Path | None,
    default_usage_scope: str = "per_call",
) -> dict[str, Any]:
    events: list[dict[str, Any]] = []
    thread_id: str | None = None
    last_agent_text: str | None = None
    error_messages: list[str] = []

    for raw in stdout.splitlines():
        line = raw.strip()
        if not line:
            continue
        try:
            ev = json.loads(line)
        except json.JSONDecodeError:
            continue
        if not isinstance(ev, dict):
            continue
        events.append(ev)
        ev_type = ev.get("type", "")
        if ev_type == "thread.started" and isinstance(ev.get("thread_id"), str):
            thread_id = ev["thread_id"]
        elif ev_type == "item.completed":
            item = ev.get("item") or {}
            if isinstance(item, dict) and item.get("type") in ("agent_message", "message", "assistant_message"):
                txt = item.get("text")
                if isinstance(txt, str) and txt.strip():
                    last_agent_text = txt
        elif ev_type in ("error", "turn.failed"):
            err = ev.get("message") or (ev.get("error") or {}).get("message") or json.dumps(ev)
            error_messages.append(str(err))

    if last_message_path and last_message_path.exists():
        file_txt = last_message_path.read_text(encoding="utf-8", errors="replace").strip()
        if file_txt:
            last_agent_text = file_txt

    usage = parse_codex_usage(events, default_scope=default_usage_scope)
    speech_act = _extract_json_object(last_agent_text or "")
    return {
        "native_session_id": thread_id,
        "speech_act": speech_act,
        "raw_text": last_agent_text,
        "usage": usage,
        "error_messages": error_messages,
        "event_count": len(events),
    }


def parse_claude_output(stdout: str) -> dict[str, Any]:
    raw = stdout.strip()
    payload: dict[str, Any] | None = None
    if raw:
        try:
            obj = json.loads(raw)
            if isinstance(obj, dict):
                if obj.get("type") in (None, "result"):
                    payload = obj
            elif isinstance(obj, list):
                for item in reversed(obj):
                    if isinstance(item, dict) and item.get("type") == "result":
                        payload = item
                        break
        except json.JSONDecodeError:
            # Handle newline-delimited JSON fallback
            for line in reversed(raw.splitlines()):
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                    if isinstance(item, dict) and item.get("type") == "result":
                        payload = item
                        break
                except json.JSONDecodeError:
                    continue

    if payload is None:
        return {
            "native_session_id": None,
            "speech_act": None,
            "raw_text": raw,
            "usage": None,
            "is_error": True,
            "error_messages": ["Invalid JSON output from Claude CLI"],
        }

    sid = payload.get("session_id") if isinstance(payload.get("session_id"), str) else None
    is_error = bool(payload.get("is_error", False))
    usage = parse_claude_usage(payload)

    speech_act: dict[str, Any] | None = None
    if isinstance(payload.get("structured_output"), dict):
        speech_act = payload["structured_output"]
    elif isinstance(payload.get("result"), dict):
        speech_act = payload["result"]
    elif isinstance(payload.get("result"), str):
        speech_act = _extract_json_object(payload["result"])

    errs: list[str] = []
    if is_error:
        errs.append(str(payload.get("result") or payload.get("error") or "Claude returned is_error=true"))

    return {
        "native_session_id": sid,
        "speech_act": speech_act,
        "raw_text": str(payload.get("result") or ""),
        "usage": usage,
        "is_error": is_error,
        "error_messages": errs,
    }


def parse_agy_output(stdout: str) -> dict[str, Any]:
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
        except json.JSONDecodeError:
            for line in raw.splitlines():
                line = line.strip()
                if not line:
                    continue
                try:
                    item = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(item, dict):
                    continue
                ev = item.get("event")
                if ev == "init" and isinstance(item.get("conversation_id"), str) and item["conversation_id"]:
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

    status = str(payload.get("status") or "").upper()
    is_error = status != "SUCCESS"
    usage = parse_agy_usage(payload)

    speech_act: dict[str, Any] | None = None
    if isinstance(payload.get("structured_output"), dict):
        speech_act = payload["structured_output"]
    elif isinstance(payload.get("response"), str):
        speech_act = _extract_json_object(payload["response"])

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


def run_sub_cli(
    participant: str,
    repo_root: str,
    mode: str,
    prompt_text: str,
    timeout_seconds: int,
    native_session_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    on_spawn: Callable[[int], None] | None = None,
    on_event: Callable[[dict[str, Any]], None] | None = None,
    verified_binary: str | None = None,
) -> dict[str, Any]:
    """Execute Antigravity, Codex, or Claude CLI cleanly with timeout, process-group cleanup, and strict validation."""
    def unavailable(message: str) -> dict[str, Any]:
        return {
            "ok": False,
            "spawned": False,
            "error_type": "CLI_UNAVAILABLE",
            "error_message": message,
            "returncode": 127,
            "elapsed_seconds": 0.0,
            "native_session_id": native_session_id,
            "speech_act": None,
            "usage": None,
        }

    try:
        binary = (
            resolve_cli_binary(participant, repo_root=repo_root)
            if verified_binary is None
            else resolve_safe_executable(verified_binary, repo_root=repo_root)
        )
        if not binary:
            return unavailable(f"{participant} binary not found on PATH")
        env = build_cli_environment(participant)
    except (PermissionError, ValueError) as exc:
        return unavailable(redact_secrets(str(exc)))

    tmp_last_msg: Path | None = None
    started = time.monotonic()
    stack = ExitStack()
    try:
        schema_path: Path | None = None
        schema_text: str | None = None
        if participant in ("agy", "codex"):
            schema_path = stack.enter_context(materialize_schema_file())
        else:
            schema_text = load_schema_text()

        if participant == "codex":
            fd, name = tempfile.mkstemp(prefix="rt-codex-last-", suffix=".json", dir=private_temp_dir())
            tmp_last_msg = Path(name)
            os.close(fd)
            os.chmod(name, 0o600)

        cmd, cwd = build_cli_command(
            participant=participant,
            binary=binary,
            repo_root=repo_root,
            mode=mode,
            native_session_id=native_session_id,
            schema_path=schema_path,
            last_message_path=tmp_last_msg,
            model=model,
            effort=effort,
            schema_text=schema_text,
        )

        try:
            proc = spawn_contained(
                prepare_argv(cmd, repo_root=cwd),
                cwd=cwd,
                stdin=subprocess.PIPE,
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                env=env,
            )
        except ContainmentError as exc:
            # Never run a sub-CLI (especially a write turn) whose descendants could outlive a kill.
            return unavailable(f"Could not contain {participant} process tree: {redact_secrets(str(exc))}")
        except (OSError, ValueError) as exc:
            return unavailable(f"Could not start {participant}: {redact_secrets(str(exc))}")
        if on_spawn is not None:
            try:
                on_spawn(proc.pid)
            except BaseException:
                kill_process_tree(proc)
                proc.stdin.close()
                proc.stdout.close()
                proc.stderr.close()
                raise

        root = Path(cwd).resolve()

        def emit_activity(line: bytes) -> None:
            if len(line) > 256 * 1024:
                return
            try:
                event = json.loads(line)
            except (ValueError, RecursionError):
                return
            if isinstance(event, dict) and on_event is not None:
                for activity in _activity_events(participant, event, root):
                    on_event(activity)

        stdin_payload = (
            (json.dumps({"event": "user", "message": {"content": prompt_text}}, ensure_ascii=False) + "\n").encode("utf-8")
            if participant == "agy"
            else prompt_text.encode("utf-8")
        )
        try:
            stdout_b, stderr_b = _stream_process(
                proc, stdin_payload, max(1, int(timeout_seconds)),
                emit_activity if on_event is not None else None,
            )
        except (subprocess.TimeoutExpired, _OutputLimitExceeded) as exc:
            timed_out = isinstance(exc, subprocess.TimeoutExpired)
            detail = (
                f"{participant} call exceeded timeout ({timeout_seconds}s)"
                if timed_out else f"{participant} stdout exceeded {MAX_STDOUT_BYTES} bytes"
            )
            return {
                "ok": False,
                "spawned": True,
                "error_type": "TIMEOUT" if timed_out else "OUTPUT_LIMIT_EXCEEDED",
                "error_message": detail,
                "returncode": -1,
                "elapsed_seconds": round(time.monotonic() - started, 3),
                "native_session_id": native_session_id,
                "speech_act": None,
                "usage": None,
                "stderr_redacted": "",
            }

        elapsed = round(time.monotonic() - started, 3)
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")

        if participant == "codex":
            default_scope = detect_codex_default_usage_scope(binary, cwd, env=env)
            parsed = parse_codex_output(stdout, tmp_last_msg, default_usage_scope=default_scope)
        elif participant == "agy":
            parsed = parse_agy_output(stdout)
        else:
            parsed = parse_claude_output(stdout)
        extracted_sid = parsed.get("native_session_id") or native_session_id
        usage = parsed.get("usage")

        if proc.returncode != 0 or parsed.get("is_error") or parsed.get("error_messages"):
            stderr_clean = stderr.strip()
            parsed_errs = [e for e in (parsed.get("error_messages") or []) if e]
            # For nonzero exit codes, prefer actual stderr (and non-synthetic parsed errors)
            # over synthetic parse errors caused by empty stdout.
            if proc.returncode != 0:
                synthetic = {"Invalid JSON output from Claude CLI", "Invalid JSON output from AGY CLI"}
                non_synthetic = [e for e in parsed_errs if e not in synthetic]
                detail_parts: list[str] = []
                if stderr_clean:
                    detail_parts.append(stderr_clean)
                for e in non_synthetic:
                    if e not in stderr_clean:
                        detail_parts.append(e)
                err_detail = "; ".join(detail_parts) or f"exit code {proc.returncode}"
            else:
                err_detail = "; ".join(parsed_errs) or stderr_clean or f"exit code {proc.returncode}"
            # Classify from diagnostic channels (stderr + structured error messages) rather than arbitrary transcript/code stdout
            diag_text = stderr_clean + "\n" + err_detail
            err_type = classify_cli_error(proc.returncode, diag_text, "")
            return {
                "ok": False,
                "spawned": True,
                "error_type": err_type,
                "error_message": redact_secrets(err_detail[:1024]),
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "native_session_id": extracted_sid,
                "speech_act": None,
                "usage": usage,
                "stderr_redacted": redact_secrets(stderr[:2048]),
            }

        speech_act = parsed.get("speech_act")
        if speech_act is None:
            return {
                "ok": False,
                "spawned": True,
                "error_type": "INVALID_JSON",
                "error_message": f"{participant} returned non-JSON or empty structured response",
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "native_session_id": extracted_sid,
                "speech_act": None,
                "usage": usage,
                "stderr_redacted": redact_secrets(stderr[:2048]),
            }

        valid, val_errors = validate_speech_act(speech_act)
        if not valid:
            return {
                "ok": False,
                "spawned": True,
                "error_type": "SCHEMA_VALIDATION_FAILED",
                "error_message": "; ".join(val_errors),
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "native_session_id": extracted_sid,
                "speech_act": None,
                "usage": usage,
                "stderr_redacted": redact_secrets(stderr[:2048]),
            }

        return {
            "ok": True,
            "spawned": True,
            "error_type": None,
            "error_message": None,
            "returncode": proc.returncode,
            "elapsed_seconds": elapsed,
            "native_session_id": extracted_sid,
            "speech_act": speech_act,
            "usage": usage,
        }
    finally:
        stack.close()
        if tmp_last_msg is not None:
            try:
                tmp_last_msg.unlink(missing_ok=True)
            except OSError:
                pass
