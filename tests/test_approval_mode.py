"""Roundtable approval settings, automatic transitions, and safeguards."""

from __future__ import annotations

import io
import json
import os
import subprocess
import unittest
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests._support import HermeticUnitTestCase, TEST_PYTHON, init_hermetic_git_repo

from roundtable_rt import config, engine
from roundtable_rt.approval_mode import automatic_limit_plan, pending_auto_input
from roundtable_rt.cli import main as cli_main
from roundtable_rt.config import validate_config_dict
from roundtable_rt.constants import AUTO_AUTHORIZATION_SOURCE, DEFAULT_LIMITS, STATE_SCHEMA_VERSION
from roundtable_rt.engine import (
    degrade_participant,
    get_status,
    init_session,
    record_decision,
    record_entry,
    record_review,
    run_test_command,
    set_approval_mode,
    step_session,
    transition_phase,
)
from roundtable_rt.engine_state import _load_state, _save_state
from roundtable_rt.platform_compat import MAX_WAIT_SECONDS
from roundtable_rt.storage import read_transcript
from roundtable_rt.usage import check_80pct_warnings, check_preflight_budgets, init_usage_state


class ApprovalPolicyUnitTests(unittest.TestCase):
    def test_config_rejects_time_limits_above_platform_wait_ceiling(self):
        key = "limits.max_call_seconds"
        self.assertEqual(config.validate_config_entry(key, MAX_WAIT_SECONDS), MAX_WAIT_SECONDS)
        with self.assertRaisesRegex(ValueError, f"must be <= {MAX_WAIT_SECONDS}"):
            config.validate_config_entry(key, MAX_WAIT_SECONDS + 1)

    def test_repo_config_only_accepts_manual(self):
        accepted, errors = validate_config_dict({"approval.mode": "auto"}, is_repo_config=True)
        self.assertEqual(accepted, {})
        self.assertIn("REPO_CONFIG_FORBIDDEN_VALUE", errors[0])
        accepted, errors = validate_config_dict({"approval.mode": "manual"}, is_repo_config=True)
        self.assertEqual(accepted, {"approval.mode": "manual"})
        self.assertEqual(errors, [])

    def test_config_resolution_only_enables_auto_from_user_or_init(self):
        repo_file = mock.Mock()
        repo_file.exists.return_value = True
        repo_file.is_file.return_value = True
        repo_file.read_text.return_value = '[approval]\nmode = "manual"'
        with (
            mock.patch.object(config, "assert_safe_runtime_location"),
            mock.patch.object(config, "get_user_config_path") as user_path,
            mock.patch.object(config, "load_config_file", return_value={"approval.mode": "auto"}),
            mock.patch.object(config, "get_repo_config_path", return_value=repo_file),
            mock.patch.object(config, "lstat_is_link_like", return_value=False),
            mock.patch.object(config, "resolve_default_state_root", return_value=(Path.cwd(), "test", False)),
            mock.patch.object(config, "probe_state_root_writability", return_value={"writable": True, "error": None}),
            mock.patch.dict(os.environ, {"ROUNDTABLE_APPROVAL_MODE": "auto"}),
        ):
            user_path.return_value.resolve.return_value = Path.cwd().parent / "user-config.toml"
            enforced = config.resolve_effective_config(repo_root=".", cli_overrides={"approval.mode": "auto"})
            inherited = config.resolve_effective_config(repo_root=".", use_repo_config=False, recipe="plan")
            explicit = config.resolve_effective_config(
                repo_root=".", use_repo_config=False, cli_overrides={"approval.mode": "manual"},
            )
            self.assertEqual((enforced["values"]["approval.mode"], enforced["sources"]["approval.mode"]), ("manual", "repo"))
            self.assertEqual((inherited["values"]["approval.mode"], inherited["sources"]["approval.mode"]), ("auto", "user"))
            self.assertEqual((explicit["values"]["approval.mode"], explicit["sources"]["approval.mode"]), ("manual", "flag"))
            repo_file.read_text.return_value = '[approval]\nmode = "auto"'
            with self.assertRaisesRegex(ValueError, "REPO_CONFIG_FORBIDDEN_VALUE"):
                config.resolve_effective_config(repo_root=".")
            user_path.return_value.resolve.return_value = Path.cwd() / "repo-config.toml"
            with self.assertRaisesRegex(ValueError, "REPO_CONFIG_FORBIDDEN_VALUE"):
                config.resolve_effective_config(repo_root=".", use_repo_config=False)

    def test_limit_plan_uses_initial_limits_and_holds_on_any_ceiling(self):
        initial = {"max_total_calls": 5, "max_discussion_calls": 6}
        state = {
            "phase": "discuss", "status": "active", "approval": {"initial_limits": initial},
            "limits": {**initial, "max_no_progress": 3},
            "usage": {"total_calls_attempted": 5, "discussion_calls_attempted": 6,
                      "host_test_seconds": 40.0, "no_progress_streak": 0},
        }
        updates, hold = automatic_limit_plan(state)
        self.assertIsNone(hold)
        self.assertEqual(updates, {"max_total_calls": 8, "max_discussion_calls": 9})
        state["limits"].update(updates)
        state["usage"].update(total_calls_attempted=8, host_test_seconds=79.5)
        self.assertEqual(
            automatic_limit_plan(state),
            ({"max_total_calls": 10}, None),
        )
        state["usage"]["total_calls_attempted"] = 10
        updates, hold = automatic_limit_plan(state)
        self.assertEqual(updates, {})
        self.assertIn("AUTO_BUDGET_CEILING", hold)
        state.update(status="paused", halt_reason="SESSION_STATE_TAMPERED: state changed")
        self.assertEqual(automatic_limit_plan(state), ({}, None))

    def test_pending_input_requires_host_disposition(self):
        state = {"decision": {"recorded_seq": 3}, "approval": {"user_input_ref": 6}}
        entries = [
            {"seq": 4, "type": "USER_INPUT", "speaker": "user"},
            {"seq": 5, "type": "AGREE", "speaker": "codex", "role": "participant", "reply_to": 4},
            {"seq": 6, "type": "USER_INPUT", "speaker": "user"},
        ]
        self.assertEqual(pending_auto_input(state, entries), 4)
        entries.append({"seq": 7, "type": "PROPOSE", "speaker": "moderator", "role": "moderator", "reply_to": 4})
        self.assertIsNone(pending_auto_input(state, entries))


