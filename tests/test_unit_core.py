"""Fast unit tests for constants.py, storage.py, usage.py, and suite hygiene."""

from __future__ import annotations

import json
import os
import stat
import subprocess
import sys
import unittest
from pathlib import Path

from tests._support import HermeticUnitTestCase, WORKSPACE_ROOT, git_porcelain_status

from roundtable_rt.constants import (  # noqa: E402
    DEFAULT_LIMITS,
    PROFILE_PRESETS,
    active_participants,
    redact_secrets,
    redact_secrets_deep,
    require_participant,
    resolve_participants,
    validate_speech_act,
)
from roundtable_rt.storage import (  # noqa: E402
    acquire_worktree_write_lock,
    append_live_event,
    append_transcript_entry,
    atomic_write_json,
    atomic_write_text,
    dual_worktree_write_locks,
    ensure_private_dir,
    inspect_worktree_lock,
    read_json,
    read_recent_live_events,
    read_transcript,
    release_worktree_write_lock,
    repair_transcript_tail,
    session_dir,
    session_lock,
    state_path,
    transcript_path,
    update_worktree_lock_pid,
    write_diagnostic_log,
)
from roundtable_rt.usage import (  # noqa: E402
    build_readonly_status,
    check_80pct_warnings,
    check_preflight_budgets,
    current_active_seconds,
    get_participant_total_tokens,
    init_usage_state,
    parse_agy_usage,
    parse_claude_usage,
    parse_codex_usage,
    pause_clock,
    record_call_usage,
    resume_clock,
)


def _valid_speech_act(**overrides):
    base = {
        "type": "PROPOSE",
        "summary": "Short summary",
        "content": "Detailed body",
        "target": None,
        "reply_to": None,
        "evidence": ["src/app.py:L1"],
        "block_reason": None,
        "unblock_condition": None,
        "requested_action": None,
        "knowledge_updates": [],
        "review": None,
        "decision": None,
    }
    base.update(overrides)
    return base


