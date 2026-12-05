#!/usr/bin/env python3
"""Configurable mock CLI imitating official `agy`, `codex`, and `claude` non-interactive modes for tests."""

from __future__ import annotations

import json
import os
import sys
import time
import uuid
from pathlib import Path


def main() -> int:
    kind = os.environ.get("MOCK_CLI_KIND", "codex")
    args = sys.argv[1:]
    if args == ["--version"]:
        sys.stdout.write(f"mock-{kind} 0.0.0\n")
        return 0

    state_file = Path(os.environ["MOCK_CLI_STATE"])
    prompt_log_dir = Path(os.environ["MOCK_CLI_LOG_DIR"])
    prompt_log_dir.mkdir(parents=True, exist_ok=True)

    stdin_raw = sys.stdin.read()
    stdin_prompt = stdin_raw
    if kind == "agy":
        for line in stdin_raw.splitlines():
            line = line.strip()
            if not line:
                continue
            try:
                msg_obj = json.loads(line)
                if isinstance(msg_obj, dict) and msg_obj.get("event") == "user":
                    content = (msg_obj.get("message") or {}).get("content")
                    if isinstance(content, str):
                        stdin_prompt = content
                        break
            except json.JSONDecodeError:
                pass

    # Load scripted behavior queue or defaults
    cfg = json.loads(state_file.read_text(encoding="utf-8")) if state_file.exists() else {}
    calls = cfg.setdefault("calls", [])
    call_idx = len(calls)

    # Extract resumed session ID from CLI args
    resumed_sid = None
    if kind == "codex":
        if "resume" in args:
            # codex exec ... resume --json ... <SESSION_ID> -
            for idx, tok in enumerate(args):
                if tok == "-" and idx > 0:
                    resumed_sid = args[idx - 1]
                    break
    elif kind == "agy":
        for flag in ("--conversation", "--resume", "-r"):
            if flag in args:
                r_idx = args.index(flag)
                if r_idx + 1 < len(args):
                    resumed_sid = args[r_idx + 1]
                    break
    else:
        if "--resume" in args:
            r_idx = args.index("--resume")
            if r_idx + 1 < len(args):
                resumed_sid = args[r_idx + 1]

    scripted_list = cfg.get("script", [])
    behavior = scripted_list[call_idx] if call_idx < len(scripted_list) else {}

    prompt_file = prompt_log_dir / f"{kind}-call-{call_idx}.txt"
    prompt_file.write_text(stdin_prompt, encoding="utf-8")

    calls.append(
        {
            "kind": kind,
            "args": args,
            "cwd": os.getcwd(),
            "resumed_sid": resumed_sid,
            "prompt_file": str(prompt_file),
            "subcli_env": os.environ.get("ROUNDTABLE_SUBCLI"),
        }
    )
    state_file.write_text(json.dumps(cfg, indent=2), encoding="utf-8")

    for event in behavior.get("stream_events", []):
        print(json.dumps(event), flush=True)
    if behavior.get("stderr_bytes"):
        print("x" * behavior["stderr_bytes"], file=sys.stderr, flush=True)
    if behavior.get("stderr_text"):
        print(behavior["stderr_text"], file=sys.stderr, flush=True)
    if behavior.get("stdout_bytes"):
        sys.stdout.write("x" * behavior["stdout_bytes"])
        sys.stdout.flush()
    if behavior.get("wait_for_file"):
        release = Path(behavior["wait_for_file"])
        deadline = time.monotonic() + 10
        while not release.exists() and time.monotonic() < deadline:
            time.sleep(0.01)

    for name in behavior.get("output_ticks", []):
        stream = sys.stderr if name == "stderr" else sys.stdout
        print(" ", end="", file=stream, flush=True)
        time.sleep(0.6)

    # Optional delay (for timeout or mid-call status tests)
    delay = float(behavior.get("sleep", 0.0))
    if delay > 0:
        time.sleep(delay)

    # Optional recursive invocation attempt (A02)
    if behavior.get("try_recursive_invoke"):
        import subprocess

        sys.path.insert(0, str(Path(__file__).resolve().parent))
        from _support import entrypoint_argv  # isolated `python -I -B roundtable_main.py invoke`

        invoke_sh = behavior["try_recursive_invoke"]
        p = subprocess.run([*entrypoint_argv(invoke_sh), "RT-TEST", "--participant", "claude"], capture_output=True, text=True)
        (prompt_log_dir / f"{kind}-recursive-{call_idx}.json").write_text(
            json.dumps({"rc": p.returncode, "stderr": p.stderr}), encoding="utf-8"
        )

    # Optional file write simulation (for implementer / allowed_paths / partial write tests)
    for rel_path, content in (behavior.get("write_files") or {}).items():
        target = Path(os.getcwd()) / rel_path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(content, encoding="utf-8")

    if behavior.get("exit_code", 0) != 0:
        if behavior.get("stderr"):
            sys.stderr.write(behavior["stderr"] + "\n")
        if behavior.get("stdout"):
            sys.stdout.write(behavior["stdout"] + "\n")
        return int(behavior["exit_code"])

    if behavior.get("raw_stdout") is not None:
        sys.stdout.write(behavior["raw_stdout"])
        return 0

    sid = resumed_sid or behavior.get("session_id") or f"{kind}-sess-{uuid.uuid4().hex[:8]}"

    default_speech = {
        "type": "PROPOSE",
        "summary": f"{kind} turn {call_idx}",
        "content": f"{kind} response for turn {call_idx}",
        "target": None,
        "reply_to": None,
        "evidence": ["README.md:L1"],
        "block_reason": None,
        "unblock_condition": None,
        "requested_action": None,
        "knowledge_updates": [],
        "review": None,
    }
    speech = dict(default_speech, **(behavior.get("speech_act") or {}))
    usage = behavior.get("usage")  # None means unmeasured

    if kind == "codex":
        # Check -o output-last-message path
        out_file = None
        if "-o" in args:
            o_idx = args.index("-o")
            if o_idx + 1 < len(args):
                out_file = Path(args[o_idx + 1])

        events = [
            {"type": "thread.started", "thread_id": sid},
            {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(speech)}},
        ]
        if usage is not None:
            if isinstance(usage, list):
                events.extend(usage)
            else:
                events.append({"type": "turn.completed", "usage": usage})
        else:
            events.append({"type": "turn.completed"})

        for ev in events:
            sys.stdout.write(json.dumps(ev) + "\n")
        if out_file is not None:
            out_file.write_text(json.dumps(speech), encoding="utf-8")
        return 0

    if kind == "agy":
        status = "ERROR" if behavior.get("is_error") else "SUCCESS"
        result_obj: dict[str, object] = {
            "conversation_id": sid,
            "status": status,
            "response": json.dumps(speech),
            "structured_output": speech,
            "num_turns": call_idx + 1,
        }
        if behavior.get("is_error"):
            result_obj["error"] = behavior.get("error", "mock agy error")
        if usage is not None:
            result_obj["usage"] = usage
        if behavior.get("usage_scope"):
            result_obj["usage_scope"] = behavior["usage_scope"]
        print(json.dumps({"event": "init", "conversation_id": sid, "init": {"cwd": os.getcwd(), "permission_mode": "request-review"}}))
        print(json.dumps({"event": "result", "result": result_obj}))
        return 0

    # Claude stream-json output
    payload = {
        "type": "result",
        "session_id": sid,
        "is_error": bool(behavior.get("is_error", False)),
        "result": json.dumps(speech),
        "structured_output": speech,
    }
    if usage is not None:
        payload["usage"] = usage
    if behavior.get("usage_scope"):
        payload["usage_scope"] = behavior["usage_scope"]
    if "stream-json" in args:
        print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}))
    print(json.dumps(payload))
    for event in behavior.get("after_result", []):
        print(json.dumps({"session_id": sid, **event}))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
