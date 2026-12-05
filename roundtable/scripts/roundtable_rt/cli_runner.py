"""Safe subprocess execution for official Antigravity, Codex, and Claude Code CLIs."""

from __future__ import annotations

import json
import os
import queue
import re
import selectors
import subprocess
import tempfile
import threading
import time
import unicodedata
from contextlib import ExitStack
from pathlib import Path
from typing import Any, Callable

from .adapters import (
    AGY_ADAPTER,
    CLAUDE_ADAPTER,
    CODEX_ADAPTER,
    AgentAdapter,
    CommandContext,
    ParseContext,
    all_auth_error_markers,
    all_synthetic_parse_errors,
    extract_json_object,
    get_adapter,
)
from .config import (
    CLI_HOST_ENV_NAMES,
    CLI_HOST_ENV_PREFIXES,
    get_configured_cli_environment,
    get_configured_cli_setting,
    validate_config_entry,
    validate_effort_level,
    validate_model_name,
)
from .constants import redact_secrets, validate_speech_act
from .platform_compat import (
    WAIT_SLICE_SECONDS,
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
    "auth status",
    *all_auth_error_markers(),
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

# Host/child access denials that can stall a CLI until timeout (e.g. sandboxed socket creation).
PERMISSION_DENIED_MARKERS = (
    "operation not permitted",
    "permission denied",
    "eperm",
    "eacces",
    "access is denied",
    # Windows Winsock denial (WSAEACCES / WinError 10013), e.g. a firewall or AppContainer policy.
    "wsaeacces",
    "winerror 10013",
    "forbidden by its access permissions",
)

NETWORK_ERROR_MARKERS = (
    "enotfound",
    "eai_again",
    "getaddrinfo",
    "econnrefused",
    "enetunreach",
    "ehostunreach",
    "network is unreachable",
    "name resolution",
)

MAX_TIMEOUT_STDERR_CHARS = 2048

# A private key block whose END marker was lost (process killed on timeout, or the capture hit
# MAX_STDERR_BYTES) never matches the complete-block pattern in SECRET_PATTERNS.
_UNTERMINATED_PRIVATE_KEY = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*\Z")


def redact_captured_text(text: str) -> str:
    """Redact complete secrets, then drop any unterminated private key block through end of capture."""
    redacted = redact_secrets(text)
    # Complete blocks are already replaced, so any remaining BEGIN marker is unterminated.
    return _UNTERMINATED_PRIVATE_KEY.sub("[REDACTED_PRIVATE_KEY]", redacted) if redacted else redacted


def sanitize_diagnostic_text(text: str, limit: int = MAX_TIMEOUT_STDERR_CHARS, *, keep_tail: bool = True) -> str:
    """Redact secrets and drop control characters before truncating diagnostic text.

    Redaction runs on the whole captured text first so truncation cannot split a secret into an
    unmatched (and therefore unredacted) fragment.
    """
    redacted = redact_captured_text(text)
    cleaned = "".join(
        ch for ch in redacted
        if ch in "\n\t" or not unicodedata.category(ch).startswith("C")
    )
    cleaned = cleaned.strip()
    if len(cleaned) > limit:
        # On timeout the tail usually carries the final, most specific error.
        cleaned = cleaned[-limit:] if keep_tail else cleaned[:limit]
    return cleaned


def classify_timeout_hint(stderr: str) -> str | None:
    """Best-effort cause hint for a TIMEOUT from captured stderr; ``None`` when nothing matches."""
    lowered = stderr.lower()
    if not lowered:
        return None
    if any(m in lowered for m in AUTH_ERROR_MARKERS):
        return "AUTH_EXPIRED"
    if any(m in lowered for m in QUOTA_ERROR_MARKERS):
        return "QUOTA_EXCEEDED"
    if any(m in lowered for m in PERMISSION_DENIED_MARKERS):
        return "PERMISSION_DENIED"
    if any(m in lowered for m in NETWORK_ERROR_MARKERS) or any(m in lowered for m in TRANSIENT_ERROR_MARKERS):
        return "NETWORK_ERROR"
    return None


def resolve_cli_binary(participant: str, *, repo_root: str | Path | None = None) -> str | None:
    try:
        adapter = get_adapter(participant)
    except ValueError as exc:
        raise ValueError(f"Unsupported sub-CLI participant: {participant}") from exc
    override = get_configured_cli_setting(f"cli.{adapter.id}_bin")
    if override:
        return resolve_safe_executable(override, repo_root=repo_root)
    return resolve_safe_executable(adapter.default_binary, repo_root=repo_root)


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


_extract_json_object = extract_json_object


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
    """Derive display-only activity from adapter-parsed fields, never from free-form output."""
    adapter = get_adapter(participant)
    for raw_event in adapter.parse_activity(event):
        if raw_event.raw_paths:
            relative_paths = dict.fromkeys(
                path for value in raw_event.raw_paths if (path := _activity_path(root, value)) is not None
            )
            for path in relative_paths or (None,):
                yield {"tool": raw_event.tool, "path": path, "summary": raw_event.summary}
        else:
            yield {"tool": raw_event.tool, "path": None, "summary": raw_event.summary}


class _OutputLimitExceeded(Exception):
    def __init__(self, output: bytearray):
        super().__init__()
        self.output = output


class _WorkTimeBudgetExpired(subprocess.TimeoutExpired):
    pass


class _CallDeadline:
    def __init__(self, proc: subprocess.Popen[bytes], timeout: int, work_timeout: float | None):
        self.proc = proc
        self.timeout = timeout
        self.work_timeout = work_timeout
        self.last_output = time.monotonic()
        self.work_deadline = self.last_output + work_timeout if work_timeout is not None else None
        self.lock = threading.Lock()

    def note_output(self) -> None:
        with self.lock:
            self.last_output = time.monotonic()

    def remaining(self) -> float:
        with self.lock:
            now = time.monotonic()
            delay = self.last_output + self.timeout - now
        if self.work_deadline is not None:
            work_remaining = self.work_deadline - now
            if work_remaining <= 0:
                raise _WorkTimeBudgetExpired(self.proc.args, self.work_timeout)
            delay = min(delay, work_remaining)
        if delay <= 0:
            raise subprocess.TimeoutExpired(self.proc.args, self.timeout)
        return min(delay, WAIT_SLICE_SECONDS)

    def wait_for_exit(self) -> None:
        while True:
            delay = self.remaining()
            try:
                self.proc.wait(timeout=delay)
                return
            except subprocess.TimeoutExpired:
                continue


def _stream_process(
    proc: subprocess.Popen[bytes],
    prompt: bytes,
    timeout: int,
    on_line: Callable[[bytes], None] | None,
    work_timeout: float | None = None,
) -> tuple[bytearray, bytearray]:
    """Pipe stdin and stream stdout and stderr while enforcing output inactivity."""
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    if IS_WINDOWS:
        return _stream_process_threaded(proc, prompt, timeout, on_line, work_timeout)
    deadline = _CallDeadline(proc, timeout, work_timeout)
    stdout = bytearray()
    stderr = bytearray()
    pending = memoryview(prompt)
    line_start = 0
    search_start = 0
    try:
        with selectors.DefaultSelector() as selector:
            selector.register(proc.stdout, selectors.EVENT_READ)
            selector.register(proc.stderr, selectors.EVENT_READ)
            if pending:
                os.set_blocking(proc.stdin.fileno(), False)
                selector.register(proc.stdin, selectors.EVENT_WRITE)
            else:
                proc.stdin.close()
            while selector.get_map():
                for key, _ in selector.select(deadline.remaining()):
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
                        if key.fileobj is proc.stdout and on_line and line_start < len(stdout):
                            on_line(bytes(stdout[line_start:]))
                        selector.unregister(key.fileobj)
                        continue
                    deadline.note_output()
                    if key.fileobj is proc.stderr:
                        stderr.extend(chunk[:MAX_STDERR_BYTES - len(stderr)])
                        continue
                    if len(stdout) + len(chunk) > MAX_STDOUT_BYTES:
                        stdout.extend(chunk[:MAX_STDOUT_BYTES - len(stdout)])
                        raise _OutputLimitExceeded(stdout)
                    stdout.extend(chunk)
                    if on_line:
                        while (newline := stdout.find(b"\n", search_start)) >= 0:
                            deadline.remaining()
                            on_line(bytes(stdout[line_start:newline]))
                            line_start = search_start = newline + 1
                        search_start = len(stdout)
        deadline.wait_for_exit()
        return stdout, stderr
    except BaseException as exc:
        kill_process_tree(proc)
        if isinstance(exc, subprocess.TimeoutExpired):
            exc.output = stdout
            exc.stderr = stderr
        raise
    finally:
        proc.stdin.close()
        proc.stdout.close()
        proc.stderr.close()


def _stream_process_threaded(
    proc: subprocess.Popen[bytes],
    prompt: bytes,
    timeout: int,
    on_line: Callable[[bytes], None] | None,
    work_timeout: float | None = None,
) -> tuple[bytearray, bytearray]:
    """Thread-based equivalent of ``_stream_process`` for Windows, where pipes cannot be selected."""
    assert proc.stdin is not None and proc.stdout is not None and proc.stderr is not None
    deadline = _CallDeadline(proc, timeout, work_timeout)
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
                if not chunk:
                    break
                deadline.note_output()
                if not put_chunk(chunk):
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
                deadline.note_output()
                stderr.extend(chunk[:MAX_STDERR_BYTES - len(stderr)])
        except (OSError, ValueError):
            pass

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
                chunk = chunks.get(timeout=deadline.remaining())
            except queue.Empty:
                # stderr activity can move the deadline while the stdout queue is idle.
                continue
            if chunk is None:
                if on_line and line_start < len(stdout):
                    on_line(bytes(stdout[line_start:]))
                break
            if len(stdout) + len(chunk) > MAX_STDOUT_BYTES:
                stdout.extend(chunk[:MAX_STDOUT_BYTES - len(stdout)])
                raise _OutputLimitExceeded(stdout)
            stdout.extend(chunk)
            if on_line:
                while (newline := stdout.find(b"\n", search_start)) >= 0:
                    deadline.remaining()
                    on_line(bytes(stdout[line_start:newline]))
                    line_start = search_start = newline + 1
                search_start = len(stdout)
        stderr_thread = threads[2]
        while stderr_thread.is_alive():
            stderr_thread.join(deadline.remaining())
        deadline.wait_for_exit()
        return stdout, stderr
    except BaseException as exc:
        kill_process_tree(proc)
        if isinstance(exc, subprocess.TimeoutExpired):
            exc.output = stdout
            exc.stderr = stderr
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
    windows_sandbox: str | None = None,
) -> tuple[list[str], str]:
    """Build verified non-interactive command line for a registered CLI adapter."""
    if mode not in ("read-only", "write"):
        raise ValueError(f"Invalid invocation mode: {mode}")

    adapter = get_adapter(participant)
    validated_model = validate_model_name(participant, model) if model is not None else None
    validated_effort = validate_effort_level(participant, effort) if effort is not None else None

    resolved_schema_text = schema_text
    if adapter.schema_delivery == "inline" and resolved_schema_text is None:
        resolved_schema_text = (
            schema_path.read_text(encoding="utf-8") if schema_path is not None else load_schema_text()
        )

    ctx = CommandContext(
        binary=binary,
        repo_root=repo_root,
        mode=mode,
        native_session_id=native_session_id,
        schema_path=schema_path,
        schema_text=resolved_schema_text,
        last_message_path=last_message_path,
        model=validated_model,
        effort=validated_effort,
        windows_sandbox=windows_sandbox,
    )
    return adapter.build_command(ctx), repo_root