class ConstantsUnitTests(HermeticUnitTestCase):
    def test_resolve_participants_and_roster_guards(self) -> None:
        self.assertEqual(resolve_participants("agy", None), ("agy", "codex", "claude"))
        self.assertEqual(resolve_participants("codex", None), ("agy", "codex", "claude"))
        self.assertEqual(resolve_participants("claude", None), ("agy", "codex", "claude"))
        self.assertEqual(resolve_participants("agy", "agy,codex"), ("agy", "codex"))
        self.assertEqual(resolve_participants("agy", "agy,claude"), ("agy", "claude"))
        self.assertEqual(resolve_participants("codex", "agy,codex"), ("agy", "codex"))
        self.assertEqual(resolve_participants("claude", "agy,claude"), ("agy", "claude"))
        self.assertEqual(resolve_participants("claude", "codex,claude"), ("codex", "claude"))
        self.assertEqual(resolve_participants("claude", "agy,codex,claude"), ("agy", "codex", "claude"))

        for host, sel, err_fragment in (
            ("invalid", None, "Invalid host"),
            ("agy", "agy", "MIN_PARTICIPANTS_REQUIRED"),
            ("agy", "codex,claude", "PARTICIPANT_NOT_IN_SESSION"),
            ("codex", "agy,claude", "PARTICIPANT_NOT_IN_SESSION"),
            ("agy", "agy,codex,codex", "DUPLICATE_PARTICIPANT"),
            ("agy", "agy,codex,", "PARTICIPANT_NOT_IN_SESSION"),
        ):
            with self.subTest(host=host, sel=sel):
                with self.assertRaises(ValueError) as ctx:
                    resolve_participants(host, sel)
                self.assertIn(err_fragment, str(ctx.exception))

        with self.assertRaises(ValueError):
            require_participant("claude", ("agy", "codex"), "reviewer")

        st = {
            "schema_version": 2,
            "configured_participants": ["agy", "codex", "claude"],
            "participants": {"agy": {"degraded": False}, "codex": {"degraded": True}, "claude": {"degraded": False}},
        }
        self.assertEqual(active_participants(st), ["agy", "claude"])

    def test_secret_redaction_uses_synthetic_patterns(self) -> None:
        synthetic_blob = (
            "openai=sk-synth0123456789abcdef "
            "anth=sk-ant-synth0123456789abcdef "
            "google=AIzaSySynth0123456789abcdef12 "
            "gh=ghp_synth0123456789abcdef12 "
            "hdr=Bearer synth.jwt.token.0123456789 "
            "env=OPENAI_API_KEY=synth_value_999 "
            "-----BEGIN RSA PRIVATE KEY-----\nSYNTHDATA\n-----END RSA PRIVATE KEY-----"
        )
        redacted = redact_secrets(synthetic_blob)
        for leaked in (
            "sk-synth0123456789abcdef",
            "sk-ant-synth0123456789abcdef",
            "AIzaSySynth0123456789abcdef12",
            "ghp_synth0123456789abcdef12",
            "synth.jwt.token.0123456789",
            "synth_value_999",
            "SYNTHDATA",
        ):
            self.assertNotIn(leaked, redacted)

        nested = redact_secrets_deep({"a": ["sk-synth0123456789abcdef", ("Bearer synth_token_0123456789", 42)]})
        self.assertEqual(nested["a"][0], "[REDACTED_SECRET]")
        self.assertEqual(nested["a"][1][0], "Bearer [REDACTED_TOKEN]")
        self.assertEqual(nested["a"][1][1], 42)

    def test_validate_speech_act_accepts_valid_and_rejects_malformed(self) -> None:
        ok, errs = validate_speech_act(_valid_speech_act())
        self.assertTrue(ok, errs)

        # Valid BLOCK, review, and decision payloads
        ok, errs = validate_speech_act(
            _valid_speech_act(type="BLOCK", block_reason="Security issue", unblock_condition="Add check")
        )
        self.assertTrue(ok, errs)

        ok, errs = validate_speech_act(
            _valid_speech_act(
                review={
                    "verdict": "REQUEST_CHANGES",
                    "snapshot_id": "abc123",
                    "severity": "medium",
                    "unverified_scope": [],
                    "findings": [
                        {
                            "severity": "medium",
                            "location": "src/a.py:10",
                            "issue": "Missing guard",
                            "suggestion": "Add guard",
                        }
                    ],
                }
            )
        )
        self.assertTrue(ok, errs)

        ok, errs = validate_speech_act(
            _valid_speech_act(
                type="DECISION",
                decision={
                    "decision_id": "D-1",
                    "chosen_option": "Option A",
                    "rationale": "Safest",
                    "residual_risks": [],
                    "dissents": [],
                    "scope": "src/",
                    "allowed_paths": ["src/"],
                    "acceptance_criteria": ["tests pass"],
                    "implementer": "codex",
                    "reviewer": "claude",
                    "made_progress": True,
                    "progress_evidence": "#2",
                },
            )
        )
        self.assertTrue(ok, errs)

        # Invalid cases
        self.assertFalse(validate_speech_act(["not-a-dict"])[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(extra_key=1))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(type="UNKNOWN"))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(summary="   "))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(reply_to=True))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(reply_to=0))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(target="nobody"))[0])
        self.assertFalse(validate_speech_act(_valid_speech_act(type="BLOCK", block_reason=None))[0])
        self.assertFalse(
            validate_speech_act(
                _valid_speech_act(
                    review={
                        "verdict": "INVALID",
                        "snapshot_id": "",
                        "severity": "bad",
                        "unverified_scope": "not-list",
                        "findings": [{"severity": "none", "location": 1, "issue": "x", "suggestion": "y"}],
                    }
                )
            )[0]
        )
        self.assertFalse(
            validate_speech_act(
                _valid_speech_act(
                    decision={
                        "decision_id": "",
                        "chosen_option": "x",
                        "rationale": "x",
                        "residual_risks": [],
                        "dissents": [],
                        "scope": "x",
                        "allowed_paths": [],
                        "acceptance_criteria": [],
                        "implementer": "invalid",
                        "reviewer": "invalid",
                        "made_progress": "yes",
                        "progress_evidence": 123,
                    }
                )
            )[0]
        )