class AutomaticGateUnitTests(unittest.TestCase):
    def setUp(self):
        self.sid = "RT-20261204-000000-unit"
        participants = ("codex", "claude")
        self.snapshot = {
            "snapshot_id": "test-snapshot", "is_git": True, "head_commit": "same-head",
            "files": {}, "staged_files": [], "unstaged_files": [], "untracked_files": [],
        }
        self.entries = [{"seq": 1, "type": "USER_INPUT", "speaker": "user"}, {"seq": 2, "type": "DECISION"}]
        self.state = {
            "id": self.sid, "repo_root": ".", "mode": "full", "phase": "discuss", "status": "active",
            "schema_version": STATE_SCHEMA_VERSION, "title": "Test gates",
            "last_seq": 2, "blocks": [], "queue": [], "active_call": None, "limit_overrides": [],
            "participants": {name: {} for name in participants}, "configured_participants": participants,
            "implementer": "codex", "reviewers": ["claude"],
            "approval": {"mode": "auto", "source": "flag", "initial_limits": dict(DEFAULT_LIMITS)},
            "decision": {"decision_id": "D-1", "recorded_seq": 2, "allowed_paths": ["src"]},
            "implementation": {"pre_impl_snapshot": None, "last_known_snapshot": self.snapshot, "last_test": None},
            "review": {}, "limits": dict(DEFAULT_LIMITS), "usage": init_usage_state(participants),
        }
        instrument = ExitStack()
        self.addCleanup(instrument.close)
        instrument.enter_context(mock.patch("roundtable_rt.usage.assert_safe_runtime_location"))
        instrument.enter_context(mock.patch("roundtable_rt.usage.read_recent_live_events", return_value=[]))
        for name, replacement in {
            "_load_state": mock.Mock(return_value=self.state),
            "_save_state": mock.Mock(),
            "session_lock": lambda _: nullcontext(),
            "read_transcript": lambda _, **kwargs: self.entries,
            "baseline_path": mock.Mock(),
            "read_json": mock.Mock(return_value=self.snapshot),
            "capture_git_snapshot": mock.Mock(return_value=self.snapshot),
            "compute_meeting_diff": mock.Mock(return_value={}),
            "_write_implementation_report_md": mock.Mock(),
            "_render_review_md": mock.Mock(),
            "acquire_worktree_write_lock": mock.Mock(),
            "release_worktree_write_lock": mock.Mock(),
            "save_pre_impl_file_copies": mock.Mock(),
            "require_approval_host": mock.Mock(),
            "run_sub_cli": mock.Mock(side_effect=AssertionError("Provider must not run")),
            "append_transcript_entry": self.append,
        }.items():
            instrument.enter_context(mock.patch.object(engine, name, replacement))

    def append(self, _, entry):
        committed = {**entry, "seq": self.entries[-1]["seq"] + 1, "ts": "test-time"}
        self.entries.append(committed)
        return committed

    def emit(self, entry_type, speaker, role, **fields):
        entry = self.append(self.sid, {
            "type": entry_type, "speaker": speaker, "role": role,
            "summary": entry_type, "content": entry_type, **fields,
        })
        self.state["last_seq"] = entry["seq"]
        engine._apply_speech_act_effects(self.sid, self.state, entry)
        return entry["seq"]

    def test_work_time_is_reported_with_the_default_cap_disabled(self):
        self.state["usage"]["host_test_seconds"] = 86400
        status = get_status(self.sid)
        self.assertEqual(status["elapsed_seconds"], 86400)
        self.assertIn("work time 1440 min", status["formatted"])
        preflight = check_preflight_budgets(self.state, "codex", "discuss")
        self.assertTrue(preflight["allowed"])
        self.assertEqual(check_80pct_warnings(self.state), [])
        self.assertEqual(automatic_limit_plan(self.state), ({}, None))

    def test_override_rejects_time_limits_above_platform_wait_ceiling(self):
        with self.assertRaisesRegex(ValueError, f"must be <= {MAX_WAIT_SECONDS}"):
            engine.override_limit(self.sid, "max_call_seconds", MAX_WAIT_SECONDS + 1, "Test platform bound", True)

    def test_status_and_step_ignore_stale_state_limits(self):
        from roundtable_rt import engine_state

        self.state["limits"]["max_total_seconds"] = 1
        self.state["usage"]["host_test_seconds"] = 100.0
        self.state["previous_host_field"] = "stale"
        with (
            mock.patch.object(engine_state, "state_path"),
            mock.patch.object(engine_state, "read_json", return_value=self.state),
            mock.patch.object(engine_state, "assert_safe_runtime_location"),
            mock.patch.object(engine, "_load_state", wraps=engine_state._load_state),
        ):
            status = get_status(self.sid)
            result = step_session(self.sid)
            self.state["limits"]["max_total_seconds"] = 2
            self.state["active_call"] = {"mode": "write"}
            self.assertIn("max_total_seconds", engine_state._load_state(self.sid)["limits"])
        self.assertEqual(status["elapsed_seconds"], 100.0)
        self.assertNotIn("max_total_seconds", status["limits"])
        self.assertEqual(result["next_turn"], status["next_turn"])
        self.assertNotIn("closing_recommendation", result)
        self.assertNotIn("approval_mode_source", result)
        self.assertNotIn("Last committed entry", result["status_summary"])

    def test_step_compacts_invocation_without_losing_attempted_mode(self):
        status = {
            "phase": "discuss", "status": "active", "approval_mode": "manual", "formatted": "Meeting status",
            "active_participants": ["codex", "claude"],
            "next_turn": {"next_speaker": "codex", "role": "participant"},
        }
        success = {"ok": True, "entry": {"content": "Reply", "meta": {"token_report": {}}}, "usage": {}}
        failure = {"ok": False, "warnings": ["Warning"], "remediation_hint": "Inspect", "log_file": "fixture"}
        with (
            mock.patch.object(engine, "get_status", return_value=status),
            mock.patch.object(engine, "_suggest_command"),
            mock.patch.object(engine, "invoke_participant", side_effect=[success, failure]),
        ):
            successful_step = step_session(self.sid, execute=True)
            failed_step = step_session(self.sid, execute=True)
        self.assertEqual(successful_step["invocation"], {"ok": True, "entry": {"content": "Reply"}})
        self.assertEqual(failed_step["invocation"], failure)
        self.assertEqual(failed_step["executed_turn"]["mode"], "read-only")
        self.assertIn("meta", success["entry"])

    def test_removed_automatic_limit_does_not_resume_during_replay(self):
        self.state.update(status="paused", halt_reason="Old budget exhausted")
        seq = self.emit(
            "BUDGET_OVERRIDE", "system", "system",
            meta={
                "authorization_source": AUTO_AUTHORIZATION_SOURCE,
                "limits": [{"limit": "max_total_seconds", "new_value": 120}],
                "resumed": True,
            },
        )
        self.assertEqual(self.state["status"], "paused")
        self.assertNotIn("max_total_seconds", self.state["limits"])
        self.assertEqual(self.state["effects_applied_seq"], seq)
        with self.assertRaisesRegex(ValueError, "Unknown limit: max_total_seconds"):
            engine.override_limit(self.sid, "max_total_seconds", 120, "Removed limit", True)

    def test_run_test_has_no_default_deadline_and_keeps_both_timeout_tails(self):
        proc = mock.Mock(returncode=0)
        with (
            mock.patch.object(engine, "_build_sanitized_test_env", return_value={}),
            mock.patch.object(engine, "spawn_contained", return_value=proc),
            mock.patch.object(engine, "kill_process_tree") as kill,
            mock.patch.object(engine, "release_process_job"),
        ):
            proc.communicate.return_value = (b"finished", b"")
            result = run_test_command(self.sid, "test command", use_shell=True)["test"]
            self.assertEqual(result["status"], "pass")
            proc.communicate.assert_called_once_with(timeout=None)

            proc.communicate.side_effect = [
                subprocess.TimeoutExpired("test command", 2),
                (b"stdout head\n" + b"a" * 6000 + b"\nstdout tail", b"stderr head\n" + b"b" * 6000 + b"\nstderr tail"),
            ]
            result = run_test_command(self.sid, "test command", timeout_seconds=2, use_shell=True)["test"]
            self.assertTrue(result["timed_out"])
            self.assertEqual(result["exit_code"], -1)
            kill.assert_called_once_with(proc)
            excerpt = result["output_excerpt"]
            self.assertIn("exceeded timeout (2s)", excerpt)
            self.assertIn("stdout tail", excerpt)
            self.assertIn("stderr tail", excerpt)
            self.assertNotIn("stdout head", excerpt)
            self.assertNotIn("stderr head", excerpt)
            self.assertLessEqual(len(excerpt), 4096)

    def test_manual_scope_reviewer_and_explicit_block_release(self):
        self.state["approval"]["mode"] = "manual"
        for paths in ([], ["."], ["*"]):
            with self.subTest(paths=paths):
                self.state["decision"]["allowed_paths"] = paths
                self.assertFalse(get_status(self.sid)["awaiting_user_approval"])
                with self.assertRaisesRegex(RuntimeError, r"^SCOPE_REQUIRED:"):
                    transition_phase(self.sid, "implement", user_approved=True)

        self.state["decision"]["allowed_paths"] = ["src"]
        self.state["participants"]["claude"]["needs_recovery"] = True
        self.assertFalse(get_status(self.sid)["awaiting_user_approval"])
        with self.assertRaisesRegex(RuntimeError, "INDEPENDENT_REVIEW_MISSING"):
            transition_phase(self.sid, "implement", user_approved=True)
        self.state["participants"]["claude"]["needs_recovery"] = False
        block = self.emit("BLOCK", "claude", "participant", block_reason="Hold", unblock_condition="Resolve")
        approval_ref = self.emit("USER_INPUT", "user", "user")
        with self.assertRaisesRegex(RuntimeError, "UNRESOLVED_BLOCK"):
            transition_phase(self.sid, "implement", user_approved=True, approval_ref=approval_ref)
        self.assertFalse(get_status(self.sid)["awaiting_user_approval"])
        self.assertEqual(engine.unblock_issue(self.sid, block, "user", "Release")["entry"]["speaker"], "user")
        self.assertTrue(get_status(self.sid)["awaiting_user_approval"])
        self.assertEqual(
            transition_phase(self.sid, "implement", user_approved=True, approval_ref=approval_ref)["new_phase"],
            "implement",
        )

    def test_auto_preserves_scope_and_reviewer_errors_without_suggesting_a_transition(self):
        self.state["decision"]["allowed_paths"] = []
        self.assertNotIn("phase", step_session(self.sid)["suggested_command"])
        with self.assertRaisesRegex(RuntimeError, "AUTO_SCOPE_REQUIRED"):
            step_session(self.sid, execute=True)
        self.state["decision"]["allowed_paths"] = ["src"]
        self.state["reviewers"] = []
        with self.assertRaisesRegex(RuntimeError, "INDEPENDENT_REVIEW_MISSING"):
            step_session(self.sid, execute=True)

    def test_plain_discuss_closes_after_current_summary_and_resolved_question(self):
        self.state.update(mode="discuss", decision=None)
        self.state["approval"]["mode"] = "manual"
        self.state["usage"]["discussion_calls_attempted"] = self.state["limits"]["max_discussion_calls"]
        summary = f"roundtable summary {self.sid}"
        self.assertTrue(step_session(self.sid)["suggested_command"].startswith(summary))
        self.state["summary_watermark_seq"] = self.state["last_seq"]
        self.assertIn(" complete ", step_session(self.sid)["suggested_command"])

        question = self.emit("QUESTION", "claude", "participant", target="user")
        self.state["summary_watermark_seq"] = question
        self.assertTrue(step_session(self.sid)["suggested_command"].startswith(summary))
        answer = self.emit("USER_INPUT", "user", "user", reply_to=question)
        self.assertTrue(step_session(self.sid)["suggested_command"].startswith(summary))
        self.state["summary_watermark_seq"] = answer
        self.assertIn(" complete ", step_session(self.sid)["suggested_command"])

    def test_standalone_review_closes_after_all_verdicts_and_preserves_snapshot_guard(self):
        self.state.update(mode="review", decision=None, implementer=None, reviewers=["claude", "codex"])
        self.state["approval"]["mode"] = "manual"
        transition_phase(self.sid, "review")
        snapshot_id = self.snapshot["snapshot_id"]
        record_review(self.sid, "claude", "REQUEST_CHANGES", snapshot_id, "low", "Fix", "Fix")
        self.assertEqual(step_session(self.sid)["next_turn"]["next_speaker"], "codex")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_NOT_APPROVED"):
            transition_phase(self.sid, "complete")
        record_review(self.sid, "codex", "APPROVE", snapshot_id, "none", "OK", "OK")
        self.assertIn(" complete ", step_session(self.sid)["suggested_command"])
        self.assertEqual(self.state["usage"]["revisions_used"], 0)
        engine.capture_git_snapshot.return_value = {**self.snapshot, "snapshot_id": "changed"}
        with self.assertRaisesRegex(RuntimeError, "POST_REVIEW_DRIFT"):
            transition_phase(self.sid, "complete")
        engine.capture_git_snapshot.return_value = self.snapshot
        self.assertEqual(transition_phase(self.sid, "complete")["verdict"], "REQUEST_CHANGES")

    def test_standalone_redesign_block_closes_early_in_auto(self):
        self.state.update(mode="review", decision=None, implementer=None, reviewers=["claude", "codex"])
        transition_phase(self.sid, "review")
        self.emit("BLOCK", "claude", "reviewer", review={
            "verdict": "REDESIGN", "snapshot_id": self.snapshot["snapshot_id"], "severity": "high",
        })
        self.state["usage"]["total_calls_attempted"] = self.state["limits"]["max_total_calls"]
        self.assertEqual(step_session(self.sid)["suggested_command"], f"roundtable step {self.sid} --execute")
        result = step_session(self.sid, execute=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["automatic_action"]["verdict"], "REDESIGN")
        self.assertEqual(self.state["usage"]["revisions_used"], 0)

    def test_pause_suggestions_distinguish_resume_inspection_and_stop(self):
        self.state["approval"]["mode"] = "manual"
        for reason, command, needs_user in (
            ("CLI_UNAVAILABLE (claude): missing", f"roundtable resume {self.sid}", False),
            ("QUOTA_EXCEEDED (claude): limit", f"roundtable resume {self.sid}", False),
            ("PARTIAL_WRITE_AFTER_FAILURE: changed", f"roundtable snapshot {self.sid} --kind check", True),
            ("PARTIAL_WRITE_RECOVERY_REQUIRED: interrupted", f"roundtable snapshot {self.sid} --kind check", True),
            ("EXTERNAL_DRIFT_DETECTED: changed", f"roundtable snapshot {self.sid} --kind check", True),
            ("ALLOWED_PATHS_VIOLATION: unexpected", None, True),
            ("PARTIAL_WRITE_AFTER_FAILURE: changed; ALLOWED_PATHS_VIOLATION: unexpected", None, True),
            ("SESSION_STATE_TAMPERED: changed", None, True),
        ):
            with self.subTest(reason=reason):
                self.state.update(status="paused", halt_reason=reason)
                action = get_status(self.sid)["halt_action"]
                self.assertEqual(action, {
                    "code": reason.split()[0].rstrip(":"), "command": command, "needs_user": needs_user,
                })
                step = step_session(self.sid)
                self.assertEqual(step["halt_action"], action)
                self.assertEqual(step["suggested_command"], f"roundtable status {self.sid}")
        self.state["halt_reason"] = "MAX_REVISIONS_EXCEEDED (2/2)"
        self.assertIn("--limit max_revisions", step_session(self.sid)["halt_action"]["command"])

    def test_paused_suggest_command_prioritizes_stale_call_and_automatic_budget(self):
        self.state.update(status="paused", halt_reason="MAX_TOTAL_CALLS_REACHED (36/36)")
        self.state["usage"]["total_calls_attempted"] = self.state["limits"]["max_total_calls"]
        step = step_session(self.sid)
        self.assertEqual(step["suggested_command"], f"roundtable step {self.sid} --execute")
        self.assertEqual(step["halt_action"]["command"], f"roundtable step {self.sid} --execute")
        self.assertFalse(step["halt_action"]["needs_user"])
        self.state["active_call"] = {"participant": "codex", "pid": None, "host_pid": None}
        self.assertEqual(step_session(self.sid)["suggested_command"], f"roundtable recover {self.sid}")

    def test_implementation_drift_halts_suggest_an_explicit_override(self):
        self.state.update(phase="implement", status="paused")
        for code in ("PARTIAL_WRITE_AFTER_FAILURE", "PARTIAL_WRITE_RECOVERY_REQUIRED", "EXTERNAL_DRIFT_DETECTED"):
            with self.subTest(code=code):
                self.state["halt_reason"] = f"{code}: changed"
                action = get_status(self.sid)["halt_action"]
                self.assertEqual(action["command"], (
                    f"roundtable phase {self.sid} implement --user-approved --allow-drift-override "
                    "--approval-ref <USER_INPUT_SEQ>"
                ))
                self.assertTrue(action["needs_user"])
                self.assertIn(f"snapshot {self.sid} --kind check", action["guidance"])
        self.state["halt_reason"] = "PARTIAL_WRITE_AFTER_FAILURE: changed; ALLOWED_PATHS_VIOLATION: unexpected"
        self.assertIsNone(get_status(self.sid)["halt_action"]["command"])
        self.state.update(phase="review", halt_reason="EXTERNAL_DRIFT_DETECTED: changed")
        self.assertEqual(get_status(self.sid)["halt_action"]["command"], f"roundtable snapshot {self.sid} --kind check")

    def test_drift_override_requires_user_input_after_the_latest_pause(self):
        self.state["approval"]["mode"] = "manual"
        original_approval = self.emit("USER_INPUT", "user", "user")
        transition_phase(self.sid, "implement", user_approved=True, approval_ref=original_approval)
        earlier_input = self.emit("USER_INPUT", "user", "user")
        engine.capture_git_snapshot.return_value = {
            **self.snapshot, "snapshot_id": "changed",
            "files": {"src/app.py": {"worktree_sha256": "changed"}},
        }
        with self.assertRaisesRegex(RuntimeError, "EXTERNAL_DRIFT_DETECTED"):
            transition_phase(self.sid, "implement")
        for ref in (original_approval, earlier_input):
            with self.subTest(ref=ref), self.assertRaisesRegex(RuntimeError, "STALE_APPROVAL_REF"):
                transition_phase(
                    self.sid, "implement", user_approved=True, allow_drift_override=True, approval_ref=ref,
                )
        drift_approval = self.emit("USER_INPUT", "user", "user")
        result = transition_phase(
            self.sid, "implement", user_approved=True, allow_drift_override=True, approval_ref=drift_approval,
        )
        self.assertEqual(result["status"], "active")

    def test_review_scope_distinguishes_dirty_baseline_from_later_drift(self):
        self.state["approval"]["mode"] = "manual"
        self.state["implementation"]["allowed_paths"] = ["src"]
        baseline_file = {"worktree_sha256": "baseline", "xy": "??"}
        self.snapshot["files"]["user_notes.txt"] = baseline_file
        self.snapshot["untracked_files"].append("user_notes.txt")
        transition_phase(self.sid, "implement", user_approved=True, allow_dirty=True)
        engine.capture_git_snapshot.return_value = {
            **self.snapshot, "snapshot_id": "changed",
            "files": {"user_notes.txt": {**baseline_file, "worktree_sha256": "changed"}},
        }
        with self.assertRaisesRegex(RuntimeError, r"ALLOWED_PATHS_VIOLATION: .*user_notes\.txt"):
            transition_phase(self.sid, "review")
        engine.capture_git_snapshot.return_value = self.snapshot
        self.assertEqual(transition_phase(self.sid, "review")["new_phase"], "review")

    def test_revision_override_releases_an_unserved_review_rework_pass(self):
        self.state["limits"]["max_revisions"] = 1
        self.state["usage"]["revisions_used"] = 1
        step_session(self.sid, execute=True)
        transition_phase(self.sid, "review")
        record_review(self.sid, "claude", "REQUEST_CHANGES", self.snapshot["snapshot_id"], "low", "Fix", "Fix")
        self.assertEqual(step_session(self.sid)["status"], "paused")
        engine.override_limit(self.sid, "max_revisions", 2, "Allow the requested rework", user_approved=True)
        self.assertEqual(step_session(self.sid, execute=True)["phase"], "implement")
        self.assertEqual(self.state["usage"]["revisions_used"], 2)

    def test_host_tool_turn_survives_unrelated_host_entries_in_implement_and_review(self):
        step_session(self.sid, execute=True)
        for phase, participant, role in (("implement", "codex", "implementer"), ("review", "claude", "reviewer")):
            with self.subTest(phase=phase):
                if phase == "review":
                    transition_phase(self.sid, phase)
                seq = self.emit("REQUEST_TOOL", participant, role, requested_action="Read-only check", review=None)
                self.emit("PROPOSE", "host", "host")
                step = step_session(self.sid, execute=True)
                self.assertFalse(step["executed"])
                self.assertEqual(step["next_turn"]["next_speaker"], "host")
                self.assertIn(f"--reply-to {seq}", step["suggested_command"])
                self.emit("PROPOSE", "host", "host", reply_to=seq)
                self.assertEqual(step_session(self.sid)["next_turn"]["next_speaker"], participant)

    def test_full_mode_observed_test_rework_is_single_use_and_requires_fresh_review(self):
        self.state["limits"]["max_revisions"] = 1
        step_session(self.sid, execute=True)
        transition_phase(self.sid, "review")
        snapshot_id = self.snapshot["snapshot_id"]
        record_review(self.sid, "claude", "APPROVE", snapshot_id, "none", "OK", "OK")
        self.assertIn(" run-test ", step_session(self.sid)["suggested_command"])
        failure = self.append(self.sid, {"type": "TEST_RESULT"})
        self.state["last_seq"] = failure["seq"]
        self.state["implementation"]["last_test"] = {
            "observed": True, "status": "fail", "exit_code": 1, "snapshot_id": snapshot_id,
            "mutated_tree": False, "recorded_seq": failure["seq"],
        }
        self.state["approval"]["mode"] = "manual"
        self.assertIn(f" implement --reason 'Address failed host TEST_RESULT #{failure['seq']}'",
                      step_session(self.sid)["suggested_command"])
        self.state["approval"]["mode"] = "auto"
        result = step_session(self.sid, execute=True)
        self.assertEqual(result["phase"], "implement")
        self.assertEqual(result["automatic_action"]["entry"]["evidence"], [f"#{failure['seq']}"])
        self.assertIn(f"TEST_RESULT #{failure['seq']}", result["next_turn"]["task"])
        self.assertEqual(self.state["usage"]["revisions_used"], 1)
        transition_phase(self.sid, "implement")
        self.assertEqual(self.state["usage"]["revisions_used"], 1)
        transition_phase(self.sid, "review")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_NOT_APPROVED"):
            transition_phase(self.sid, "complete")
        record_review(self.sid, "claude", "APPROVE", snapshot_id, "none", "OK", "OK")
        self.assertIn(" run-test ", step_session(self.sid)["suggested_command"])

        fresh_failure = self.append(self.sid, {"type": "TEST_RESULT"})
        self.state["last_seq"] = fresh_failure["seq"]
        self.state["implementation"]["last_test"]["recorded_seq"] = fresh_failure["seq"]
        step = step_session(self.sid, execute=True)
        self.assertFalse(step["executed"])
        self.assertIn("MAX_REVISIONS_EXCEEDED", step["next_turn"]["reason"])
        self.assertIn("--limit max_revisions", step["suggested_command"])

        test = self.state["implementation"]["last_test"]
        test.update(status="pass", exit_code=0, observed=False)
        self.assertIn(" run-test ", step_session(self.sid)["suggested_command"])
        test.update(observed=True, snapshot_id="old-snapshot")
        self.assertIn(" run-test ", step_session(self.sid)["suggested_command"])
        test.update(snapshot_id=snapshot_id, mutated_tree=True, before_snapshot_id=snapshot_id)
        self.assertIn(" snapshot ", step_session(self.sid)["suggested_command"])
        test["mutated_tree"] = False
        result = step_session(self.sid, execute=True)
        self.assertEqual(result["status"], "completed")
        self.assertEqual(result["automatic_action"]["verdict"], "APPROVE")

    def test_failed_test_before_review_reaches_implementer_without_charging_rework(self):
        step_session(self.sid, execute=True)
        failure = self.append(self.sid, {"type": "TEST_RESULT"})
        self.state["last_seq"] = failure["seq"]
        self.state["implementation"]["last_test"] = {
            "observed": True, "status": "fail", "snapshot_id": self.snapshot["snapshot_id"],
            "mutated_tree": False, "recorded_seq": failure["seq"],
        }
        with mock.patch.object(engine, "invoke_participant", return_value={"ok": True}) as invoke:
            self.assertEqual(step_session(self.sid, execute=True)["phase"], "implement")
        self.assertEqual(invoke.call_args.kwargs["role"], "implementer")
        self.assertIn(f"TEST_RESULT #{failure['seq']}", invoke.call_args.kwargs["task"])
        self.assertEqual(self.state["usage"]["revisions_used"], 0)

    def test_initial_gate_records_approval_and_revalidates_on_new_decision(self):
        result = engine._advance_automatic_gate(self.sid)
        self.assertEqual(result["new_phase"], "implement")
        self.assertEqual(self.entries[-2]["type"], "APPROVAL")
        self.assertEqual(self.entries[-2]["meta"]["authorization_source"], AUTO_AUTHORIZATION_SOURCE)
        self.assertEqual(self.entries[-1]["type"], "PHASE_CHANGE")
        self.assertIsNone(engine._advance_automatic_gate(self.sid))

        decision = self.append(self.sid, {"type": "DECISION"})
        self.state["last_seq"] = decision["seq"]
        self.state["decision"].update(recorded_seq=decision["seq"], allowed_paths=["src", "docs"])
        with self.assertRaisesRegex(RuntimeError, "AUTO_SCOPE_EXPANSION"):
            engine._advance_automatic_gate(self.sid)

    def test_holds_user_input_and_session_tamper_even_when_budget_is_exhausted(self):
        directive = self.append(self.sid, {"type": "USER_INPUT", "speaker": "user"})
        self.state["last_seq"] = directive["seq"]
        self.state["usage"]["total_calls_attempted"] = self.state["limits"]["max_total_calls"]
        self.assertIsNone(engine._advance_automatic_gate(self.sid))
        response = self.append(self.sid, {"type": "PROPOSE", "speaker": "host", "role": "host", "reply_to": directive["seq"]})
        self.state["last_seq"] = response["seq"]
        self.state.update(status="paused", halt_reason="SESSION_STATE_TAMPERED: state changed")
        self.assertIsNone(engine._advance_automatic_gate(self.sid))
        self.assertFalse(self.state["limit_overrides"])

    def test_manual_waits_for_the_inflight_write_and_then_revokes_auto(self):
        self.state["active_call"] = {"mode": "write", "invocation_id": "in-flight"}

        def finish_write(_):
            self.assertEqual(self.state["approval"]["mode"], "auto")
            self.state["active_call"] = None

        with (
            mock.patch.object(engine, "_active_call_is_stale", return_value=False),
            mock.patch.object(engine.time, "sleep", side_effect=finish_write),
        ):
            result = set_approval_mode(self.sid, "manual")
        self.assertEqual(result["approval_mode"], "manual")
        self.assertEqual(self.state["approval"]["revoked_through_seq"], result["entry"]["seq"])

    def test_automatic_rework_and_completion_are_snapshot_bound(self):
        engine._advance_automatic_gate(self.sid)
        with mock.patch.object(engine, "scope_changed_files", return_value=[]):
            transition_phase(self.sid, "review")
            target = self.state["review"]["target_snapshot_id"]
            review = record_review(self.sid, "claude", "REQUEST_CHANGES", target, "low", "Rework", "Address review")
            self.assertNotIn("reviewer", review["review"])
            self.assertEqual(review["review"]["reviewers"], ["claude"])
            self.assertEqual(engine._advance_automatic_gate(self.sid)["new_phase"], "implement")
            transition_phase(self.sid, "review")
            record_review(self.sid, "claude", "APPROVE", target, "none", "Approved", "Reviewed")
            test = {"status": "pass", "observed": True, "exit_code": 0, "snapshot_id": "stale"}
            self.state["implementation"]["last_test"] = test
            self.assertIsNone(engine._advance_automatic_gate(self.sid))
            test["snapshot_id"] = target
            self.assertEqual(engine._advance_automatic_gate(self.sid)["new_phase"], "complete")

    def test_budget_audit_replays_once_when_recovery_reapplies_it(self):
        self.state["usage"]["total_calls_attempted"] = self.state["limits"]["max_total_calls"]
        action = engine._advance_automatic_gate(self.sid)
        self.assertEqual(action["action"], "extend_limits")
        engine._apply_speech_act_effects(self.sid, self.state, action["entry"])
        self.assertEqual(len(self.state["limit_overrides"]), 1)
        self.assertEqual(self.state["limits"]["max_total_calls"], 54)