def resolve_windows_sandbox(participant: str, *, is_windows: bool = IS_WINDOWS) -> str | None:
    """Return the user-selected native Windows sandbox backend for ``participant``, or None.

    Opt-in only (``cli.<cli>_windows_sandbox`` or its env var). Roundtable never selects a
    backend itself, because the CLI may load a stronger one from config sources Roundtable
    cannot see, and a ``-c`` override would replace it.

    The value is validated on every platform with the same function as ``roundtable config``,
    and an invalid value raises ``ValueError`` (the call then fails before launch, like an
    invalid ``cli.<cli>_bin``) instead of being ignored. Outside native Windows a valid value
    has no effect.
    """
    adapter = get_adapter(participant)
    key = adapter.windows_sandbox_config_key
    if not key:
        return None
    raw = get_configured_cli_setting(key)
    if raw is None:
        return None
    value = validate_config_entry(key, raw)
    return value if is_windows else None


def windows_sandbox_warnings(
    participant: str,
    stdout: str,
    stderr: str,
    windows_sandbox: str | None,
    *,
    is_windows: bool = IS_WINDOWS,
) -> list[str]:
    """Warn when a native Windows call could not start any shell command and no backend is selected."""
    adapter = get_adapter(participant)
    key = adapter.windows_sandbox_config_key
    if not is_windows or windows_sandbox or not key:
        return []
    if not adapter.commands_blocked_without_sandbox(stdout, stderr):
        return []
    return [
        f"WINDOWS_SANDBOX_UNSET: {participant} logged 'blocked by policy' and started no shell "
        f"command this turn, so it likely could not read or run anything in the repository. On "
        f"native Windows this usually means no sandbox backend is configured for {adapter.display_name}. "
        f"Set [windows] sandbox in its config.toml, or run `roundtable config set {key} "
        f"unelevated --user` (or elevated, once provisioned)."
    ]


