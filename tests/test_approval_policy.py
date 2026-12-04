"""Session pre-approval policy: init-only opt-in, locked rechecks, host-only use, and honest audit records."""

from __future__ import annotations

import io
import json
import os
import subprocess
from contextlib import redirect_stderr, redirect_stdout
from unittest import mock

from tests._support import HermeticUnitTestCase, init_hermetic_git_repo

from roundtable_rt.approval_policy import AUTHORIZATION_SOURCE  # noqa: E402
from roundtable_rt.cli import main as cli_main  # noqa: E402
from roundtable_rt.constants import PREAPPROVAL_STATE_SCHEMA_VERSION  # noqa: E402
from roundtable_rt.engine import (  # noqa: E402
    add_knowledge,
    get_status,
    init_session,
    invoke_participant,
    override_limit,
    pause_session,
    record_decision,
    record_entry,
    recover_session,
    replace_participant_session,
    resume_session,
    snapshot_action,
    step_session,
    transition_phase,
    update_summary,
)
from roundtable_rt.engine_state import _load_state, _save_state  # noqa: E402
from roundtable_rt.storage import read_transcript, state_path, validate_state_schema  # noqa: E402


class _Base(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(
            self.tmp / "repo", {"src/app.py": "x = 1\n", "docs/readme.md": "doc\n"}
        )

    def start(self, **kw) -> str:
        kw.setdefault("participants", "codex,claude")
        kw.setdefault("host", "codex")
        kw.setdefault("blind_rounds", 0)
        return init_session(repo=str(self.repo), title="T", agenda="A", **kw)["session_id"]

    def decide(self, sid: str, paths=("src/",), decision_id: str = "D-1", reviewer: str | None = "codex") -> int:
        res = record_decision(
            sid, decision_id, "Opt", "Why", "src", implementer="claude", reviewer=reviewer,
            allowed_paths=list(paths),
        )
        return int(res["entry"]["seq"])

    def mutate(self, sid: str, fn) -> None:
        st = _load_state(sid)
        fn(st)
        _save_state(sid, st)

    def state_bytes(self, sid: str) -> bytes:
        return state_path(sid).read_bytes()


class InitPolicyTests(_Base):
    def test_manual_is_default_and_reports_manual(self) -> None:
        res = init_session(repo=str(self.repo), title="T", agenda="A", participants="codex,claude", host="codex")
        self.assertEqual(res["approval_policy"], {"mode": "manual"})
        st = _load_state(res["session_id"])
        self.assertNotIn("approval_policy", st)
        status = get_status(res["session_id"])
        self.assertEqual(status["approval_policy"], {"mode": "manual"})
        self.assertEqual(status["approval_candidates"], [])

    def test_rejects_empty_or_invalid_policies(self) -> None:
        bad = [
            ({"approval_policy": "auto"}, "EMPTY_APPROVAL_POLICY"),
            ({"auto_implement_paths": ["src"]}, "APPROVAL_POLICY_FLAGS_REQUIRE_AUTO"),
            ({"approval_policy": "manual", "auto_max_total_calls": 99}, "APPROVAL_POLICY_FLAGS_REQUIRE_AUTO"),
            ({"approval_policy": "auto", "auto_implement_paths": ["."]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_implement_paths": ["*"]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_implement_paths": ["src/*"]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_implement_paths": ["./"]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_implement_paths": ["/abs"]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_implement_paths": ["../x"]}, "INVALID_AUTO_IMPLEMENT_PATH"),
            ({"approval_policy": "auto", "auto_max_total_calls": 36}, "INVALID_AUTO_CAP"),
            ({"approval_policy": "auto", "auto_max_total_seconds": 2700}, "INVALID_AUTO_CAP"),
            (
                {"approval_policy": "auto", "auto_max_total_calls": 10, "limits_override": {"max_total_calls": 10}},
                "INVALID_AUTO_CAP",
            ),
            ({"approval_policy": "auto", "auto_implement_paths": ["src"], "mode": "plan"}, "AUTO_IMPLEMENT_REQUIRES_FULL_MODE"),
        ]
        for kw, code in bad:
            with self.subTest(kw=kw):
                with self.assertRaisesRegex(ValueError, code):
                    self.start(**kw)

    def test_auto_policy_records_grants_and_init_consent_ref(self) -> None:
        res = init_session(
            repo=str(self.repo), title="T", agenda="A", participants="codex,claude", host="codex",
            approval_policy="auto", auto_implement_paths=["src/", "src"], auto_max_total_calls=40,
        )
        self.assertEqual(res["approval_policy"]["implement_paths"], ["src"])
        self.assertEqual(res["approval_policy"]["extension_caps"], {"max_total_calls": 40})
        self.assertEqual(res["approval_policy"]["consent_ref"], 1)
        self.assertEqual(res["approval_policy"]["consent_source"], "init_flags")
        state = _load_state(res["session_id"])
        self.assertEqual(state["schema_version"], PREAPPROVAL_STATE_SCHEMA_VERSION)
        with self.assertRaisesRegex(ValueError, "UNSUPPORTED_STATE_SCHEMA"):
            validate_state_schema(state, max_version=4)
        seed = read_transcript(res["session_id"])[0]
        self.assertEqual(seed["type"], "USER_INPUT")
        self.assertIn("Approval Policy: auto", seed["content"])
        # Budget-only grants are allowed outside full mode.
        self.start(mode="discuss", approval_policy="auto", auto_max_total_seconds=3000)

    def test_subcli_cannot_start_a_session_with_automatic_grants(self) -> None:
        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        with self.assertRaisesRegex(RuntimeError, "PREAPPROVAL_HOST_ONLY"):
            self.start(approval_policy="auto", auto_implement_paths=["src"])

    def test_host_tool_permissions_never_create_a_policy(self) -> None:
        for key, val in (
            ("CLAUDE_CODE_PERMISSION_MODE", "bypassPermissions"),
            ("CODEX_SANDBOX", "danger-full-access"),
            ("CODEX_APPROVAL_POLICY", "never"),
        ):
            os.environ[key] = val
        sid = self.start()
        self.assertNotIn("approval_policy", _load_state(sid))
        self.decide(sid)
        with self.assertRaisesRegex(RuntimeError, "NO_IMPLEMENT_GRANT"):
            transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=2)
        with self.assertRaisesRegex(RuntimeError, "IMPLEMENTATION_APPROVAL_REQUIRED"):
            transition_phase(sid, "implement")


class ImplementPreapprovalTests(_Base):
    def start_auto(self, **kw) -> str:
        return self.start(approval_policy="auto", auto_implement_paths=["src"], **kw)

    def test_eligible_candidate_is_read_only_and_execution_records_host_source(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        before = self.state_bytes(sid)
        status = get_status(sid)
        step = step_session(sid)
        self.assertEqual(self.state_bytes(sid), before)
        cand = status["approval_candidates"][0]
        self.assertEqual(step["approval_candidates"][0]["action"], "implement")
        self.assertTrue(cand["eligible"], cand["reasons"])
        self.assertIn(f"--decision-ref {dseq}", cand["suggested_command"])
        self.assertIn("native chooser", cand["explanation"])
        # Manual suggestion stays the default suggestion; the host decides.
        self.assertIn("--user-approved", step["suggested_command"])

        res = transition_phase(sid, "implement", reason="Plan matches the request", use_preapproval=True, decision_ref=dseq)
        self.assertEqual(res["new_phase"], "implement")
        approval = [e for e in read_transcript(sid) if e["type"] == "APPROVAL"][-1]
        self.assertEqual(approval["speaker"], "codex")
        self.assertEqual(approval["role"], "host")
        self.assertEqual(approval["reply_to"], dseq)
        self.assertEqual(approval["meta"]["authorization_source"], AUTHORIZATION_SOURCE)
        self.assertEqual(approval["meta"]["consent_ref"], 1)
        self.assertEqual(approval["meta"]["decision_recorded_seq"], dseq)
        self.assertEqual(approval["meta"]["granted_paths"], ["src"])
        impl = _load_state(sid)["implementation"]
        self.assertEqual(impl["impl_approval_source"], AUTHORIZATION_SOURCE)
        self.assertEqual(impl["impl_approved_decision_seq"], dseq)

    def test_flag_validation_and_host_only(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        cases = [
            ({"user_approved": True}, "PREAPPROVAL_FLAG_CONFLICT"),
            ({"allow_dirty": True}, "PREAPPROVAL_FLAG_CONFLICT"),
            ({"allow_drift_override": True}, "PREAPPROVAL_FLAG_CONFLICT"),
            ({"approval_ref": 1}, "PREAPPROVAL_FLAG_CONFLICT"),
        ]
        for kw, code in cases:
            with self.subTest(kw=kw), self.assertRaisesRegex(ValueError, code):
                transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=dseq, **kw)
        with self.assertRaisesRegex(ValueError, "DECISION_REF_REQUIRED"):
            transition_phase(sid, "implement", reason="r", use_preapproval=True)
        with self.assertRaisesRegex(ValueError, "PREAPPROVAL_REASON_REQUIRED"):
            transition_phase(sid, "implement", use_preapproval=True, decision_ref=dseq)
        with self.assertRaisesRegex(ValueError, "PREAPPROVAL_PHASE_INVALID"):
            transition_phase(sid, "review", reason="r", use_preapproval=True, decision_ref=dseq)
        with self.assertRaisesRegex(ValueError, "DECISION_REF_REQUIRES_PREAPPROVAL"):
            transition_phase(sid, "implement", user_approved=True, decision_ref=dseq)
        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        with self.assertRaisesRegex(RuntimeError, "PREAPPROVAL_HOST_ONLY"):
            transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=dseq)
        os.environ.pop("ROUNDTABLE_SUBCLI")
        self.assertEqual(_load_state(sid)["phase"], "discuss")

    def assert_ineligible(self, sid: str, dseq: int, code: str) -> None:
        with self.assertRaisesRegex(RuntimeError, "PREAPPROVAL_INELIGIBLE.*" + code):
            transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=dseq)
        st = _load_state(sid)
        self.assertEqual(st["phase"], "discuss")
        self.assertIsNone(st["implementation"]["impl_approved_decision_id"])
        self.assertIsNone(st.get("writer"))

    def test_scope_and_decision_guards(self) -> None:
        sid = self.start_auto()
        self.assert_ineligible(sid, self.decide(sid, paths=("docs/",)), "PATHS_OUTSIDE_GRANT")
        self.assert_ineligible(sid, self.decide(sid, paths=("src/", "docs/")), "PATHS_OUTSIDE_GRANT")
        self.assert_ineligible(sid, self.decide(sid, paths=(".",)), "PATHS_OUTSIDE_GRANT")
        dseq = self.decide(sid, paths=("src/app.py",))
        self.assert_ineligible(sid, dseq - 1, "STALE_DECISION_REF")
        cand = get_status(sid)["approval_candidates"][0]
        self.assertTrue(cand["eligible"], cand["reasons"])

    def test_empty_decision_paths_need_manual_approval(self) -> None:
        sid = self.start_auto()
        self.assert_ineligible(sid, self.decide(sid, paths=()), "DECISION_PATHS_EMPTY")

    def test_reviewer_block_question_and_user_input_guards(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid, reviewer=None)
        self.mutate(sid, lambda st: st.update(reviewers=[]))
        self.assert_ineligible(sid, dseq, "NO_INDEPENDENT_REVIEWER")

        dseq = self.decide(sid)
        record_entry(sid, "codex", "participant", "BLOCK", "Hold", "Risk", block_reason="r", unblock_condition="c")
        self.assert_ineligible(sid, dseq, "UNRESOLVED_BLOCK")

        sid2 = self.start_auto()
        dseq2 = self.decide(sid2)
        record_entry(sid2, "codex", "participant", "QUESTION", "Q", "Which?", target="user")
        self.assert_ineligible(sid2, dseq2, "UNRESOLVED_QUESTION")

        sid3 = self.start_auto()
        dseq3 = self.decide(sid3)
        record_entry(sid3, "user", "user", "USER_INPUT", "Wait", "Change plan", target="moderator")
        self.assert_ineligible(sid3, dseq3, "PENDING_USER_INPUT")

    def test_new_user_input_without_target_invalidates_the_candidate(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        record_entry(sid, "user", "user", "USER_INPUT", "Wait", "Change plan")
        self.assert_ineligible(sid, dseq, "PENDING_USER_INPUT")

    def test_checkout_must_be_clean_and_unchanged_since_init(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        (self.repo / "src/app.py").write_text("x = 2\n", encoding="utf-8")
        self.assert_ineligible(sid, dseq, "DIRTY_WORKING_TREE")
        subprocess.run(["git", "commit", "-qam", "later"], cwd=self.repo, check=True)
        self.assert_ineligible(sid, dseq, "CHECKOUT_CHANGED_SINCE_INIT")
        snapshot_action(sid, "baseline")
        self.assert_ineligible(sid, dseq, "CHECKOUT_CHANGED_SINCE_INIT")
        self.assertFalse(_load_state(sid)["implementation"].get("pre_impl_snapshot"))

    def test_paused_session_is_not_eligible(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        pause_session(sid)
        before = self.state_bytes(sid)
        with self.assertRaisesRegex(RuntimeError, "PREAPPROVAL_INELIGIBLE.*SESSION_NOT_ACTIVE"):
            transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=dseq)
        self.assertEqual(self.state_bytes(sid), before)

    def test_new_decision_during_implementation_requires_approval_before_next_write(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid, paths=("src/app.py",))
        transition_phase(sid, "implement", reason="ok", use_preapproval=True, decision_ref=dseq)
        self.decide(sid, paths=("src/",))

        step = step_session(sid, execute=True)
        self.assertFalse(step["executed"])
        self.assertTrue(step["awaiting_user_approval"])
        self.assertEqual(step["next_turn"]["next_speaker"], "user")
        with self.assertRaisesRegex(RuntimeError, "IMPLEMENTATION_APPROVAL_REQUIRED"):
            invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)

    def test_new_user_input_holds_preapproved_write_until_explicit_reapproval(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        transition_phase(sid, "implement", reason="ok", use_preapproval=True, decision_ref=dseq)
        first_approval = next(e for e in read_transcript(sid) if e["type"] == "APPROVAL")
        self.assertEqual(_load_state(sid)["implementation"]["impl_approval_seq"], first_approval["seq"])
        prior_input = record_entry(sid, "user", "user", "USER_INPUT", "Wait", "Review the plan")["entry"]

        step = step_session(sid, execute=True)
        self.assertFalse(step["executed"])
        self.assertTrue(step["awaiting_user_approval"])
        self.assertEqual(step["next_turn"]["next_speaker"], "user")
        self.assertIn("PENDING_USER_INPUT", step["next_turn"]["reason"])
        before = self.state_bytes(sid)
        with (
            mock.patch("roundtable_rt.engine.capture_git_snapshot") as snapshot,
            mock.patch("roundtable_rt.engine.acquire_worktree_write_lock") as lock,
            self.assertRaisesRegex(RuntimeError, "PENDING_USER_INPUT"),
        ):
            invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)
        snapshot.assert_not_called()
        lock.assert_not_called()
        self.assertEqual(self.state_bytes(sid), before)

        with self.assertRaisesRegex(RuntimeError, "PENDING_USER_INPUT"):
            transition_phase(sid, "implement", user_approved=True)
        approval_input = record_entry(sid, "user", "user", "USER_INPUT", "Proceed", "Approve this decision",
                                      target="moderator")["entry"]
        with self.assertRaisesRegex(RuntimeError, "STALE_APPROVAL_REF"):
            transition_phase(sid, "implement", user_approved=True, approval_ref=prior_input["seq"])
        transition_phase(sid, "implement", user_approved=True, approval_ref=approval_input["seq"])
        approvals = [e for e in read_transcript(sid) if e["type"] == "APPROVAL"]
        self.assertEqual(len(approvals), 2)
        self.assertEqual(approvals[-1]["reply_to"], approval_input["seq"])
        impl = _load_state(sid)["implementation"]
        self.assertEqual(impl["impl_approval_source"], "user_approved")
        self.assertEqual(impl["impl_approval_seq"], approvals[-1]["seq"])
        self.assertEqual(impl["impl_approved_decision_seq"], dseq)
        self.assertEqual(step_session(sid)["next_turn"]["next_speaker"], "claude")
        self.assertTrue(invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)["ok"])

    def test_user_input_during_write_is_held_until_snapshot_is_adopted(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        transition_phase(sid, "implement", reason="ok", use_preapproval=True, decision_ref=dseq)
        before = _load_state(sid)["implementation"]["last_known_snapshot"]["snapshot_id"]
        user_input = (sid, "user", "user", "USER_INPUT", "Hold", "Review the plan")

        def runner(**kwargs):
            self.assertIsNone(_load_state(sid)["active_call"]["pid"])
            reserved_state = self.state_bytes(sid)
            transcript = read_transcript(sid)
            commands = (
                ("record", lambda: record_entry(*user_input)),
                ("override-limit", lambda: override_limit(sid, "max_total_calls", 40, "More calls", True)),
                ("override-limit --use-preapproval", lambda: override_limit(
                    sid, "max_total_calls", 40, "More calls", False, use_preapproval=True,
                )),
                ("knowledge", lambda: add_knowledge(sid, "A verified fact")),
                ("summary", lambda: update_summary(sid, "Work in progress")),
                ("replace-session", lambda: replace_participant_session(sid, "claude", "Thread lost")),
                ("snapshot --kind baseline", lambda: snapshot_action(sid, "baseline")),
            )
            for command, run in commands:
                with self.subTest(command=command), self.assertRaisesRegex(RuntimeError, "^CALL_IN_PROGRESS:"):
                    run()
            with mock.patch("roundtable_rt.engine.repair_transcript_tail") as repair:
                self.assertTrue(recover_session(sid)["in_progress"])
                self.assertTrue(resume_session(sid)["in_progress"])
                repair.assert_not_called()
            self.assertEqual(snapshot_action(sid, "check")["snapshot"]["snapshot_id"], before)
            self.assertEqual(self.state_bytes(sid), reserved_state)
            self.assertEqual(read_transcript(sid), transcript)
            (self.repo / "src/app.py").write_text("x = 2\n", encoding="utf-8")
            return {
                "ok": True, "spawned": True, "elapsed_seconds": 0.1,
                "speech_act": {
                    "type": "PROPOSE", "summary": "Updated app", "content": "Edited src/app.py",
                    "target": None, "reply_to": None, "evidence": [], "block_reason": None,
                    "unblock_condition": None, "requested_action": None, "knowledge_updates": [], "review": None,
                },
            }

        with mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=runner):
            result = invoke_participant(sid, "claude", "implementer", mode="write")
        self.assertTrue(result["ok"])
        self.assertNotEqual(_load_state(sid)["implementation"]["last_known_snapshot"]["snapshot_id"], before)

        record_entry(*user_input)
        with self.assertRaisesRegex(RuntimeError, "PENDING_USER_INPUT"):
            invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)
        approval = record_entry(sid, "user", "user", "USER_INPUT", "Proceed", "Approve this decision")["entry"]
        transition_phase(sid, "implement", user_approved=True, approval_ref=approval["seq"])
        self.assertTrue(invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)["ok"])

    def test_pending_directive_holds_older_preapprovals_without_a_stored_approval_seq(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid)
        transition_phase(sid, "implement", reason="ok", use_preapproval=True, decision_ref=dseq)
        self.mutate(sid, lambda st: st["implementation"].pop("impl_approval_seq"))
        self.assertEqual(step_session(sid)["next_turn"]["next_speaker"], "claude")

        def queue_directive(st):
            st["queue"].append({"kind": "USER_DIRECTIVE", "speaker": "moderator", "role": "moderator",
                                "priority": 1, "ref_seq": st["last_seq"], "reason": "Pending user directive"})

        self.mutate(sid, queue_directive)
        self.assertEqual(step_session(sid)["next_turn"]["next_speaker"], "user")
        with self.assertRaisesRegex(RuntimeError, "PENDING_USER_INPUT"):
            invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)

    def test_new_user_input_does_not_hold_a_manually_approved_write(self) -> None:
        sid = self.start_auto()
        self.decide(sid)
        transition_phase(sid, "implement", user_approved=True)
        record_entry(sid, "user", "user", "USER_INPUT", "Comment", "One more note", target="moderator")
        self.assertEqual(step_session(sid)["next_turn"]["next_speaker"], "claude")
        self.assertTrue(invoke_participant(sid, "claude", "implementer", mode="write", dry_run=True)["ok"])

    def test_only_first_implementation_and_no_widening_by_reused_decision_id(self) -> None:
        sid = self.start_auto()
        dseq = self.decide(sid, paths=("src/app.py",))
        transition_phase(sid, "implement", reason="ok", use_preapproval=True, decision_ref=dseq)
        transition_phase(sid, "review")
        # Same decision record: re-entry keeps the existing approval.
        transition_phase(sid, "implement")
        transition_phase(sid, "review")
        transition_phase(sid, "discuss")
        dseq2 = self.decide(sid, paths=("src/",))
        with self.assertRaisesRegex(RuntimeError, "IMPLEMENTATION_APPROVAL_REQUIRED"):
            transition_phase(sid, "implement")
        with self.assertRaisesRegex(RuntimeError, "NOT_FIRST_IMPLEMENTATION"):
            transition_phase(sid, "implement", reason="r", use_preapproval=True, decision_ref=dseq2)
        cand = get_status(sid)["approval_candidates"][0]
        self.assertFalse(cand["eligible"])
        self.assertIsNone(cand["suggested_command"])
        self.assertTrue(get_status(sid)["awaiting_user_approval"])
        transition_phase(sid, "implement", user_approved=True)
        self.assertNotEqual(_load_state(sid)["implementation"]["impl_approval_source"], AUTHORIZATION_SOURCE)

    def test_manual_reapproval_semantics_unchanged_for_older_records(self) -> None:
        sid = self.start()
        self.decide(sid)
        transition_phase(sid, "implement", user_approved=True)
        transition_phase(sid, "review")
        transition_phase(sid, "discuss")
        # Simulate a session written before this feature (no source/seq fields).
        self.mutate(sid, lambda st: (st["implementation"].pop("impl_approval_source", None),
                                     st["implementation"].pop("impl_approved_decision_seq", None)))
        self.decide(sid)
        transition_phase(sid, "implement")  # same decision id, manual source: previous behaviour kept


