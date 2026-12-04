"""Roundtable approval settings, automatic transitions, and safeguards."""

from __future__ import annotations

import io
import json
import os
import unittest
from contextlib import ExitStack, nullcontext, redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests._support import HermeticUnitTestCase, TEST_PYTHON, init_hermetic_git_repo

from roundtable_rt import config, engine
from roundtable_rt.approval_mode import automatic_limit_plan, pending_auto_input
from roundtable_rt.cli import main as cli_main
from roundtable_rt.config import render_config_template, validate_config_dict
from roundtable_rt.constants import AUTO_AUTHORIZATION_SOURCE, DEFAULT_LIMITS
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
from roundtable_rt.storage import read_transcript
from roundtable_rt.usage import init_usage_state


class ApprovalPolicyUnitTests(unittest.TestCase):
    def test_repo_config_only_accepts_manual_even_when_trusted(self):
        for trusted in (True, False):
            with self.subTest(trusted=trusted):
                accepted, errors = validate_config_dict(
                    {"approval.mode": "auto"}, is_repo_config=True, trust_repo_config=trusted,
                )
                self.assertEqual(accepted, {})
                self.assertIn("REPO_CONFIG_FORBIDDEN_VALUE", errors[0])
        accepted, errors = validate_config_dict({"approval.mode": "manual"}, is_repo_config=True)
        self.assertEqual(accepted, {"approval.mode": "manual"})
        self.assertEqual(errors, [])
        self.assertIn("[approval]", render_config_template("user"))
        self.assertIn("repo: may require manual approval", render_config_template("repo"))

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
                config.resolve_effective_config(repo_root=".", trust_repo_config=True)
            user_path.return_value.resolve.return_value = Path.cwd() / "repo-config.toml"
            with self.assertRaisesRegex(ValueError, "REPO_CONFIG_FORBIDDEN_VALUE"):
                config.resolve_effective_config(repo_root=".", use_repo_config=False)

    def test_limit_plan_uses_initial_limits_and_holds_on_any_ceiling(self):
        initial = {"max_total_calls": 5, "max_total_seconds": 40, "max_discussion_calls": 6}
        state = {
            "phase": "discuss", "status": "active", "approval": {"initial_limits": initial},
            "limits": {**initial, "max_no_progress": 3},
            "usage": {"total_calls_attempted": 5, "discussion_calls_attempted": 6,
                      "active_seconds_accumulated": 40.0, "no_progress_streak": 0},
        }
        updates, hold = automatic_limit_plan(state, 1)
        self.assertIsNone(hold)
        self.assertEqual(updates, {"max_total_calls": 8, "max_total_seconds": 60, "max_discussion_calls": 9})
        state["limits"].update(updates)
        state["usage"].update(total_calls_attempted=8, active_seconds_accumulated=79.5)
        self.assertEqual(
            automatic_limit_plan(state, 1),
            ({"max_total_calls": 10, "max_total_seconds": 80}, None),
        )
        state["usage"]["total_calls_attempted"] = 10
        updates, hold = automatic_limit_plan(state, 1)
        self.assertEqual(updates, {})
        self.assertIn("AUTO_BUDGET_CEILING", hold)
        state.update(status="paused", halt_reason="SESSION_STATE_TAMPERED: state changed")
        self.assertEqual(automatic_limit_plan(state, 1), ({}, None))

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
        for name, replacement in {
            "_load_state": mock.Mock(return_value=self.state),
            "_save_state": mock.Mock(),
            "session_lock": lambda _: nullcontext(),
            "read_transcript": lambda _: self.entries,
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
            self.start(trust_repo_config=True)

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
            approval_mode="auto", limits_override={"max_total_calls": 4, "max_discussion_calls": 4, "max_total_seconds": 60},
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