class StorageUnitTests(HermeticUnitTestCase):
    def test_atomic_writes_permissions_and_session_dir_guards(self) -> None:
        target = self.tmp / "priv" / "data.json"
        atomic_write_json(target, {"ok": True})
        self.assertEqual(stat.S_IMODE(target.parent.stat().st_mode), 0o700)
        self.assertEqual(stat.S_IMODE(target.stat().st_mode), 0o600)
        self.assertEqual(read_json(target), {"ok": True})

        for bad_id in ("", "../escape", "a/b", "a\\b", ".."):
            with self.subTest(bad_id=bad_id):
                with self.assertRaises(ValueError):
                    session_dir(bad_id)

    def test_live_events_bounded_tail_corrupt_skip_and_symlink_rejection(self) -> None:
        sid = "RT-LIVE-1"
        ensure_private_dir(session_dir(sid))
        for i in range(15):
            append_live_event(sid, {"idx": i, "tool": "Read"})
        # Append a torn line without newline (should be ignored)
        live_file = session_dir(sid) / "live_events.jsonl"
        with live_file.open("ab") as fh:
            fh.write(b'{"partial": true')
        events = read_recent_live_events(sid)
        self.assertEqual(len(events), 10)
        self.assertEqual(events[0]["idx"], 5)
        self.assertEqual(events[-1]["idx"], 14)

        # Symlink target is refused for live events
        sid_sym = "RT-LIVE-SYM"
        ensure_private_dir(session_dir(sid_sym))
        real_target = self.tmp / "outside.jsonl"
        real_target.write_text("", encoding="utf-8")
        (session_dir(sid_sym) / "live_events.jsonl").symlink_to(real_target)
        with self.assertRaises(OSError):
            append_live_event(sid_sym, {"tool": "Read"})
        self.assertEqual(read_recent_live_events(sid_sym), [])

    def test_diagnostic_log_redacts_and_transcript_idempotency_and_tail_repair(self) -> None:
        sid = "RT-TRANS-1"
        ensure_private_dir(session_dir(sid))

        log_path = write_diagnostic_log(sid, "err", {"msg": "Bearer synth_secret_token_9876543210"})
        self.assertNotIn("synth_secret_token_9876543210", log_path.read_text(encoding="utf-8"))

        e1 = append_transcript_entry(sid, {"invocation_id": "inv-1", "speaker": "agy", "type": "PROPOSE", "summary": "s", "content": "c"})
        e1_dup = append_transcript_entry(sid, {"invocation_id": "inv-1", "speaker": "agy", "type": "PROPOSE", "summary": "dup", "content": "c"})
        self.assertEqual(e1["seq"], 1)
        self.assertEqual(e1_dup["seq"], 1)
        self.assertEqual(len(read_transcript(sid)), 1)

        # Corrupt final JSONL line: ignore_corrupt_tail skips it, repair_transcript_tail quarantines it
        with transcript_path(sid).open("ab") as fh:
            fh.write(b'{"seq": 2, "broken": ')
        self.assertEqual(len(read_transcript(sid, ignore_corrupt_tail=True)), 1)
        with self.assertRaises(json.JSONDecodeError):
            read_transcript(sid, ignore_corrupt_tail=False)

        rep = repair_transcript_tail(sid)
        self.assertTrue(rep["repaired"])
        self.assertEqual(rep["quarantined_count"], 1)
        self.assertEqual(len(read_transcript(sid)), 1)
        self.assertFalse(repair_transcript_tail(sid)["repaired"])

    def test_session_lock_contention_and_worktree_write_locks(self) -> None:
        sid = "RT-LOCK-1"
        # Short-timeout contention test via child process holding the same session_lock
        holder = subprocess.Popen(
            [
                sys.executable,
                "-B",
                "-c",
                (
                    "import sys, time; "
                    f"sys.path.insert(0, {str(WORKSPACE_ROOT / 'roundtable' / 'scripts')!r}); "
                    "from roundtable_rt.storage import session_lock; "
                    f"cm = session_lock({sid!r}, timeout_sec=2.0); "
                    "cm.__enter__(); print('LOCKED', flush=True); time.sleep(0.5); cm.__exit__(None, None, None)"
                ),
            ],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            ready = holder.stdout.readline().strip() if holder.stdout else ""
            self.assertEqual(ready, "LOCKED")
            with self.assertRaises(TimeoutError):
                with session_lock(sid, timeout_sec=0.1):
                    pass
        finally:
            if holder.stdout:
                holder.stdout.close()
            if holder.stderr:
                holder.stderr.close()
            holder.wait(timeout=5)

        # Worktree write lock acquire, cross-session conflict, PID update, release, and dual locking
        repo_a = self.tmp / "repo-a"
        repo_b = self.tmp / "repo-b"
        repo_a.mkdir()
        repo_b.mkdir()

        # Mark session RT-A as active in implement phase
        atomic_write_json(state_path("RT-A"), {"id": "RT-A", "phase": "implement", "writer": "codex"})
        acquire_worktree_write_lock(str(repo_a), "RT-A", "codex", owner_pid=os.getpid(), invocation_id="inv-a")
        meta = inspect_worktree_lock(str(repo_a))
        self.assertIsNotNone(meta)
        self.assertEqual(meta["session_id"], "RT-A")
        self.assertTrue(meta["owner_pid_alive"])

        # Another session is rejected while RT-A is active
        with self.assertRaises(RuntimeError) as ctx:
            acquire_worktree_write_lock(str(repo_a), "RT-B", "claude")
        self.assertIn("WORKTREE_LOCK_CONFLICT", str(ctx.exception))

        # Cannot release while owner_pid is alive unless cleared
        with self.assertRaises(RuntimeError) as ctx2:
            release_worktree_write_lock(str(repo_a), "RT-A")
        self.assertIn("WRITER_PROCESS_ACTIVE", str(ctx2.exception))

        self.assertFalse(update_worktree_lock_pid(str(repo_a), "RT-A", None, None, expected_invocation_id="wrong"))
        self.assertTrue(update_worktree_lock_pid(str(repo_a), "RT-A", None, None, expected_invocation_id="inv-a"))
        self.assertTrue(release_worktree_write_lock(str(repo_a), "RT-A"))
        self.assertIsNone(inspect_worktree_lock(str(repo_a)))

        with dual_worktree_write_locks([str(repo_b), str(repo_a)], "RT-DUAL", "apply"):
            self.assertEqual(inspect_worktree_lock(str(repo_a))["session_id"], "RT-DUAL")
            self.assertEqual(inspect_worktree_lock(str(repo_b))["session_id"], "RT-DUAL")
        self.assertIsNone(inspect_worktree_lock(str(repo_a)))
        self.assertIsNone(inspect_worktree_lock(str(repo_b)))


class UsageUnitTests(HermeticUnitTestCase):
    def _make_state(self, limits_override=None, token_budgets=None):
        limits = dict(DEFAULT_LIMITS)
        if limits_override:
            limits.update(limits_override)
        usage = init_usage_state("agy", ("agy", "codex", "claude"))
        usage["clock_running_since"] = 1000.0
        return {
            "id": "RT-USAGE-1",
            "title": "Usage Test",
            "host": "agy",
            "schema_version": 2,
            "configured_participants": ["agy", "codex", "claude"],
            "participants": {
                p: {"degraded": False} for p in ("agy", "codex", "claude")
            },
            "phase": "discuss",
            "status": "active",
            "profile": "balanced",
            "isolation": "worktree",
            "limits": limits,
            "token_budgets": token_budgets or {},
            "usage": usage,
            "blocks": [],
            "last_seq": 0,
            "updated_at": "2026-11-30T00:00:00Z",
        }

    def test_clock_pause_resume_and_token_accounting(self) -> None:
        st = self._make_state()
        self.assertAlmostEqual(current_active_seconds(st, now_ts=1050.0), 50.0)
        pause_clock(st, now_ts=1050.0)
        self.assertAlmostEqual(current_active_seconds(st, now_ts=2000.0), 50.0)
        resume_clock(st, now_ts=2000.0)
        self.assertAlmostEqual(current_active_seconds(st, now_ts=2025.0), 75.0)

        # Codex input_tokens includes cached_input_tokens; Claude excludes cache_read & cache_creation
        self.assertTrue(
            record_call_usage(
                st,
                "inv-c1",
                "codex",
                True,
                1.2,
                500,
                {
                    "scope": "session_cumulative",
                    "input_includes_cache": True,
                    "input_tokens": 1000,
                    "cached_input_tokens": 400,
                    "output_tokens": 200,
                    "reasoning_tokens": 50,
                },
                native_session_id="thr-1",
            )
        )
        # Duplicate invocation_id is ignored idempotently
        self.assertFalse(record_call_usage(st, "inv-c1", "codex", True, 1.2, 500, None, native_session_id="thr-1"))
        # Cumulative second call computes exact delta (1500-1000=500 input, 350-200=150 output)
        record_call_usage(
            st,
            "inv-c2",
            "codex",
            True,
            1.0,
            400,
            {
                "scope": "session_cumulative",
                "input_includes_cache": True,
                "input_tokens": 1500,
                "cached_input_tokens": 700,
                "output_tokens": 350,
                "reasoning_tokens": 80,
            },
            native_session_id="thr-1",
        )
        self.assertEqual(get_participant_total_tokens(st["usage"]["participants"]["codex"]), 1500 + 350)
        self.assertEqual(st["usage"]["participants"]["codex"]["tokens"]["measurement_status"], "measured")

        # Claude per-call + unmeasured transitions to 'partial'
        record_call_usage(
            st,
            "inv-cl1",
            "claude",
            True,
            2.0,
            600,
            {
                "scope": "per_call",
                "input_includes_cache": False,
                "input_tokens": 100,
                "cached_input_tokens": 300,
                "cache_creation_input_tokens": 200,
                "output_tokens": 50,
                "reasoning_tokens": 0,
            },
        )
        self.assertEqual(get_participant_total_tokens(st["usage"]["participants"]["claude"]), 650)
        record_call_usage(st, "inv-cl2", "claude", False, 0.5, 100, None)
        self.assertEqual(st["usage"]["participants"]["claude"]["tokens"]["measurement_status"], "partial")

    def test_preflight_budgets_all_gates_and_80pct_emit_once(self) -> None:
        st = self._make_state(
            limits_override={"max_total_calls": 5, "max_discussion_calls": 4, "max_no_progress": 2, "max_total_seconds": 100, "max_call_seconds": 60},
            token_budgets={"claude": {"max_tokens": 1000, "strict": True}},
        )
        # Healthy preflight clamps call timeout to remaining session seconds
        pf_ok = check_preflight_budgets(st, "claude", "discuss", now_ts=1070.0)
        self.assertTrue(pf_ok["allowed"])
        self.assertEqual(pf_ok["effective_call_timeout_seconds"], 30)

        # Trigger all 6 preflight failure reasons simultaneously
        st["usage"]["total_calls_attempted"] = 5
        st["usage"]["discussion_calls_attempted"] = 4
        st["usage"]["no_progress_streak"] = 2
        st["usage"]["participants"]["claude"]["tokens"]["unmeasured_calls"] = 1
        st["usage"]["participants"]["claude"]["tokens"]["input_tokens"] = 1200
        pf_bad = check_preflight_budgets(st, "claude", "discuss", now_ts=1200.0)
        self.assertFalse(pf_bad["allowed"])
        joined = "\n".join(pf_bad["reasons"])
        for marker in (
            "MAX_TOTAL_CALLS_REACHED",
            "MAX_DISCUSSION_CALLS_REACHED",
            "DISCUSSION_STALLED",
            "MAX_TOTAL_TIME_REACHED",
            "TOKEN_BUDGET_UNMEASURED",
            "TOKEN_BUDGET_REACHED",
        ):
            self.assertIn(marker, joined)

        # 80% warnings emit at most once per limit
        st2 = self._make_state(limits_override={"max_total_calls": 10})
        st2["usage"]["total_calls_attempted"] = 8
        w1 = check_80pct_warnings(st2, now_ts=1000.0)
        w2 = check_80pct_warnings(st2, now_ts=1000.0)
        self.assertEqual(len(w1), 1)
        self.assertEqual(w2, [])

    def test_call_warnings_exclude_unconfirmed_reservation(self) -> None:
        for in_discussion in (True, False):
            with self.subTest(in_discussion=in_discussion):
                state = self._make_state(limits_override={"max_total_calls": 5, "max_discussion_calls": 5})
                usage = state["usage"]
                usage["total_calls_attempted"] = usage["discussion_calls_attempted"] = 4
                state["active_call"] = {"pid": None, "reserved_in_discussion": in_discussion}

                before = check_80pct_warnings(state, now_ts=1000.0)
                self.assertEqual(len(before), 0 if in_discussion else 1)
                self.assertEqual(usage["warnings_emitted"], [] if in_discussion else ["discussion_calls"])
                self.assertEqual((usage["total_calls_attempted"], usage["discussion_calls_attempted"]), (4, 4))

                state["active_call"]["pid"] = 12345
                after = check_80pct_warnings(state, now_ts=1000.0)
                self.assertEqual(len(after), 2 if in_discussion else 1)
                self.assertTrue(all("4/5" in warning for warning in after))
                self.assertEqual(usage["warnings_emitted"], ["discussion_calls", "total_calls"])
                self.assertEqual(check_80pct_warnings(state, now_ts=1000.0), [])

    def test_usage_parsers_and_readonly_status(self) -> None:
        codex_cum = parse_codex_usage(
            [
                {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
                {"type": "session.usage", "usage": {"input_tokens": 500, "cached_input_tokens": 200, "output_tokens": 80}},
            ],
            default_scope="per_call",
        )
        self.assertEqual(codex_cum["scope"], "session_cumulative")
        self.assertEqual(codex_cum["input_tokens"], 500)

        codex_per = parse_codex_usage(
            [
                {"type": "turn.completed", "usage": {"input_tokens": 100, "output_tokens": 20}},
                {"type": "turn.completed", "usage": {"input_tokens": 50, "output_tokens": 10}},
            ],
            default_scope="per_call",
        )
        self.assertEqual(codex_per["scope"], "per_call")
        self.assertEqual(codex_per["input_tokens"], 150)

        claude_u = parse_claude_usage(
            {"type": "result", "usage": {"input_tokens": 12, "cache_read_input_tokens": 300, "cache_creation_input_tokens": 40, "output_tokens": 90}}
        )
        self.assertIsNotNone(claude_u)
        self.assertEqual(claude_u["cached_input_tokens"], 300)
        self.assertIsNone(parse_claude_usage({"type": "result", "usage": {}}))

        agy_u = parse_agy_usage(
            {"status": "SUCCESS", "usage": {"input_tokens": 1200, "cache_read_tokens": 8000, "output_tokens": 300, "thinking_tokens": 200, "total_tokens": 1500}}
        )
        self.assertIsNotNone(agy_u)
        self.assertEqual(agy_u["scope"], "session_cumulative")
        self.assertFalse(agy_u["input_includes_cache"])
        self.assertEqual(agy_u["input_tokens"], 1200)
        self.assertEqual(agy_u["cached_input_tokens"], 8000)
        self.assertEqual(agy_u["output_tokens"], 300)
        self.assertEqual(agy_u["reasoning_tokens"], 200)
        self.assertIsNone(parse_agy_usage({"status": "SUCCESS", "usage": {}}))

        st_agy = self._make_state()
        st_agy["host"] = "codex"
        record_call_usage(st_agy, "inv-agy-1", "agy", True, 2.0, 100, agy_u, native_session_id="conv-1")
        agy_u2 = parse_agy_usage(
            {"status": "SUCCESS", "usage": {"input_tokens": 1800, "cache_read_tokens": 12000, "output_tokens": 500, "thinking_tokens": 350, "total_tokens": 2300}}
        )
        record_call_usage(st_agy, "inv-agy-2", "agy", True, 2.0, 100, agy_u2, native_session_id="conv-1")
        agy_tok = st_agy["usage"]["participants"]["agy"]["tokens"]
        self.assertEqual(agy_tok["input_tokens"], 1800)
        self.assertEqual(agy_tok["cached_input_tokens"], 12000)
        self.assertEqual(agy_tok["output_tokens"], 500)
        self.assertEqual(agy_tok["reasoning_tokens"], 350)
        self.assertEqual(get_participant_total_tokens(st_agy["usage"]["participants"]["agy"]), 1800 + 12000 + 500)

        st = self._make_state()
        st["participant_efforts"] = {"codex": "medium"}
        atomic_write_json(state_path(st["id"]), st)
        snap = build_readonly_status(st["id"], next_turn_info={"next_speaker": "codex", "reason": "next"})
        self.assertEqual(snap["session_id"], st["id"])
        self.assertEqual(snap["participant_efforts"], {"codex": "medium"})
        self.assertIn("RT-USAGE-1", snap["formatted"])


class WorkspaceHygieneTests(unittest.TestCase):
    def test_no_pycache_under_roundtable_and_repo_status_stable(self) -> None:
        before = git_porcelain_status(WORKSPACE_ROOT)
        pycache_dirs = list((WORKSPACE_ROOT / "roundtable").rglob("__pycache__"))
        pyc_files = list((WORKSPACE_ROOT / "roundtable").rglob("*.pyc"))
        self.assertEqual(pycache_dirs, [], f"Unexpected __pycache__ directories: {pycache_dirs}")
        self.assertEqual(pyc_files, [], f"Unexpected .pyc files: {pyc_files}")
        after = git_porcelain_status(WORKSPACE_ROOT)
        self.assertEqual(before, after)


if __name__ == "__main__":
    unittest.main()