_CODEX_USAGE_SCOPE_CACHE: dict[tuple[str, str | None], str] = {}
_EXTRA_USAGE_SCOPE_CACHE: dict[tuple[str, str, str | None], str] = {}


def _detect_default_usage_scope(
    adapter: AgentAdapter,
    binary: str,
    repo_root: str | Path | None = None,
    *,
    env: dict[str, str],
) -> str:
    """Detect whether a CLI binary emits session-cumulative token usage via adapter probe rules."""
    if adapter.usage_scope_config_key:
        configured_override = (get_configured_cli_setting(adapter.usage_scope_config_key) or "").strip().lower()
        if configured_override in ("per_call", "session_cumulative"):
            return configured_override

    probe_argv = adapter.version_probe_argv(binary, is_windows=IS_WINDOWS)
    if probe_argv is None:
        return "per_call"

    cache_env_key = adapter.usage_scope_cache_env_key
    env_home = env.get(cache_env_key) if cache_env_key else None
    if env_home and not Path(env_home).is_absolute():
        base_dir = Path(repo_root) if repo_root is not None else Path.cwd()
        cache_home: str | None = str((base_dir / env_home).resolve())
    else:
        cache_home = env_home

    if adapter.id == "codex":
        cache_key_codex = (binary, cache_home)
        cached = _CODEX_USAGE_SCOPE_CACHE.get(cache_key_codex)
    else:
        cache_key_extra = (adapter.id, binary, cache_home)
        cached = _EXTRA_USAGE_SCOPE_CACHE.get(cache_key_extra)
    if cached:
        return cached

    scope = "per_call"
    try:
        argv = prepare_argv(probe_argv, repo_root=repo_root)
        if IS_WINDOWS and Path(argv[0]).suffix.lower() in (".cmd", ".bat"):
            # Never run an unrecognised batch wrapper just to sniff a version string.
            raise ValueError("batch launcher")
        proc = run_contained(
            argv,
            timeout=3,
            env=env,
            cwd=str(repo_root) if repo_root is not None else None,
        )
        scope = adapter.usage_scope_from_version(proc.returncode, proc.stdout, proc.stderr)
    except Exception:
        scope = "per_call"

    if adapter.id == "codex":
        _CODEX_USAGE_SCOPE_CACHE[cache_key_codex] = scope
    else:
        _EXTRA_USAGE_SCOPE_CACHE[cache_key_extra] = scope
    return scope