class BudgetPreapprovalTests(_Base):
    def start_budget(self, **kw) -> str:
        kw.setdefault("limits_override", {"max_total_calls": 2, "max_total_seconds": 60})
        kw.setdefault("auto_max_total_calls", 5)
        return self.start(approval_policy="auto", **kw)

    def exhaust_calls(self, sid: str, used: int, halt: str | None = None) -> None:
        def fn(st):
            st["usage"]["total_calls_attempted"] = used
            if halt is not None:
                st["status"] = "paused"
                st["halt_reason"] = halt
                st["usage"]["active_seconds_accumulated"] = 1.0
                st["usage"]["clock_running_since"] = None
        self.mutate(sid, fn)

    def test_extension_within_cap_resumes_and_records_bounds(self) -> None:
        sid = self.start_budget()
        with self.assertRaisesRegex(RuntimeError, "BUDGET_NOT_EXHAUSTED"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        self.exhaust_calls(sid, 2, "MAX_TOTAL_CALLS_REACHED (2/2)")
        before = self.state_bytes(sid)
        cand = get_status(sid)["approval_candidates"]
        self.assertEqual(self.state_bytes(sid), before)
        self.assertEqual(len(cand), 1)
        self.assertTrue(cand[0]["eligible"], cand[0]["reasons"])
        self.assertEqual(cand[0]["cap"], 5)
        self.assertIn("--value <NEW_LIMIT> --use-preapproval", cand[0]["suggested_command"])

        for bad in (2, 6):
            with self.subTest(value=bad), self.assertRaisesRegex(RuntimeError, "OUT_OF_BOUNDS"):
                override_limit(sid, "max_total_calls", bad, "more", False, use_preapproval=True)
        res = override_limit(sid, "max_total_calls", 4, "Need two more turns", False, use_preapproval=True)
        self.assertEqual(res["status"], "active")
        self.assertIsNone(res["halt_reason"])
        self.assertEqual(res["override"]["authorization_source"], AUTHORIZATION_SOURCE)
        self.assertEqual((res["override"]["cap"], res["override"]["used"]), (5, 2.0))
        entry = res["entry"]
        self.assertEqual((entry["speaker"], entry["role"], entry["type"]), ("codex", "host", "BUDGET_OVERRIDE"))
        self.assertEqual(entry["meta"]["consent_ref"], 1)
        self.assertEqual(entry["meta"]["prior_halt_reason"], "MAX_TOTAL_CALLS_REACHED (2/2)")

        # Cap still applies across repeated requests.
        self.exhaust_calls(sid, 4, "MAX_TOTAL_CALLS_REACHED (4/4)")
        with self.assertRaisesRegex(RuntimeError, "OUT_OF_BOUNDS"):
            override_limit(sid, "max_total_calls", 6, "more", False, use_preapproval=True)
        override_limit(sid, "max_total_calls", 5, "last", False, use_preapproval=True)
        self.exhaust_calls(sid, 5, "MAX_TOTAL_CALLS_REACHED (5/5)")
        with self.assertRaisesRegex(RuntimeError, "CAP_REACHED"):
            override_limit(sid, "max_total_calls", 6, "more", False, use_preapproval=True)
        self.assertFalse(get_status(sid)["approval_candidates"][0]["eligible"])

    def test_mixed_pause_keeps_unrelated_reasons(self) -> None:
        sid = self.start_budget()
        self.exhaust_calls(sid, 2, "MAX_TOTAL_CALLS_REACHED (2/2); DISCUSSION_STALLED (3/3 checks without progress)")
        res = override_limit(sid, "max_total_calls", 4, "more", False, use_preapproval=True)
        self.assertEqual(res["status"], "paused")
        self.assertEqual(res["halt_reason"], "DISCUSSION_STALLED (3/3 checks without progress)")

    def test_time_extension_does_not_clear_call_exhaustion(self) -> None:
        sid = self.start_budget(auto_max_total_calls=None, auto_max_total_seconds=120)

        def fn(st):
            st["usage"]["total_calls_attempted"] = 2
            st["usage"]["active_seconds_accumulated"] = 60.0
            st["usage"]["clock_running_since"] = None
            st["status"] = "paused"
            st["halt_reason"] = "MAX_TOTAL_TIME_REACHED (60s/60s)"
        self.mutate(sid, fn)
        with self.assertRaisesRegex(RuntimeError, "NO_EXTENSION_GRANT"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        res = override_limit(sid, "max_total_seconds", 90, "more time", False, use_preapproval=True)
        self.assertEqual(res["status"], "paused")
        self.assertTrue(res["halt_reason"].startswith("MAX_TOTAL_CALLS_REACHED"))
        self.assertEqual(_load_state(sid)["limits"]["max_total_seconds"], 90)

    def test_other_pauses_inflight_calls_blocks_and_limits_need_the_user(self) -> None:
        sid = self.start_budget()
        for halt in ("EXTERNAL_DRIFT_DETECTED: changed", "TIMEOUT (codex): slow", ""):
            with self.subTest(halt=halt):
                self.exhaust_calls(sid, 2, halt)
                if not halt:
                    self.mutate(sid, lambda st: st.update(halt_reason=None))
                with self.assertRaisesRegex(RuntimeError, "PAUSED_FOR_OTHER_REASON"):
                    override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        self.exhaust_calls(sid, 2, "MAX_TOTAL_CALLS_REACHED (2/2)")
        self.mutate(sid, lambda st: st.update(active_call={"participant": "claude", "pid": None}))
        with self.assertRaisesRegex(RuntimeError, "CALL_IN_PROGRESS"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        self.mutate(sid, lambda st: st.update(active_call=None))
        self.mutate(sid, lambda st: st.update(blocks=[{"seq": 1, "resolved": False}]))
        with self.assertRaisesRegex(RuntimeError, "UNRESOLVED_BLOCK"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        with self.assertRaisesRegex(RuntimeError, "LIMIT_NOT_EXTENDABLE"):
            override_limit(sid, "max_discussion_calls", 30, "more", False, use_preapproval=True)
        with self.assertRaisesRegex(ValueError, "PREAPPROVAL_FLAG_CONFLICT"):
            override_limit(sid, "max_total_calls", 3, "more", True, use_preapproval=True)
        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        with self.assertRaisesRegex(RuntimeError, "PREAPPROVAL_HOST_ONLY"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)
        os.environ.pop("ROUNDTABLE_SUBCLI")
        self.assertEqual(_load_state(sid)["limits"]["max_total_calls"], 2)

    def test_manually_paused_meeting_needs_an_explicit_resume(self) -> None:
        sid = self.start_budget()
        self.exhaust_calls(sid, 2)
        pause_session(sid, reason="MAX_TOTAL_CALLS_REACHED (2/2)")
        with self.assertRaisesRegex(RuntimeError, "PHASE_NOT_ELIGIBLE"):
            override_limit(sid, "max_total_calls", 3, "more", False, use_preapproval=True)

    def test_manual_override_unchanged_and_labelled(self) -> None:
        sid = self.start()
        with self.assertRaisesRegex(RuntimeError, "NO_EXTENSION_GRANT"):
            self.exhaust_calls(sid, 36, "MAX_TOTAL_CALLS_REACHED (36/36)")
            override_limit(sid, "max_total_calls", 40, "more", False, use_preapproval=True)
        self.exhaust_calls(sid, 36, "EXTERNAL_DRIFT_DETECTED: x")
        res = override_limit(sid, "max_total_calls", 40, "user said so", True)
        self.assertEqual(res["entry"]["speaker"], "user")
        self.assertEqual(res["override"]["authorization_source"], "user_approved")
        self.assertEqual(_load_state(sid)["status"], "active")

    def test_manual_override_preserves_session_tamper_pause(self) -> None:
        sid = self.start()
        halt = "SESSION_STATE_TAMPERED: transcript.jsonl modified unexpectedly during write turn"
        self.exhaust_calls(sid, 36, halt)

        result = override_limit(sid, "max_total_calls", 40, "Increase budget without resuming", True)

        self.assertEqual(result["limits"]["max_total_calls"], 40)
        self.assertEqual(result["entry"]["type"], "BUDGET_OVERRIDE")
        state = _load_state(sid)
        self.assertEqual(state["status"], "paused")
        self.assertEqual(state["halt_reason"], halt)
        self.assertIsNone(state["usage"]["clock_running_since"])


class CliPreapprovalTests(_Base):
    def run_cli(self, argv: list[str]) -> tuple[int, dict]:
        out, err = io.StringIO(), io.StringIO()
        with redirect_stdout(out), redirect_stderr(err):
            rc = cli_main(argv)
        text = out.getvalue() if rc == 0 else err.getvalue()
        return rc, json.loads(text) if text.strip() else {}

    def test_cli_round_trip(self) -> None:
        rc, res = self.run_cli([
            "init", "--repo", str(self.repo), "--title", "T", "--agenda", "A", "--host", "codex",
            "--participants", "codex,claude", "--blind-rounds", "0", "--approval-policy", "auto",
            "--auto-implement-path", "src", "--auto-max-total-calls", "40",
        ])
        self.assertEqual(rc, 0)
        sid = res["session_id"]
        self.assertEqual(res["approval_policy"]["extension_caps"], {"max_total_calls": 40})
        dseq = self.decide(sid)
        rc, res = self.run_cli(["step", sid])
        self.assertEqual(rc, 0)
        self.assertTrue(res["approval_candidates"][0]["eligible"])

        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        rc, err = self.run_cli(["phase", sid, "implement", "--use-preapproval", "--decision-ref", str(dseq), "--reason", "r"])
        self.assertEqual(rc, 1)
        self.assertIn("PREAPPROVAL_HOST_ONLY", err["error"])
        os.environ.pop("ROUNDTABLE_SUBCLI")

        rc, res = self.run_cli(["phase", sid, "implement", "--use-preapproval", "--decision-ref", str(dseq), "--reason", "fits"])
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["new_phase"], "implement")

        self.mutate(sid, lambda st: st["usage"].update(total_calls_attempted=36))
        rc, res = self.run_cli([
            "override-limit", sid, "--limit", "max_total_calls", "--value", "38", "--use-preapproval", "--reason", "more",
        ])
        self.assertEqual(rc, 0, res)
        self.assertEqual(res["limits"]["max_total_calls"], 38)

    def test_cli_rejects_empty_auto_policy(self) -> None:
        rc, err = self.run_cli([
            "init", "--repo", str(self.repo), "--title", "T", "--agenda", "A", "--approval-policy", "auto",
        ])
        self.assertEqual(rc, 1)
        self.assertIn("EMPTY_APPROVAL_POLICY", err["error"])
