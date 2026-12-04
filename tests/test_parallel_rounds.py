"""Regression tests for opt-in repeated parallel discussion rounds (step --execute --parallel-round)."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import unittest
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from unittest import mock

from tests._support import HermeticUnitTestCase, init_hermetic_git_repo, make_executable_script, make_mock_cli

from roundtable_rt import parallel_rounds
from roundtable_rt.cli_runner import run_sub_cli
from roundtable_rt.constants import active_participants
from roundtable_rt.engine import (
    get_status,
    init_session,
    invoke_participant,
    record_entry,
    record_test_result,
    recover_session,
    run_test_command,
    step_session,
    transition_phase,
)
from roundtable_rt.storage import (
    append_transcript_entry,
    atomic_write_json,
    read_json,
    read_transcript,
    state_path,
    validate_state_schema,
)

# Deterministic fixture child: records its prompt and argv, signals readiness, refuses to answer
# until the peer of the same round is also running (a sequential launch would time out with exit 3),
# and can hold its answer until the peer has finished (reverse arrival).
FIXTURE_CHILD = r'''
import json, os, sys, time, uuid
from pathlib import Path

kind = os.environ["FX_KIND"]
args = sys.argv[1:]
if args == ["--version"]:
    print(f"fixture-{kind} 0.0.0")
    sys.exit(0)
ctl = Path(os.environ["FX_DIR"])
peer = os.environ["FX_PEER"]
prompt = sys.stdin.read()
n = len(list(ctl.glob(f"{kind}-prompt-*.txt")))
(ctl / f"{kind}-prompt-{n}.txt").write_text(prompt, encoding="utf-8")
(ctl / f"{kind}-args-{n}.json").write_text(json.dumps(args), encoding="utf-8")
(ctl / f"{kind}-ready-{n}").write_text("1", encoding="utf-8")


def wait_for(name):
    deadline = time.monotonic() + 20
    while not (ctl / name).exists():
        if time.monotonic() > deadline:
            sys.stderr.write(f"fixture {kind}: {name} never appeared\n")
            sys.exit(3)
        time.sleep(0.01)


wait_for(f"{peer}-ready-{n}")
if os.environ.get("FX_HOLD") == "1":
    wait_for(f"{peer}-done-{n}")

resumed = None
if kind == "codex" and "resume" in args:
    for idx, tok in enumerate(args):
        if tok == "-" and idx > 0:
            resumed = args[idx - 1]
elif kind == "claude" and "--resume" in args:
    resumed = args[args.index("--resume") + 1]
sid = resumed or f"{kind}-native-{uuid.uuid4().hex[:8]}"
speech = {
    "type": "PROPOSE", "summary": f"{kind} round reply {n}", "content": f"{kind} PEER-REPLY-{n}",
    "target": None, "reply_to": None, "evidence": ["README.md:L1"], "block_reason": None,
    "unblock_condition": None, "requested_action": None, "knowledge_updates": [], "review": None,
}
if kind == "codex":
    for event in (
        {"type": "thread.started", "thread_id": sid},
        {"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(speech)}},
        {"type": "turn.completed"},
    ):
        sys.stdout.write(json.dumps(event) + "\n")
    if "-o" in args:
        Path(args[args.index("-o") + 1]).write_text(json.dumps(speech), encoding="utf-8")
else:
    if "stream-json" in args:
        print(json.dumps({"type": "system", "subtype": "init", "session_id": sid}))
    print(json.dumps({"type": "result", "session_id": sid, "is_error": False,
                      "result": json.dumps(speech), "structured_output": speech}))
sys.stdout.flush()
(ctl / f"{kind}-done-{n}").write_text("1", encoding="utf-8")
'''


def _ok(participant: str, content: str, kind: str = "PROPOSE", **extra):
    return {
        "ok": True, "spawned": True, "native_session_id": f"{participant}-sid", "elapsed_seconds": 0.1,
        "usage": None,
        "speech_act": {"type": kind, "summary": f"{participant} {kind}", "content": content, **extra},
    }


class ParallelRoundTests(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "parallel-repo")

    def start(self, **options):
        options.setdefault("participants", "codex,claude")
        options.setdefault("host", "codex")
        return init_session(repo=str(self.repo), title="Parallel rounds", agenda="Compare approaches", **options)["session_id"]

    def state(self, sid):
        return read_json(state_path(sid))

    def run_round(self, sid, briefing=None, retry=False):
        return step_session(sid, execute=True, parallel_round=True, briefing=briefing, retry_round=retry)["parallel_round"]

    def participant_entries(self, sid):
        return [e for e in read_transcript(sid) if e.get("role") == "participant"]

    # -- real child processes -------------------------------------------------------------------

    def test_two_real_rounds_overlap_commit_in_member_order_and_share_the_briefing(self) -> None:
        sid = self.start()
        members = active_participants(self.state(sid))
        self.assertEqual(len(members), 2)
        ctl = self.tmp / "fixture-ctl"
        ctl.mkdir()
        script = self.tmp / "fixture_child.py"
        script.write_text(FIXTURE_CHILD, encoding="utf-8")
        for member, peer in ((members[0], members[1]), (members[1], members[0])):
            env = {"FX_KIND": member, "FX_PEER": peer, "FX_DIR": str(ctl),
                   # The first member in commit order answers last (reverse arrival).
                   "FX_HOLD": "1" if member == members[0] else "0"}
            os.environ[f"ROUNDTABLE_{member.upper()}_BIN"] = str(make_mock_cli(self.tmp / f"fx-{member}.sh", env, script))

        briefings = ["ROUND-ONE BRIEFING " + "alpha " * 200, "ROUND-TWO BRIEFING synthesized " + "beta " * 200]
        for n, briefing in enumerate(briefings):
            with self.subTest(round=n + 1):
                res = self.run_round(sid, briefing)
                self.assertTrue(res["ok"], res)
                self.assertEqual(res["round_status"], "complete")
                self.assertEqual([m["participant"] for m in res["members"]], members)
                seqs = [m["seq"] for m in res["members"]]
                self.assertEqual(seqs, sorted(seqs))
                # Reverse arrival: the later member finished before the first one answered.
                self.assertTrue((ctl / f"{members[1]}-done-{n}").exists())
                for member, peer in ((members[0], members[1]), (members[1], members[0])):
                    prompt = (ctl / f"{member}-prompt-{n}.txt").read_text(encoding="utf-8")
                    self.assertIn(briefing, prompt)
                    self.assertNotIn(f"{peer} PEER-REPLY-{n}", prompt)
                    if n == 1:
                        self.assertIn(f"{peer} PEER-REPLY-0", prompt)
                        self.assertNotIn(briefings[0], prompt)

        # Each participant resumed its own native session in round two.
        state = self.state(sid)
        for member in members:
            args = json.loads((ctl / f"{member}-args-1.json").read_text(encoding="utf-8"))
            self.assertIn(state["participants"][member]["native_session_id"], args)
            self.assertEqual(state["usage"]["participants"][member]["succeeded"], 2)
            self.assertEqual(state["usage"]["participants"][member]["attempts"], 2)
        self.assertEqual(state["schema_version"], 4)
        self.assertIsNone(state["active_call"])
        self.assertEqual(state["blind_rounds"]["ended_reason"], "parallel_round")
        self.assertEqual([e["meta"]["parallel_round"] for e in self.participant_entries(sid)], [1, 1, 2, 2])
        self.assertEqual(get_status(sid)["parallel_round"]["status"], "complete")
        self.assertEqual([h["round"] for h in state["parallel_round"]["history"]], [1])
        # v4 sessions fail closed on a v3-only runtime.
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_STATE_SCHEMA"):
            validate_state_schema(state, max_version=3)

    def test_runner_cancel_event_terminates_a_running_child(self) -> None:
        sleeper = make_executable_script(
            self.tmp / "bin-sleep.sh",
            "#!/usr/bin/env bash\ncat >/dev/null\nsleep 30\n",
            windows_python="import sys, time\nsys.stdin.read()\ntime.sleep(30)\n",
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(sleeper)
        cancel = threading.Event()
        threading.Timer(0.5, cancel.set).start()
        started = time.monotonic()
        res = run_sub_cli("codex", str(self.repo), "read-only", "hi", 25, cancel_event=cancel)
        self.assertEqual((res["ok"], res["spawned"], res["error_type"]), (False, True, "CANCELLED"))
        self.assertLess(time.monotonic() - started, 15)
        early = run_sub_cli("codex", str(self.repo), "read-only", "hi", 25, cancel_event=cancel)
        self.assertEqual((early["spawned"], early["error_type"]), (False, "CANCELLED"))

    def test_runner_enforces_the_absolute_deadline_after_spawn_and_setup(self) -> None:
        sleeper = make_executable_script(
            self.tmp / "bin-sleep-deadline.sh",
            "#!/usr/bin/env bash\ncat >/dev/null\nsleep 30\n",
            windows_python="import sys, time\nsys.stdin.read()\ntime.sleep(30)\n",
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(sleeper)
        # 1) The per-call timeout is generous, but the absolute deadline caps the stream wait.
        started = time.monotonic()
        res = run_sub_cli("codex", str(self.repo), "read-only", "hi", 25, deadline_monotonic=time.monotonic() + 1.0)
        self.assertEqual((res["ok"], res["spawned"], res["error_type"]), (False, True, "TIMEOUT"))
        self.assertLess(time.monotonic() - started, 15)

        # 2) Setup/callback delay past the deadline: the child is killed before any prompt is sent.
        deadline = time.monotonic() + 0.2
        res = run_sub_cli(
            "codex", str(self.repo), "read-only", "hi", 25,
            on_spawn=lambda _pid: time.sleep(0.5), deadline_monotonic=deadline,
        )
        self.assertEqual((res["spawned"], res["error_type"]), (True, "TIMEOUT"))
        self.assertIn("before the prompt was sent", res["error_message"])

    # -- gates and rejection before spawn ---------------------------------------------------------

    def test_rejects_before_any_spawn_or_reservation(self) -> None:
        cases = [
            ({}, None, "BRIEFING_REQUIRED"),
            ({}, "x" * 200_000, "BRIEFING_DOES_NOT_FIT"),
            ({"blind_rounds": 0, "limits_override": {"max_discussion_calls": 1}}, "Brief", "BATCH_EXCEEDS_BUDGET"),
        ]
        for options, briefing, code in cases:
            with self.subTest(code=code), mock.patch.object(parallel_rounds, "run_sub_cli") as runner:
                sid = self.start(**options)
                before = self.state(sid)
                res = self.run_round(sid, briefing)
                runner.assert_not_called()
                self.assertEqual((res["rejected"], res["error_type"]), (True, code))
                after = self.state(sid)
                self.assertEqual(after["usage"]["total_calls_attempted"], before["usage"]["total_calls_attempted"])
                self.assertEqual(after["schema_version"], 3)
                self.assertIsNone(after["active_call"])
        with self.assertRaisesRegex(ValueError, "requires --execute"):
            step_session(sid, parallel_round=True, briefing="x")
        with self.assertRaisesRegex(ValueError, "require --parallel-round"):
            step_session(sid, execute=True, briefing="x")

    # -- failures, retry, suppression ------------------------------------------------------------

    def test_partial_failure_retries_only_missing_member_on_the_frozen_round(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))
        calls: list[tuple[str, str]] = []

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            calls.append((kw["participant"], kw["prompt_text"]))
            if kw["participant"] == first and len(calls) <= 2:
                return {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                        "elapsed_seconds": 1.0, "usage": None, "native_session_id": None}
            return _ok(kw["participant"], f"{kw['participant']} ANSWER")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "FROZEN BRIEFING")
            self.assertFalse(res["ok"])
            self.assertEqual((res["round_status"], res["missing"]), ("open", [first]))
            self.assertIn("--retry-round", res["retry_command"])
            self.assertTrue(self.state(sid)["participants"][first]["needs_recovery"])
            self.assertEqual(self.run_round(sid, "new", retry=True)["error_type"], "BRIEFING_NOT_ALLOWED")
            retry = self.run_round(sid, retry=True)
        self.assertTrue(retry["ok"])
        self.assertEqual(retry["round_status"], "complete")
        self.assertEqual([c[0] for c in calls[2:]], [first])
        retry_prompt = calls[2][1]
        self.assertIn("FROZEN BRIEFING", retry_prompt)
        self.assertNotIn(f"{second} ANSWER", retry_prompt)
        usage = self.state(sid)["usage"]["participants"]
        self.assertEqual((usage[first]["attempts"], usage[first]["failed"], usage[first]["succeeded"]), (2, 1, 1))
        self.assertEqual((usage[second]["attempts"], usage[second]["succeeded"]), (1, 1))

    def test_policy_rejection_retries_with_a_fresh_native_session(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))
        preset = self.state(sid)
        preset["participants"][first]["native_session_id"] = "previous-session"
        atomic_write_json(state_path(sid), preset)

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            member = kw["participant"]
            target = "not-a-participant" if member == first else None
            return _ok(member, "Reply", target=target)

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            result = self.run_round(sid, "Brief")
        rejected = next(m for m in result["members"] if m["participant"] == first)
        self.assertEqual(rejected["error_type"], "POLICY_VALIDATION_FAILED")
        participant = self.state(sid)["participants"][first]
        self.assertEqual(participant["native_session_id"], f"{first}-sid")
        self.assertTrue(participant["needs_recovery"])
        self.assertEqual([e["speaker"] for e in self.participant_entries(sid)], [second])

        with mock.patch.object(parallel_rounds, "run_sub_cli", return_value=_ok(first, "Fixed")) as retry:
            self.assertTrue(self.run_round(sid, retry=True)["ok"])
        retry.assert_called_once()
        self.assertEqual(retry.call_args.kwargs["participant"], first)
        self.assertIsNone(retry.call_args.kwargs["native_session_id"])
        self.assertEqual([e["speaker"] for e in self.participant_entries(sid)], [second, first])

    def test_schema_rejection_retries_with_a_fresh_native_session(self) -> None:
        sid = self.start()
        preset = self.state(sid)
        first, second = active_participants(preset)
        preset["participants"][first]["native_session_id"] = "previous-session"
        atomic_write_json(state_path(sid), preset)

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                self.assertEqual(kw["native_session_id"], "previous-session")
                return {
                    "ok": False, "spawned": True, "error_type": "SCHEMA_VALIDATION_FAILED",
                    "error_message": "Invalid speech act", "elapsed_seconds": 0.1,
                    "native_session_id": "schema-rejected-session", "usage": None,
                }
            return _ok(second, "Reply")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            result = self.run_round(sid, "Brief")
        rejected = next(member for member in result["members"] if member["participant"] == first)
        self.assertEqual(rejected["error_type"], "SCHEMA_VALIDATION_FAILED")
        participant = self.state(sid)["participants"][first]
        self.assertEqual(participant["native_session_id"], "schema-rejected-session")
        self.assertTrue(participant["needs_recovery"])

        with mock.patch.object(parallel_rounds, "run_sub_cli", return_value=_ok(first, "Fixed")) as retry:
            self.assertTrue(self.run_round(sid, retry=True)["ok"])
        retry.assert_called_once()
        self.assertEqual(retry.call_args.kwargs["participant"], first)
        self.assertIsNone(retry.call_args.kwargs["native_session_id"])

    def test_unlaunched_failure_is_refunded_and_pauses(self) -> None:
        sid = self.start()
        preset = self.state(sid)
        first, _ = active_participants(preset)
        preset["participants"][first]["native_session_id"] = "previous-session"
        atomic_write_json(state_path(sid), preset)

        def runner(**kw):
            if kw["participant"] == first:
                return {"ok": False, "spawned": False, "error_type": "CLI_UNAVAILABLE", "error_message": "missing",
                        "elapsed_seconds": 0.0, "usage": None}
            kw["on_spawn"](os.getpid())
            return _ok(kw["participant"], "fine")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "Brief")
        state = self.state(sid)
        self.assertEqual(state["usage"]["participants"][first]["attempts"], 0)
        self.assertEqual(state["usage"]["total_calls_attempted"], 1)
        self.assertEqual(state["participants"][first]["native_session_id"], "previous-session")
        self.assertFalse(state["participants"][first]["needs_recovery"])
        self.assertEqual(state["status"], "paused")
        self.assertEqual(res["missing"], [first])

    def test_user_input_during_batch_suppresses_staged_replies_and_gates_conflicts(self) -> None:
        sid = self.start()
        members = active_participants(self.state(sid))
        conflicts: list[str] = []
        barrier = threading.Barrier(len(members), timeout=10)

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            barrier.wait()
            if kw["participant"] == members[0]:
                for attempt in (
                    lambda: invoke_participant(sid, members[1], "participant"),
                    lambda: transition_phase(sid, "decide"),
                ):
                    try:
                        attempt()
                    except RuntimeError as exc:
                        conflicts.append(str(exc).split(":")[0])
                record_entry(sid, "user", "user", "USER_INPUT", "Change of plan", "Stop and rethink")
            barrier.wait()
            return _ok(kw["participant"], "STALE ANSWER")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "Brief")
        self.assertEqual(conflicts, ["CALL_IN_PROGRESS", "CALL_IN_PROGRESS"])
        self.assertEqual((res["round_status"], res["closed_reason"]), ("closed", "user_input"))
        self.assertTrue(all(m.get("suppressed") for m in res["members"]))
        self.assertEqual(self.participant_entries(sid), [])
        state = self.state(sid)
        for member in members:
            self.assertTrue(state["participants"][member]["needs_recovery"])
            self.assertEqual(state["usage"]["participants"][member]["failed"], 1)
        self.assertIsNone(state["active_call"])
        with mock.patch.object(parallel_rounds, "run_sub_cli") as runner_mock:
            self.assertEqual(self.run_round(sid, retry=True)["error_type"], "NO_OPEN_ROUND")
            runner_mock.assert_not_called()

    def test_block_commits_through_blocker_and_gates_the_next_round(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                return _ok(first, "Unsafe", kind="BLOCK", block_reason="Risk", unblock_condition="Mitigate")
            return _ok(second, "LATER ANSWER")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "Brief")
            self.assertEqual((res["round_status"], res["closed_reason"]), ("closed", "block"))
            self.assertEqual([e["speaker"] for e in self.participant_entries(sid)], [first])
            self.assertTrue(res["members"][1]["suppressed"])
            self.assertEqual(self.run_round(sid, "Next")["error_type"], "UNRESOLVED_BLOCK")

    def test_retry_waits_for_host_actions_queued_by_a_committed_peer(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))
        calls: list[str] = []

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            calls.append(kw["participant"])
            if kw["participant"] == first:
                return {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                        "elapsed_seconds": 1.0, "usage": None}
            return _ok(second, "Please run the suite", kind="REQUEST_TOOL", requested_action="Run tests")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = step_session(sid, execute=True, parallel_round=True, briefing="Brief")["parallel_round"]
            self.assertEqual(res["missing"], [first])
            retry = self.run_round(sid, retry=True)
        self.assertEqual((retry["rejected"], retry["error_type"]), (True, "PENDING_HOST_ACTION"))
        self.assertEqual(len(calls), 2)
        self.assertNotIn("--retry-round", step_session(sid)["suggested_command"] or "")
        self.assertEqual(self.state(sid)["parallel_round"]["status"], "open")

    def test_retry_after_intervening_entry_closes_the_round_as_stale(self) -> None:
        sid = self.start()
        first, _ = active_participants(self.state(sid))

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                return {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                        "elapsed_seconds": 1.0, "usage": None}
            return _ok(kw["participant"], "ok")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            self.run_round(sid, "Brief")
            record_entry(sid, "user", "user", "USER_INPUT", "New info", "Something changed")
            res = self.run_round(sid, retry=True)
        self.assertEqual(res["error_type"], "ROUND_STALE")
        self.assertEqual(self.state(sid)["parallel_round"]["status"], "closed")

    def test_cancellation_stops_workers_suppresses_replies_and_settles_charges(self) -> None:
        sid = self.start()
        preset = self.state(sid)
        for member in active_participants(preset):
            preset["participants"][member]["native_session_id"] = f"{member}-known"
        atomic_write_json(state_path(sid), preset)
        spawned = threading.Event()
        count_lock = threading.Lock()
        launched: list[str] = []

        class InterruptingExecutor(ThreadPoolExecutor):
            def submit(self, fn, *args, **kwargs):
                future = super().submit(fn, *args, **kwargs)

                def interrupted(timeout=None):
                    spawned.wait(5)
                    raise KeyboardInterrupt

                future.result = interrupted
                return future

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            with count_lock:
                launched.append(kw["participant"])
                if len(launched) == 2:
                    spawned.set()  # Interrupt the host only once every member is running.
            kw["cancel_event"].wait(10)
            return {"ok": False, "spawned": True, "error_type": "CANCELLED", "error_message": "cancelled",
                    "elapsed_seconds": 0.2, "usage": None}

        with (
            mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner),
            mock.patch.object(parallel_rounds, "ThreadPoolExecutor", InterruptingExecutor),
            self.assertRaises(KeyboardInterrupt),
        ):
            self.run_round(sid, "Brief")
        state = self.state(sid)
        self.assertIsNone(state["active_call"])
        self.assertEqual(state["parallel_round"]["closed_reason"], "cancelled")
        self.assertEqual(self.participant_entries(sid), [])
        for member in active_participants(state):
            self.assertEqual(state["usage"]["participants"][member]["attempts"], 1)
            self.assertEqual(state["usage"]["participants"][member]["failed"], 1)
            # A cancelled launched turn may linger in the known provider session.
            self.assertEqual(state["participants"][member]["native_session_id"], f"{member}-known")
            self.assertTrue(state["participants"][member]["needs_recovery"])

    def test_executor_construction_failure_settles_the_reservation(self) -> None:
        sid = self.start()
        live_before = set(parallel_rounds._LIVE_BATCHES)
        with (
            mock.patch.object(parallel_rounds, "ThreadPoolExecutor", side_effect=RuntimeError("executor failed")),
            self.assertRaisesRegex(RuntimeError, "executor failed"),
        ):
            self.run_round(sid, "Brief")
        state = self.state(sid)
        self.assertIsNone(state["active_call"])
        self.assertIsNone(state["parallel_round"]["batch"])
        self.assertEqual(state["parallel_round"]["closed_reason"], "cancelled")
        self.assertEqual(state["usage"]["total_calls_attempted"], 0)
        self.assertEqual(parallel_rounds._LIVE_BATCHES, live_before)

    def test_partial_submission_failure_cancels_and_joins_the_started_worker(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))
        live_before = set(parallel_rounds._LIVE_BATCHES)
        started = threading.Event()
        cancelled = threading.Event()

        class PartiallySubmittingExecutor(ThreadPoolExecutor):
            def submit(self, fn, session_id, plan, member, *args):
                if member == second:
                    if not started.wait(10):
                        raise AssertionError("first worker did not start")
                    raise RuntimeError("submit failed")
                return super().submit(fn, session_id, plan, member, *args)

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            started.set()
            if kw["cancel_event"].wait(10):
                cancelled.set()
            return _ok(kw["participant"], "Suppressed reply")

        with (
            mock.patch.object(parallel_rounds, "ThreadPoolExecutor", PartiallySubmittingExecutor),
            mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner),
            self.assertRaisesRegex(RuntimeError, "submit failed"),
        ):
            self.run_round(sid, "Brief")
        self.assertTrue(cancelled.is_set())
        state = self.state(sid)
        self.assertIsNone(state["active_call"])
        self.assertIsNone(state["parallel_round"]["batch"])
        self.assertEqual(parallel_rounds._LIVE_BATCHES, live_before)
        self.assertEqual(state["parallel_round"]["closed_reason"], "cancelled")
        self.assertEqual(self.participant_entries(sid), [])
        self.assertEqual(state["usage"]["participants"][first]["attempts"], 1)
        self.assertEqual(state["usage"]["participants"][second]["attempts"], 0)

    # -- crash recovery -------------------------------------------------------------------------

    def test_crash_recovery_reconciles_by_invocation_without_duplicates_and_is_repeatable(self) -> None:
        sid = self.start()
        plan = parallel_rounds._reserve(sid, "Brief", False, "")
        first, second = plan["members"]
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()

        state = self.state(sid)
        batch = state["parallel_round"]["batch"]
        for member in (first, second):
            batch["slots"][member].update(pid=os.getpid(), state="launched")
        atomic_write_json(state_path(sid), state)
        live = recover_session(sid)
        self.assertTrue(live["in_progress"])

        state = self.state(sid)
        batch = state["parallel_round"]["batch"]
        batch["host_pid"] = dead.pid
        state["active_call"]["host_pid"] = dead.pid
        for member in (first, second):
            batch["slots"][member]["pid"] = dead.pid
        batch["slots"][second]["native_session_id"] = f"{second}-known"
        atomic_write_json(state_path(sid), state)
        slot = batch["slots"][first]
        append_transcript_entry(sid, {
            "invocation_id": slot["invocation_id"], "speaker": first, "role": "participant",
            "session_generation": slot["session_generation"], "type": "PROPOSE", "summary": "Committed before crash",
            "content": "Committed before crash", "evidence": [], "knowledge_updates": [], "effects": True,
            "meta": {"native_session_id": f"{first}-sid", "elapsed_seconds": 1.0, "parallel_round": 1},
        })

        first_recovery = recover_session(sid)
        self.assertFalse(first_recovery["in_progress"])
        state = self.state(sid)
        usage = state["usage"]["participants"]
        self.assertEqual((usage[first]["succeeded"], usage[first]["failed"]), (1, 0))
        self.assertEqual((usage[second]["succeeded"], usage[second]["failed"]), (0, 1))
        self.assertEqual(state["participants"][first]["native_session_id"], f"{first}-sid")
        self.assertFalse(state["participants"][first]["needs_recovery"])
        # The interrupted launched slot resumes from a fresh session, not its possibly stale turn.
        self.assertEqual(state["participants"][second]["native_session_id"], f"{second}-known")
        self.assertTrue(state["participants"][second]["needs_recovery"])
        self.assertIsNone(state["active_call"])
        self.assertEqual(state["parallel_round"]["status"], "open")
        self.assertEqual(len(self.participant_entries(sid)), 1)

        recover_session(sid)
        self.assertEqual(self.state(sid)["usage"], state["usage"])
        self.assertEqual(len(self.participant_entries(sid)), 1)

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=lambda **kw: (kw["on_spawn"](os.getpid()), _ok(kw["participant"], "late"))[1]) as runner:
            retry = self.run_round(sid, retry=True)
        self.assertEqual([c.kwargs["participant"] for c in runner.call_args_list], [second])
        self.assertEqual(retry["round_status"], "complete")

    def test_recovery_prompt_in_a_parallel_round_never_reads_late_host_files(self) -> None:
        sid = self.start(blind_rounds=0)
        record_entry(sid, "codex", "participant", "PROPOSE", "Early", "Early visible proposal")
        state = self.state(sid)
        transcript = read_transcript(sid)
        member = "claude"
        state["participants"][member].update(native_session_id=None, needs_recovery=True, cursor=1)
        state["summary_watermark_seq"] = state["last_seq"]
        sdir = state_path(sid).parent
        for name in ("summary.md", "decision.md", "knowledge.md"):
            (sdir / name).write_text(f"LATE-{name}-WRITTEN-AFTER-CUTOFF", encoding="utf-8")
        frozen = {"round": 1, "briefing": "FROZEN BRIEF", "cutoff_seq": state["last_seq"], "cutoff_k_seq": 0}

        from roundtable_rt.prompts import build_participant_prompt

        baseline = build_participant_prompt(state, transcript, member, "participant", "read-only")
        self.assertEqual(baseline["call_kind"], "recovery")
        self.assertIn("LATE-summary.md", baseline["prompt"])  # Sequential recovery still uses them.
        package = build_participant_prompt(state, transcript, member, "participant", "read-only", parallel_round=frozen)
        self.assertEqual(package["call_kind"], "recovery")
        self.assertEqual(package["delta_start_cursor"], 0)
        self.assertIn("Early visible proposal", package["prompt"])
        self.assertIn("FROZEN BRIEF", package["prompt"])
        for name in ("summary.md", "decision.md", "knowledge.md"):
            self.assertNotIn(f"LATE-{name}", package["prompt"])

    def test_shared_deadline_refunds_unstarted_and_charges_late_launches(self) -> None:
        # Deterministic fake clock: the deadline is pinned when the budget is measured, then the
        # clock jumps past it either before the workers start or between spawn and prompt delivery.
        real_reserve = parallel_rounds._reserve
        for phase, expect_spawned in (("before_launch", False), ("after_spawn", True)):
            with self.subTest(phase=phase):
                sid = self.start()
                clock = [1000.0]
                plans: list[dict] = []
                seen: list[tuple[int, float]] = []
                launched = threading.Barrier(2, timeout=10)

                def reserve(*args, _phase=phase):
                    plan = real_reserve(*args)
                    plans.append(plan)
                    if _phase == "before_launch":
                        clock[0] += 100_000
                    return plan

                def runner(**kw):
                    seen.append((kw["timeout_seconds"], kw["deadline_monotonic"]))
                    launched.wait()  # Both members passed the pre-launch check before time jumps.
                    clock[0] += 100_000
                    kw["on_spawn"](os.getpid())  # Raises once the shared deadline has passed.
                    return _ok(kw["participant"], "too late")

                with (
                    mock.patch.object(parallel_rounds, "_monotonic", side_effect=lambda: clock[0]),
                    mock.patch.object(parallel_rounds, "_reserve", side_effect=reserve),
                    mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner) as run_mock,
                ):
                    res = self.run_round(sid, "Brief")
                plan = plans[0]
                self.assertEqual(plan["deadline_monotonic"], 1000.0 + plan["timeout"])
                self.assertEqual({m["error_type"] for m in res["members"]}, {"DEADLINE_EXCEEDED"})
                self.assertEqual(run_mock.called, expect_spawned)
                for timeout_seconds, deadline in seen:
                    self.assertEqual(deadline, plan["deadline_monotonic"])
                    self.assertLessEqual(timeout_seconds, plan["timeout"])
                state = self.state(sid)
                self.assertEqual(self.participant_entries(sid), [])
                for member in active_participants(state):
                    usage = state["usage"]["participants"][member]
                    self.assertEqual((usage["attempts"], usage["failed"]), (1, 1) if expect_spawned else (0, 0))

    def test_status_suggests_retry_only_while_the_open_round_is_still_current(self) -> None:
        sid = self.start()
        first, _ = active_participants(self.state(sid))

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                return {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                        "elapsed_seconds": 1.0, "usage": None}
            return _ok(kw["participant"], "ok")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = step_session(sid, execute=True, parallel_round=True, briefing="Brief")
        retry = f"roundtable step {sid} --execute --parallel-round --retry-round"
        self.assertEqual(res["suggested_command"], retry)
        self.assertEqual(step_session(sid)["suggested_command"], retry)
        record_entry(sid, "user", "user", "USER_INPUT", "New info", "Something changed")
        self.assertNotIn("--retry-round", step_session(sid)["suggested_command"] or "")

    # -- review #26 regressions --------------------------------------------------------------------

    def _crashed_batch(self, sid):
        """Reserve a batch, then make its owner look dead (as after a host crash)."""
        plan = parallel_rounds._reserve(sid, "Brief", False, "")
        dead = subprocess.Popen([sys.executable, "-c", "pass"])
        dead.wait()
        state = self.state(sid)
        state["parallel_round"]["batch"]["host_pid"] = dead.pid
        state["active_call"]["host_pid"] = dead.pid
        atomic_write_json(state_path(sid), state)
        return plan, dead.pid

    def test_crash_after_batch_block_append_fences_host_appends_until_recovery(self) -> None:
        sid = self.start()
        plan, dead_pid = self._crashed_batch(sid)
        first, second = plan["members"]
        state = self.state(sid)
        for member in (first, second):
            state["parallel_round"]["batch"]["slots"][member].update(pid=dead_pid, state="launched")
        atomic_write_json(state_path(sid), state)
        slot = state["parallel_round"]["batch"]["slots"][first]
        # The batch appended a BLOCK, then died before saving state.
        append_transcript_entry(sid, {
            "invocation_id": slot["invocation_id"], "speaker": first, "role": "participant",
            "session_generation": slot["session_generation"], "type": "BLOCK", "summary": "Unsafe",
            "content": "Unsafe", "block_reason": "Risk", "unblock_condition": "Mitigate", "evidence": [],
            "knowledge_updates": [], "effects": True,
            "meta": {"native_session_id": f"{first}-sid", "elapsed_seconds": 1.0, "parallel_round": 1,
                     "visible_upper_seq": slot["upper_seq"]},
        })
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_REQUIRED"):
            record_entry(sid, "user", "user", "USER_INPUT", "Late", "Late input")
        # Test-result paths also append and must not advance the effects watermark past the BLOCK.
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_REQUIRED"):
            run_test_command(sid, "true")
        with self.assertRaisesRegex(RuntimeError, "RECOVERY_REQUIRED"):
            record_test_result(sid, "manual check", "pass")
        self.assertEqual([e["type"] for e in read_transcript(sid)][-1], "BLOCK")

        recover_session(sid)
        state = self.state(sid)
        self.assertTrue([b for b in state["blocks"] if not b.get("resolved")])
        self.assertEqual(state["parallel_round"]["closed_reason"], "block")
        with mock.patch.object(parallel_rounds, "run_sub_cli") as runner:
            self.assertEqual(self.run_round(sid, "Next")["error_type"], "UNRESOLVED_BLOCK")
            runner.assert_not_called()
        record_entry(sid, "user", "user", "USER_INPUT", "After recovery", "Accepted now")

    def test_step_and_next_turn_are_host_only_before_reading_file_args(self) -> None:
        import io
        from contextlib import redirect_stderr

        from roundtable_rt.cli import main as cli_main

        sid = self.start()
        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        missing = str(self.tmp / "never-read.md")
        for argv in (
            ["step", sid],
            ["next-turn", sid],
            ["step", sid, "--execute", "--parallel-round", "--briefing-file", missing],
        ):
            with self.subTest(argv=argv[0:2]):
                err = io.StringIO()
                with redirect_stderr(err):
                    self.assertEqual(cli_main(argv), 1)
                self.assertIn("HOST_ONLY", err.getvalue())

    def test_sequential_call_closes_an_open_parallel_round(self) -> None:
        sid = self.start()
        first, _ = active_participants(self.state(sid))

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                return {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                        "elapsed_seconds": 1.0, "usage": None}
            return _ok(kw["participant"], "ok")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            self.assertEqual(self.run_round(sid, "Brief")["round_status"], "open")
        before = len(read_transcript(sid))
        failed = {"ok": False, "spawned": True, "error_type": "TIMEOUT", "error_message": "slow",
                  "elapsed_seconds": 1.0, "usage": None}
        with mock.patch("roundtable_rt.engine.run_sub_cli", return_value=failed):
            self.assertFalse(invoke_participant(sid, first, "participant")["ok"])
        self.assertEqual(len(read_transcript(sid)), before)  # Nothing new in the transcript...
        pr = self.state(sid)["parallel_round"]
        self.assertEqual((pr["status"], pr["closed_reason"]), ("closed", "sequential_call"))
        with mock.patch.object(parallel_rounds, "run_sub_cli") as runner_mock:
            self.assertEqual(self.run_round(sid, retry=True)["error_type"], "NO_OPEN_ROUND")  # ...yet no retry.
            runner_mock.assert_not_called()

    def test_recovery_charges_journaled_launch_intent_and_refunds_only_unlaunched(self) -> None:
        sid = self.start()
        plan, _ = self._crashed_batch(sid)
        first, second = plan["members"]
        state = self.state(sid)
        state["parallel_round"]["batch"]["slots"][first]["state"] = "launching"  # Crash before PID registration.
        atomic_write_json(state_path(sid), state)
        recover_session(sid)
        usage = self.state(sid)["usage"]
        self.assertEqual((usage["participants"][first]["attempts"], usage["participants"][first]["failed"]), (1, 1))
        self.assertEqual((usage["participants"][second]["attempts"], usage["participants"][second]["failed"]), (0, 0))
        self.assertEqual(usage["total_calls_attempted"], 1)

    def test_launch_intent_is_journaled_before_the_runner_is_called(self) -> None:
        sid = self.start()
        observed: list[str] = []

        def runner(**kw):
            observed.append(self.state(sid)["parallel_round"]["batch"]["slots"][kw["participant"]]["state"])
            kw["on_spawn"](os.getpid())
            return _ok(kw["participant"], "ok")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            self.assertTrue(self.run_round(sid, "Brief")["ok"])
        self.assertEqual(observed, ["launching", "launching"])

    def test_replies_consume_only_visible_queue_items_and_user_questions_gate_rounds(self) -> None:
        sid = self.start()
        first, second = active_participants(self.state(sid))

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == first:
                return _ok(first, f"What does {second} think?", kind="QUESTION", target=second)
            return _ok(second, "Should we ship?", kind="QUESTION", target="user")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "Brief")
        self.assertTrue(res["ok"])
        question_seq = res["members"][0]["seq"]
        queue = self.state(sid)["queue"]
        # The later member never saw the QUESTION, so its own reply must not consume it.
        self.assertIn((second, question_seq), [(q.get("speaker"), q.get("ref_seq")) for q in queue])
        with mock.patch.object(parallel_rounds, "run_sub_cli") as runner_mock:
            self.assertEqual(self.run_round(sid, "Next")["error_type"], "PENDING_USER_QUESTION")
            runner_mock.assert_not_called()

    def test_cancel_kills_descendants_after_the_launcher_exits(self) -> None:
        orphaning = make_executable_script(
            self.tmp / "bin-orphan.sh",
            "#!/usr/bin/env bash\ncat >/dev/null\nsleep 30 &\nexit 0\n",
            windows_python=(
                "import subprocess, sys\nsys.stdin.read()\n"
                "subprocess.Popen([sys.executable, '-c', 'import time; time.sleep(30)'], stdout=sys.stdout)\n"
            ),
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(orphaning)
        cancel = threading.Event()
        threading.Timer(1.0, cancel.set).start()
        started = time.monotonic()
        res = run_sub_cli("codex", str(self.repo), "read-only", "hi", 25, cancel_event=cancel)
        self.assertEqual(res["error_type"], "CANCELLED")
        self.assertLess(time.monotonic() - started, 15)

    # -- review #34 regressions --------------------------------------------------------------------

    @unittest.skipIf(os.name == "nt", "POSIX launch gate; Windows uses its kill-on-close Job Object")
    def test_posix_launch_gate_execs_the_cli_only_after_pid_registration(self) -> None:
        marker = self.tmp / "cli-started"
        cli = make_executable_script(
            self.tmp / "bin-gated.sh",
            "#!/usr/bin/env bash\n"
            'if [ "${1:-}" = "--version" ]; then echo "gated 0.0.0"; exit 0; fi\n'
            f'echo $$ > "{marker}"\ncat >/dev/null\necho not-json\n',
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(cli)
        registered: list[int] = []

        def on_spawn(pid: int) -> None:
            time.sleep(0.5)  # Durable registration is slow; the provider CLI must not run yet.
            self.assertFalse(marker.exists())
            registered.append(pid)

        run_sub_cli("codex", str(self.repo), "read-only", "hi", 10, on_spawn=on_spawn, launch_gate=True)
        # exec in place: the CLI runs as the registered process-group leader.
        self.assertEqual(int(marker.read_text().strip()), registered[0])

        marker.unlink()

        def host_dies(_pid: int) -> None:
            raise KeyboardInterrupt  # Host gone before the PID became durable.

        with self.assertRaises(KeyboardInterrupt):
            run_sub_cli("codex", str(self.repo), "read-only", "hi", 10, on_spawn=host_dies, launch_gate=True)
        time.sleep(0.5)
        self.assertFalse(marker.exists())

    @unittest.skipIf(os.name == "nt", "POSIX process groups; Windows uses its kill-on-close Job Object")
    def test_recovery_waits_for_a_surviving_process_group_after_its_leader_exits(self) -> None:
        import signal

        from roundtable_rt.platform_compat import is_pid_alive, is_process_group_alive, spawn_contained

        sid = self.start()
        plan, _ = self._crashed_batch(sid)
        first, second = plan["members"]
        leader = spawn_contained(["bash", "-c", "sleep 30 & exit 0"], stdout=subprocess.DEVNULL)
        leader.wait()
        self.addCleanup(lambda: is_process_group_alive(leader.pid) and os.killpg(leader.pid, signal.SIGKILL))
        self.assertFalse(is_pid_alive(leader.pid))
        self.assertTrue(is_process_group_alive(leader.pid))

        state = self.state(sid)
        state["parallel_round"]["batch"]["slots"][first].update(pid=leader.pid, state="launched")
        atomic_write_json(state_path(sid), state)
        self.assertTrue(recover_session(sid)["in_progress"])
        self.assertIsNotNone(self.state(sid)["active_call"])

        os.killpg(leader.pid, signal.SIGKILL)
        deadline = time.monotonic() + 10
        while is_process_group_alive(leader.pid) and time.monotonic() < deadline:
            time.sleep(0.05)
        self.assertFalse(recover_session(sid)["in_progress"])
        self.assertIsNone(self.state(sid)["active_call"])

    def test_truncated_delivery_keeps_undelivered_queue_items_pending(self) -> None:
        sid = self.start(blind_rounds=0)
        first, second = active_participants(self.state(sid))
        record_entry(sid, first, "participant", "PROPOSE", "Huge", "H" * 60_000)
        question = record_entry(sid, first, "participant", "QUESTION", "Q", f"Question for {second}", target=second)
        question_seq = question["entry"]["seq"]
        prompts: dict[str, str] = {}

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            prompts[kw["participant"]] = kw["prompt_text"]
            return _ok(kw["participant"], "reply")

        with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
            res = self.run_round(sid, "SHORT BRIEFING")
        self.assertTrue(res["ok"], res)
        self.assertIn("SHORT BRIEFING", prompts[second])  # The briefing is always whole...
        self.assertNotIn(f"Question for {second}", prompts[second])  # ...but the QUESTION did not fit.
        entry = next(e for e in read_transcript(sid) if e.get("invocation_id") and e["speaker"] == second)
        self.assertLess(entry["meta"]["visible_upper_seq"], question_seq)
        queue = self.state(sid)["queue"]
        self.assertIn((second, question_seq), [(q.get("speaker"), q.get("ref_seq")) for q in queue])

    # -- review #40 regressions --------------------------------------------------------------------

    def test_oversized_question_is_never_consumed_across_rounds_without_full_delivery(self) -> None:
        sid = self.start(blind_rounds=0)
        first, second = active_participants(self.state(sid))
        question_seq = record_entry(
            sid, first, "participant", "QUESTION", "Big Q", "Q" * 60_000 + " END-OF-QUESTION", target=second
        )["entry"]["seq"]
        prompts: list[str] = []

        def runner(**kw):
            kw["on_spawn"](os.getpid())
            if kw["participant"] == second:
                prompts.append(kw["prompt_text"])
            return _ok(kw["participant"], "reply")

        for n in (1, 2):
            with self.subTest(round=n), mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
                self.assertTrue(self.run_round(sid, f"BRIEF {n}")["ok"])
                reply = [e for e in read_transcript(sid) if e.get("invocation_id") and e["speaker"] == second][-1]
                self.assertNotIn(question_seq, reply["meta"]["visible_seqs"])
                queue = self.state(sid)["queue"]
                self.assertIn((second, question_seq), [(q.get("speaker"), q.get("ref_seq")) for q in queue])
        # The delta cursor did move past the question (only a snippet was sent), yet nothing consumed it.
        self.assertGreaterEqual(self.state(sid)["participants"][second]["cursor"], question_seq)
        self.assertTrue(all("END-OF-QUESTION" not in prompt for prompt in prompts))

    def test_two_fully_delivered_questions_are_answered_across_successive_rounds(self) -> None:
        for session_swapped in (False, True):
            with self.subTest(session_swapped=session_swapped):
                sid = self.start(blind_rounds=0)
                first, second = active_participants(self.state(sid))
                q1 = record_entry(sid, first, "participant", "QUESTION", "Q1", "FIRST-QUESTION text", target=second)
                q2 = record_entry(sid, first, "participant", "QUESTION", "Q2", "SECOND-QUESTION text", target=second)
                q1_seq, q2_seq = q1["entry"]["seq"], q2["entry"]["seq"]
                prompts: list[str] = []

                def runner(**kw):
                    kw["on_spawn"](os.getpid())
                    if kw["participant"] != second:
                        return _ok(kw["participant"], "peer reply")
                    prompts.append(kw["prompt_text"])
                    # Round 1 answers Q2 explicitly; round 2 answers without reply_to.
                    return _ok(second, "answer", reply_to=q2_seq) if len(prompts) == 1 else _ok(second, "answer")

                def queued() -> list[int]:
                    return [q["ref_seq"] for q in self.state(sid)["queue"] if q.get("speaker") == second]

                with mock.patch.object(parallel_rounds, "run_sub_cli", side_effect=runner):
                    self.assertTrue(self.run_round(sid, "BRIEF 1")["ok"])
                    self.assertEqual(queued(), [q1_seq])  # reply_to picked Q2 over the earlier Q1.
                    if session_swapped:
                        state = self.state(sid)
                        state["participants"][second]["native_session_id"] = "replacement-session"
                        atomic_write_json(state_path(sid), state)
                    self.assertTrue(self.run_round(sid, "BRIEF 2")["ok"])

                self.assertIn("FIRST-QUESTION text", prompts[0])
                self.assertNotIn("FIRST-QUESTION text", prompts[1])  # Not re-sent: the delta moved past it.
                reply = [e for e in read_transcript(sid) if e.get("invocation_id") and e["speaker"] == second][-1]
                if session_swapped:
                    # A different native session never saw Q1: it stays queued.
                    self.assertNotIn(q1_seq, reply["meta"]["visible_seqs"])
                    self.assertEqual(queued(), [q1_seq])
                else:
                    # Same native session already holds Q1's full text, so the next round answers it.
                    self.assertIn(q1_seq, reply["meta"]["visible_seqs"])
                    self.assertEqual(queued(), [])

    @unittest.skipUnless(sys.platform.startswith("linux"), "Linux /proc zombie detection")
    def test_linux_zombie_only_group_does_not_block_recovery(self) -> None:
        from roundtable_rt.platform_compat import is_process_group_alive, spawn_contained

        leader = spawn_contained([sys.executable, "-c", "pass"], stdout=subprocess.DEVNULL)
        self.addCleanup(leader.wait)
        stat = Path(f"/proc/{leader.pid}/stat")
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:  # Never poll()/wait(): keep the leader an unreaped zombie.
            text = stat.read_text(encoding="ascii", errors="replace")
            if text[text.rfind(")") + 1:].split()[0] == "Z":
                break
            time.sleep(0.02)
        os.killpg(leader.pid, 0)  # Signal 0 still "succeeds" for a zombie-only group...
        self.assertFalse(is_process_group_alive(leader.pid))  # ...but nothing in it is running.

        sid = self.start()
        plan, _ = self._crashed_batch(sid)
        state = self.state(sid)
        state["parallel_round"]["batch"]["slots"][plan["members"][0]].update(pid=leader.pid, state="launched")
        atomic_write_json(state_path(sid), state)
        self.assertFalse(recover_session(sid)["in_progress"])
        self.assertIsNone(self.state(sid)["active_call"])

    def test_ordinary_sessions_stay_v3_and_sequential_step_is_unchanged(self) -> None:
        sid = self.start()
        with mock.patch("roundtable_rt.engine.run_sub_cli", return_value=_ok("x", "seq")) as runner:
            res = step_session(sid, execute=True)
        runner.assert_called_once()
        self.assertNotIn("parallel_round", res)
        self.assertEqual(self.state(sid)["schema_version"], 3)
        self.assertNotIn("parallel_round", get_status(sid))