def detect_codex_default_usage_scope(
    binary: str, repo_root: str | Path | None = None, *, env: dict[str, str]
) -> str:
    """Detect whether the resolved Codex binary emits session-cumulative turn.completed usage."""
    return _detect_default_usage_scope(CODEX_ADAPTER, binary, repo_root, env=env)


def parse_codex_output(
    stdout: str,
    last_message_path: Path | None,
    default_usage_scope: str = "per_call",
) -> dict[str, Any]:
    last_message_text = (
        last_message_path.read_text(encoding="utf-8", errors="replace")
        if last_message_path and last_message_path.exists()
        else None
    )
    return CODEX_ADAPTER.parse_output(
        stdout,
        ParseContext(last_message_text=last_message_text, default_usage_scope=default_usage_scope),
    )


def parse_claude_output(stdout: str) -> dict[str, Any]:
    return CLAUDE_ADAPTER.parse_output(stdout, ParseContext())


def parse_agy_output(stdout: str) -> dict[str, Any]:
    return AGY_ADAPTER.parse_output(stdout, ParseContext())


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
    work_timeout_seconds: float | None = None,
) -> dict[str, Any]:
    """Run a provider CLI with timeout, process-tree cleanup, and strict response validation."""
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
        adapter = get_adapter(participant)
        binary = (
            resolve_cli_binary(participant, repo_root=repo_root)
            if verified_binary is None
            else resolve_safe_executable(verified_binary, repo_root=repo_root)
        )
        if not binary:
            return unavailable(f"{participant} binary not found on PATH")
        env = build_cli_environment(participant)
        windows_sandbox = resolve_windows_sandbox(participant)
    except (PermissionError, ValueError) as exc:
        return unavailable(redact_secrets(str(exc)))

    def parse_output(
        stdout: str, *, last_message_text: str | None = None, metadata_only: bool = False,
    ) -> dict[str, Any]:
        default_scope = (
            _detect_default_usage_scope(adapter, binary, cwd, env=env)
            if (adapter.capabilities.supports_usage_scope_override or adapter.usage_scope_config_key is not None)
            else "per_call"
        )
        parsed = adapter.parse_output(stdout, ParseContext(
            last_message_text=last_message_text, default_usage_scope=default_scope, metadata_only=metadata_only,
        ))
        extracted_sid = parsed.get("native_session_id")
        # A provider-supplied ID can become a positional argument on the next call.
        if not isinstance(extracted_sid, str) or not re.fullmatch(
            r"[A-Za-z0-9][A-Za-z0-9._:-]{0,127}", extracted_sid,
        ):
            parsed["native_session_id"] = native_session_id
        return parsed

    tmp_last_msg: Path | None = None
    started = time.monotonic()
    stack = ExitStack()
    try:
        schema_path: Path | None = None
        schema_text: str | None = None
        if adapter.schema_delivery == "file":
            schema_path = stack.enter_context(materialize_schema_file())
        else:
            schema_text = load_schema_text()

        if adapter.needs_last_message_file:
            fd, name = tempfile.mkstemp(prefix=f"rt-{adapter.id}-last-", suffix=".json", dir=private_temp_dir())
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
            windows_sandbox=windows_sandbox,
        )

        argv = prepare_argv(cmd, repo_root=cwd)
        try:
            proc = spawn_contained(
                argv,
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

        stdin_payload = adapter.encode_stdin(prompt_text)
        try:
            stdout_b, stderr_b = _stream_process(
                proc, stdin_payload, max(1, int(timeout_seconds)),
                emit_activity if on_event is not None else None,
                work_timeout_seconds,
            )
        except (subprocess.TimeoutExpired, _OutputLimitExceeded) as exc:
            elapsed = round(time.monotonic() - started, 3)
            timed_out = isinstance(exc, subprocess.TimeoutExpired)
            if isinstance(exc, _WorkTimeBudgetExpired):
                detail = f"{participant} call exhausted the remaining work time budget ({exc.timeout:.3g}s)"
            elif timed_out:
                detail = f"{participant} call produced no output for {timeout_seconds}s (inactivity timeout)"
            else:
                detail = f"{participant} stdout exceeded {MAX_STDOUT_BYTES} bytes"
            stderr_clean = ""
            timeout_hint = None
            if timed_out:
                raw_stderr = exc.stderr if isinstance(exc.stderr, (bytes, bytearray)) else b""
                stderr_clean = sanitize_diagnostic_text(bytes(raw_stderr).decode("utf-8", errors="replace"))
                timeout_hint = classify_timeout_hint(stderr_clean)
                if timeout_hint:
                    detail += f"; stderr suggests {timeout_hint}"
            partial = (
                parse_output(exc.output.decode("utf-8", errors="replace"), metadata_only=True) if exc.output else {}
            )
            return {
                "ok": False,
                "spawned": True,
                "error_type": "TIMEOUT" if timed_out else "OUTPUT_LIMIT_EXCEEDED",
                "error_message": detail,
                "returncode": -1,
                "elapsed_seconds": elapsed,
                "native_session_id": partial.get("native_session_id", native_session_id),
                "speech_act": None,
                "usage": partial.get("usage"),
                "stderr_redacted": stderr_clean,
                "timeout_hint": timeout_hint,
            }

        elapsed = round(time.monotonic() - started, 3)
        stdout = stdout_b.decode("utf-8", errors="replace")
        stderr = stderr_b.decode("utf-8", errors="replace")
        runner_warnings = windows_sandbox_warnings(participant, stdout, stderr, windows_sandbox)

        last_message_text = (
            tmp_last_msg.read_text(encoding="utf-8", errors="replace")
            if tmp_last_msg and tmp_last_msg.exists()
            else None
        )
        parsed = parse_output(stdout, last_message_text=last_message_text)
        extracted_sid = parsed["native_session_id"]
        usage = parsed.get("usage")

        if proc.returncode != 0 or parsed.get("is_error") or parsed.get("error_messages"):
            stderr_clean = stderr.strip()
            parsed_errs = [e for e in (parsed.get("error_messages") or []) if e]
            # For nonzero exit codes, prefer actual stderr (and non-synthetic parsed errors)
            # over synthetic parse errors caused by empty stdout.
            if proc.returncode != 0:
                synthetic = all_synthetic_parse_errors()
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
                "error_message": redact_captured_text(err_detail)[:1024],
                "returncode": proc.returncode,
                "elapsed_seconds": elapsed,
                "native_session_id": extracted_sid,
                "speech_act": None,
                "usage": usage,
                "stderr_redacted": redact_captured_text(stderr)[:2048],
                "warnings": runner_warnings,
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
                "stderr_redacted": redact_captured_text(stderr)[:2048],
                "warnings": runner_warnings,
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
                "stderr_redacted": redact_captured_text(stderr)[:2048],
                "warnings": runner_warnings,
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
            "warnings": runner_warnings,
        }
    finally:
        stack.close()
        if tmp_last_msg is not None:
            try:
                tmp_last_msg.unlink(missing_ok=True)
            except OSError:
                pass