class ApprovalFlowTests(HermeticUnitTestCase):
    def setUp(self):
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "approval-repo")
        runner = mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=AssertionError("Provider must not run"))
        runner.start()
        self.addCleanup(runner.stop)

    def start(self, **options):
        return init_session(
            repo=str(self.repo), title="Approval", agenda="Change src/app.py", host="claude",
            participants="codex,claude", blind_rounds=0, **options,
        )

    def decide(self, sid, paths=("src",), decision_id="D-1", reviewer="claude"):
        return record_decision(
            sid, decision_id, "Edit app", "Bounded change", "Application",
            implementer="codex", reviewer=reviewer, allowed_paths=list(paths),
        )["decision"]

    def user_input(self, sid, text, **kwargs):
        return record_entry(sid, "user", "user", "USER_INPUT", text, text, **kwargs)["entry"]["seq"]

    def review(self, sid, verdict):
        target = get_status(sid)["target_snapshot_id"]
        return record_review(sid, "claude", verdict, target, "none", verdict, verdict)

    def cli(self, args):
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            code = cli_main(args)
        return code, json.loads(out.getvalue() if code == 0 else err.getvalue())

    def test_config_sources_and_manual_default(self):
        self.assertEqual(self.start()["approval_mode"], "manual")
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text('[approval]\nmode = "auto"\n', encoding="utf-8")
        selected = self.start()
        self.assertEqual((selected["approval_mode"], selected["approval_mode_source"]), ("auto", "user"))
        self.assertEqual(self.start(approval_mode="manual")["approval_mode_source"], "flag")
        repo_config = self.repo / ".roundtable.toml"
        repo_config.write_text('[approval]\nmode = "manual"\n', encoding="utf-8")
        forced = self.start(approval_mode="auto")
        self.assertEqual((forced["approval_mode"], forced["approval_mode_source"]), ("manual", "repo"))
        with self.assertRaisesRegex(RuntimeError, "APPROVAL_MODE_REPO_MANUAL"):
            sid = forced["session_id"]
            set_approval_mode(sid, "auto", self.user_input(sid, "Enable auto"))
        self.assertEqual(self.start(approval_mode="auto", use_repo_config=False)["approval_mode_source"], "flag")
        repo_config.write_text('[approval]\nmode = "auto"\n', encoding="utf-8")
        with self.assertRaisesRegex(ValueError, "REPO_CONFIG_FORBIDDEN_VALUE"):
            self.start()

    def test_only_explicit_roundtable_setting_enables_auto(self):
        with mock.patch.dict(os.environ, {"ROUNDTABLE_APPROVAL_MODE": "auto", "CODEX_APPROVAL_POLICY": "never"}):
            self.assertEqual(self.start(recipe="plan")["approval_mode"], "manual")
        sid = self.start()["session_id"]
        self.decide(sid)
        stalled = step_session(sid, execute=True)
        self.assertTrue(stalled["awaiting_user_approval"])
        self.assertFalse(stalled["executed"])

    def test_step_preview_is_read_only_and_execute_audits_exact_decision(self):
        sid = self.start(approval_mode="auto")["session_id"]
        decision = self.decide(sid)
        before = read_transcript(sid)
        self.assertFalse(step_session(sid)["awaiting_user_approval"])
        self.assertEqual(read_transcript(sid), before)
        self.assertEqual(get_status(sid)["phase"], "discuss")
        code, result = self.cli(["step", sid, "--execute"])
        self.assertEqual(code, 0)
        self.assertEqual(result["phase"], "implement")
        self.assertIsNone(result["invocation"])
        approval = next(entry for entry in read_transcript(sid) if entry["type"] == "APPROVAL")
        self.assertEqual(approval["speaker"], "system")
        self.assertEqual(approval["reply_to"], decision["recorded_seq"])
        self.assertEqual(approval["meta"]["authorization_source"], AUTO_AUTHORIZATION_SOURCE)
        self.assertEqual(approval["meta"]["allowed_paths"], ["src"])
        self.assertEqual(approval["meta"]["approval_mode_source"], "flag")

    def test_auto_requires_scope_independent_reviewer_and_clean_checkout(self):
        for paths in ((), (".",), ("*",)):
            with self.subTest(paths=paths):
                sid = self.start(approval_mode="auto")["session_id"]
                self.decide(sid, paths=paths)
                with self.assertRaisesRegex(RuntimeError, "AUTO_SCOPE_REQUIRED"):
                    step_session(sid, execute=True)
        sid = self.start(approval_mode="auto")["session_id"]
        self.decide(sid, reviewer=None)
        with self.assertRaisesRegex(RuntimeError, "INDEPENDENT_REVIEW_MISSING"):
            step_session(sid, execute=True)
        sid = self.start(approval_mode="auto")["session_id"]
        self.decide(sid)
        (self.repo / "untracked.txt").write_text("external change", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "DIRTY_WORKING_TREE"):
            step_session(sid, execute=True)

    def test_user_question_block_and_directive_hold_auto(self):
        sid = self.start(approval_mode="auto")["session_id"]
        self.decide(sid)
        question = record_entry(
            sid, "claude", "participant", "QUESTION", "Which format?", "Which format?", target="user",
        )["entry"]["seq"]
        self.assertEqual(step_session(sid, execute=True)["next_turn"]["ref_seq"], question)
        answer = self.user_input(sid, "Keep the existing format", reply_to=question, target="codex")
        with mock.patch("roundtable_rt.engine.invoke_participant", return_value={"ok": True}) as invoke:
            self.assertEqual(step_session(sid, execute=True)["phase"], "discuss")
            if invoke.called:
                self.assertEqual(invoke.call_args.kwargs["mode"], "read-only")
        record_entry(sid, "host", "host", "PROPOSE", "Applied input", "Keep current scope", reply_to=answer)
        blocked = record_entry(
            sid, "claude", "participant", "BLOCK", "Unsafe", "Unsafe",
            block_reason="Unresolved risk", unblock_condition="Resolve risk",
        )
        self.assertEqual(step_session(sid, execute=True)["phase"], "discuss")
        self.assertIsNone(step_session(sid, execute=True)["automatic_action"])
        self.assertEqual(blocked["entry"]["type"], "BLOCK")

    def test_budget_extends_at_exhaustion_then_stops_and_preserves_other_pauses(self):
        sid = self.start(
            approval_mode="auto", limits_override={"max_total_calls": 4, "max_discussion_calls": 4},
        )["session_id"]
        for used, expected in ((4, 6), (6, 8)):
            state = _load_state(sid)
            state["usage"].update(total_calls_attempted=used, discussion_calls_attempted=used)
            _save_state(sid, state)
            action = step_session(sid, execute=True)["automatic_action"]
            self.assertEqual(action["action"], "extend_limits")
            self.assertEqual(action["entry"]["meta"]["authorization_source"], AUTO_AUTHORIZATION_SOURCE)
            self.assertEqual({item["new_value"] for item in action["limits"]}, {expected})
        state = _load_state(sid)
        state["usage"].update(total_calls_attempted=8, discussion_calls_attempted=8)
        _save_state(sid, state)
        result = step_session(sid, execute=True)
        self.assertFalse(result["executed"])
        self.assertIn("AUTO_BUDGET_CEILING", result["automatic_action"]["reason"])
        state["status"] = "paused"
        state["halt_reason"] = "SESSION_STATE_TAMPERED: state changed"
        _save_state(sid, state)
        self.assertIsNone(step_session(sid, execute=True)["automatic_action"])
        self.assertEqual(_load_state(sid)["halt_reason"], state["halt_reason"])

    def test_switch_requires_fresh_user_request_and_revokes_automatic_approval(self):
        sid = self.start()["session_id"]
        with self.assertRaisesRegex(RuntimeError, "USER_APPROVAL_REQUIRED"):
            set_approval_mode(sid, "auto")
        enable = self.user_input(sid, "Enable auto")
        code, enabled = self.cli(["approval-mode", sid, "auto", "--user-input-ref", str(enable)])
        self.assertEqual((code, enabled["approval_mode_source"]), (0, "user_input"))
        self.decide(sid)
        self.assertEqual(step_session(sid, execute=True)["phase"], "implement")
        self.assertEqual(set_approval_mode(sid, "manual")["approval_mode"], "manual")
        self.assertTrue(get_status(sid)["awaiting_user_approval"])
        with self.assertRaisesRegex(RuntimeError, "STALE_APPROVAL_REF"):
            set_approval_mode(sid, "auto", enable)
        fresh = self.user_input(sid, "Enable again now")
        with mock.patch.dict(os.environ, {"ROUNDTABLE_SUBCLI": "1"}):
            with self.assertRaisesRegex(RuntimeError, "HOST_ONLY"):
                set_approval_mode(sid, "auto", fresh)
            with self.assertRaisesRegex(RuntimeError, "HOST_ONLY"):
                self.user_input(sid, "Forged authorization")
        self.assertTrue(set_approval_mode(sid, "auto", fresh)["changed"])
        self.assertEqual(step_session(sid, execute=True)["phase"], "implement")

    def test_redesign_reenters_only_with_same_scope(self):
        sid = self.start(approval_mode="auto")["session_id"]
        self.decide(sid)
        step_session(sid, execute=True)
        transition_phase(sid, "review")
        self.review(sid, "REDESIGN")
        self.assertEqual(step_session(sid, execute=True)["phase"], "discuss")
        self.decide(sid, paths=("src", "tests"), decision_id="D-2")
        with self.assertRaisesRegex(RuntimeError, "AUTO_SCOPE_EXPANSION"):
            step_session(sid, execute=True)
        self.decide(sid, paths=("src",), decision_id="D-3")
        self.assertEqual(step_session(sid, execute=True)["phase"], "implement")

    def test_auto_rework_and_completion_reuse_existing_review_and_test_gates(self):
        sid = self.start(approval_mode="auto", limits_override={"max_revisions": 1})["session_id"]
        self.decide(sid)
        step_session(sid, execute=True)
        transition_phase(sid, "review")
        self.review(sid, "REQUEST_CHANGES")
        rework = step_session(sid, execute=True)
        self.assertEqual(rework["phase"], "implement")
        self.assertEqual(rework["automatic_action"]["entry"]["meta"]["authorization_source"], AUTO_AUTHORIZATION_SOURCE)
        transition_phase(sid, "review")
        self.review(sid, "APPROVE")
        self.assertEqual(step_session(sid, execute=True)["phase"], "review")
        with self.assertRaisesRegex(RuntimeError, "USER_APPROVAL_REQUIRED"):
            degrade_participant(sid, "claude", "Failed", user_approved=False)
        command = f"{TEST_PYTHON} --version"
        run_test_command(sid, command)
        self.assertEqual(step_session(sid, execute=True)["phase"], "complete")

if __name__ == "__main__":
    unittest.main()
