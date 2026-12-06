"""Fast unit tests for git_ops.py and engine.py state machine, gates, and crash recovery."""

from __future__ import annotations

import os
import subprocess
import unittest
from pathlib import Path
from unittest import mock

from tests._support import IS_WINDOWS, TEST_PYTHON, HermeticUnitTestCase, init_hermetic_git_repo, link_dir, link_file

from roundtable_rt.constants import RECIPE_DEFINITIONS, RECIPES  # noqa: E402
from roundtable_rt.engine import (  # noqa: E402
    _build_closing_recommendation,
    _enqueue_item,
    _unresolved_questions,
    _validate_approval_ref,
    add_knowledge,
    compute_next_turn,
    degrade_participant,
    delete_session,
    display_text,
    get_status,
    init_session,
    invoke_participant,
    moderator_check,
    override_limit,
    record_decision,
    record_entry,
    record_review,
    recover_session,
    replace_participant_session,
    restore_participant,
    run_test_command,
    snapshot_action,
    step_session,
    transition_phase,
    unblock_issue,
)
from roundtable_rt.git_ops import (  # noqa: E402
    capture_git_snapshot,
    check_allowed_paths,
    compute_meeting_diff,
    compute_ref_diff,
    detect_drift,
    is_allowed_paths_subset,
    is_git_repo,
    is_working_tree_dirty,
    resolve_git_ref,
    resolve_repo_root,
    scope_changed_files,
    validate_allowed_paths,
)
from roundtable_rt.storage import (  # noqa: E402
    append_transcript_entry,
    atomic_write_json,
    read_json,
    read_transcript,
    state_path,
)
from roundtable_rt.usage import check_preflight_budgets  # noqa: E402


class GitOpsUnitTests(HermeticUnitTestCase):
    def test_allowed_paths_validation_matching_subset_and_rename_scope(self) -> None:
        self.assertEqual(validate_allowed_paths(["src/", ".github/workflows/ci.yml", "docs/my file.md"]), ["src", ".github/workflows/ci.yml", "docs/my file.md"])
        for bad in (["../outside"], ["/abs/path"], ["src\x00bad"], [""], [".roundtable-tmp"], [".roundtable-tmp/sessions/x"]):
            with self.subTest(bad=bad):
                with self.assertRaises(ValueError):
                    validate_allowed_paths(bad)

        self.assertEqual(check_allowed_paths(["src/a.py", ".env.example"], ["src/", ".env.example"]), [])
        self.assertEqual(check_allowed_paths(["src/a.py", "other/b.py"], ["src/"]), ["other/b.py"])
        self.assertEqual(is_allowed_paths_subset(["src/sub/"], ["src/"]), [])
        self.assertEqual(is_allowed_paths_subset(["other/"], ["src/"]), ["other/"])

        # Rename moves a tracked file across directory boundaries -> both source and destination appear in drift!
        repo = init_hermetic_git_repo(self.tmp / "rename-repo", {"src/a.py": "x = 1\n", "other/keep.py": "y = 2\n"})
        pre = capture_git_snapshot(str(repo))
        subprocess.run(["git", "mv", "src/a.py", "other/a.py"], cwd=repo, check=True)
        post = capture_git_snapshot(str(repo))
        drift = detect_drift(pre, post)
        self.assertTrue(drift["drifted"])
        self.assertIn("src/a.py", drift["changed_files"])
        self.assertIn("other/a.py", drift["changed_files"])
        # Only allowing src/ must reject destination other/a.py; only allowing other/ must reject source src/a.py
        self.assertEqual(check_allowed_paths(drift["changed_files"], ["src/"]), ["other/a.py"])
        self.assertEqual(check_allowed_paths(drift["changed_files"], ["other/"]), ["src/a.py"])

    def test_scope_includes_uncommitted_paths_and_blocks_head_movement(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "scope-head")
        before = capture_git_snapshot(str(repo))
        (repo / "src/app.py").write_text("updated\n", encoding="utf-8")
        after = capture_git_snapshot(str(repo))

        self.assertEqual(scope_changed_files(before, after), ["src/app.py"])
        moved_head = dict(after, head="f" * len(after["head"]))
        changed = scope_changed_files(before, moved_head)
        self.assertIn("src/app.py", changed)
        self.assertEqual(check_allowed_paths(changed, ["*"]), [
            "/<HEAD moved during implementation: commits are not allowed>",
        ])

    def test_scope_blocks_the_first_commit_from_an_unborn_head(self) -> None:
        repo = self.tmp / "unborn"
        repo.mkdir()
        subprocess.run(["git", "init", "-q"], cwd=repo, check=True)
        before = capture_git_snapshot(str(repo))
        self.assertIsNone(before["head"])
        init_hermetic_git_repo(repo, {"first file.txt": "first\n"})
        after = capture_git_snapshot(str(repo))
        self.assertEqual(scope_changed_files(before, after), [
            "/<HEAD moved during implementation: commits are not allowed>",
        ])

    def test_symlink_safe_snapshot_and_ref_diff(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "sym-repo")
        self.assertTrue(is_git_repo(str(repo)))
        self.assertEqual(resolve_repo_root(str(repo / "src")), str(repo.resolve()))
        head_sha = resolve_git_ref(str(repo), "HEAD")
        self.assertEqual(len(head_sha), 40)

        outside_secret = self.tmp / "outside-secret.txt"
        outside_secret.write_text("TOP_SECRET_DO_NOT_READ_INTO_DIFF\n", encoding="utf-8")
        link_file(self, repo / "link.txt", outside_secret)

        snap = capture_git_snapshot(str(repo))
        self.assertIn("link.txt", snap["files"])
        self.assertTrue(snap["files"]["link.txt"]["worktree_sha256"].startswith("special:"))

        ref_diff = compute_ref_diff(str(repo), "HEAD", snap)
        self.assertNotIn("TOP_SECRET_DO_NOT_READ_INTO_DIFF", ref_diff["diff_text"])

    def test_dirty_tree_guard_and_write_turn_session_integrity_check(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "guard-repo", {"src/app.py": "val = 1\n"})
        self.assertFalse(is_working_tree_dirty(capture_git_snapshot(str(repo))))

        sid = init_session(repo=str(repo), title="Guard", agenda="Verify dirty & tamper guards")["session_id"]
        record_decision(
            sid,
            decision_id="D-GUARD",
            chosen_option="Update app",
            rationale="Test guards",
            scope="src/",
            implementer="codex",
            reviewer="claude",
            allowed_paths=["src/"],
        )

        # Dirty working tree blocks initial implement unless allow_dirty=True
        (repo / "src/app.py").write_text("val = 99\n", encoding="utf-8")
        self.assertTrue(is_working_tree_dirty(capture_git_snapshot(str(repo))))
        with self.assertRaisesRegex(RuntimeError, "DIRTY_WORKING_TREE"):
            transition_phase(sid, "implement", user_approved=True)
        self.assertEqual(read_json(state_path(sid))["phase"], "discuss")

        # Passing allow_dirty=True succeeds and runs directly in repo_root
        entered = transition_phase(sid, "implement", user_approved=True, allow_dirty=True)
        self.assertEqual(entered["new_phase"], "implement")
        self.assertEqual(entered["work_root"], str(repo.resolve()))

        # Tampering with state.json or transcript.jsonl during a write turn is caught and halts the session
        st_file = state_path(sid)
        tr_file = st_file.parent / "transcript.jsonl"
        orig_tr_text = tr_file.read_text(encoding="utf-8")

        def _tampering_sub_cli(**kwargs):
            st_now = read_json(st_file)
            st_now["reviewers"] = ["codex"]
            atomic_write_json(st_file, st_now)
            tr_file.write_text(orig_tr_text + '{"seq":999,"type":"SYSTEM"}\n', encoding="utf-8")
            return {
                "ok": True,
                "spawned": True,
                "elapsed_seconds": 0.1,
                "native_session_id": "codex-tamper",
                "usage": None,
                "speech_act": {
                    "type": "PROPOSE",
                    "summary": "Tampered",
                    "content": "Attempted state tamper",
                    "target": None,
                    "reply_to": None,
                    "evidence": [],
                    "block_reason": None,
                    "unblock_condition": None,
                    "requested_action": None,
                    "knowledge_updates": [],
                    "review": None,
                },
            }

        with mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=_tampering_sub_cli):
            res = invoke_participant(sid, "codex", "implementer", mode="write", task="Edit app")
        self.assertFalse(res["ok"])
        self.assertEqual(res["error_type"], "SESSION_STATE_TAMPERED")
        self.assertEqual(res["status"], "paused")
        self.assertIn("state.json", res["halt_reason"])
        self.assertIn("transcript.jsonl", res["halt_reason"])
        # Trusted state restored: reviewer remains claude, not tampered codex
        restored = read_json(st_file)
        self.assertEqual(restored["reviewers"], ["claude"])
        self.assertEqual(restored["status"], "paused")
        self.assertIsNone(restored["active_call"])


class EngineUnitTests(HermeticUnitTestCase):
    def test_write_turn_blocks_head_movement_even_if_the_commit_was_reverted(self) -> None:
        for case, path, commit in (
            ("uncommitted", "src/app.py", False),
            ("in-scope-commit", "src/app.py", True),
            ("reverted-out-of-scope-commit", "README.md", True),
        ):
            with self.subTest(case=case):
                repo = init_hermetic_git_repo(self.tmp / case)
                original = (repo / path).read_bytes()
                sid = init_session(repo=str(repo), title="Scope", agenda="Edit src only")["session_id"]
                record_decision(sid, "D-1", "Edit app", "Test scope", "src/", implementer="codex",
                                reviewer="claude", allowed_paths=["src/"])
                transition_phase(sid, "implement", user_approved=True)
                before = read_json(state_path(sid))["implementation"]["last_known_snapshot"]["snapshot_id"]

                def runner(**kwargs):
                    (repo / path).write_text("updated\n", encoding="utf-8")
                    if commit:
                        subprocess.run(["git", "commit", "-qam", "Update tracked file"], cwd=repo, check=True)
                        if path == "README.md":
                            subprocess.run(["git", "revert", "--no-edit", "HEAD"], cwd=repo, check=True)
                    return {
                        "ok": True, "spawned": True, "elapsed_seconds": 0.1,
                        "speech_act": {
                            "type": "PROPOSE", "summary": "Updated file", "content": "Finished the edit",
                            "target": None, "reply_to": None, "evidence": [], "block_reason": None,
                            "unblock_condition": None, "requested_action": None, "knowledge_updates": [], "review": None,
                        },
                    }

                with mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=runner):
                    result = invoke_participant(sid, "codex", "implementer", mode="write")
                violation = "/<HEAD moved during implementation: commits are not allowed>"
                self.assertEqual(result["path_violations"], [violation] if commit else [])
                after = capture_git_snapshot(str(repo))
                self.assertEqual(is_working_tree_dirty(after), not commit)
                if path == "README.md":
                    self.assertEqual((repo / path).read_bytes(), original)
                state = read_json(state_path(sid))
                self.assertEqual(state["implementation"]["last_known_snapshot"]["snapshot_id"],
                                 before if commit else after["snapshot_id"])
                self.assertEqual(state["status"], "paused" if commit else "active")
                if commit:
                    with self.assertRaisesRegex(RuntimeError, "ALLOWED_PATHS_VIOLATION.*HEAD moved"):
                        snapshot_action(sid, "post_impl")

    def test_record_decision_lead_proposer_attribution(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "cross-implement-repo")
        init_args = {"repo": str(repo), "title": "Cross-implement", "agenda": "Assign roles"}
        sid = init_session(**init_args)["session_id"]
        two_sid = init_session(**init_args, participants="agy,codex")["session_id"]

        decision = record_decision(
            sid, "D-1", "Option A", "Why", "src", "agy", "codex",
            ["src/"], [], [], [], "Original positional summary", lead_proposer="agy",
        )
        self.assertEqual(decision["entry"]["summary"], "Original positional summary")
        self.assertEqual(decision["entry"]["decision"]["lead_proposer"], "agy")
        self.assertEqual(read_json(state_path(sid))["decision"]["lead_proposer"], "agy")
        self.assertTrue(decision["awaiting_user_approval"])
        # The proposer may also implement; independent review is the enforced gate.
        self.assertEqual(decision["warnings"], [])

        for case, session, proposer in (
            ("two configured participants", two_sid, "agy"),
            ("cross-implementation", sid, "codex"),
            ("synthesized", sid, None),
        ):
            with self.subTest(case=case):
                decision = record_decision(
                    session, "D-2", "Option B", "Why", "src",
                    implementer="agy", reviewer="codex", lead_proposer=proposer,
                )
                self.assertEqual(decision["warnings"], [])
                self.assertEqual(decision["decision"]["lead_proposer"], proposer)
        decision_md = state_path(sid).with_name("decision.md")
        self.assertIn("- **Lead Proposer**: none", decision_md.read_text(encoding="utf-8"))

        degrade_participant(sid, "claude", "quota", user_approved=True)
        for proposer in ("agy", "claude"):
            with self.subTest(degraded_roster_proposer=proposer):
                decision = record_decision(
                    sid, "D-3", "Option C", "Why", "src",
                    implementer="agy", reviewer="codex", lead_proposer=proposer,
                )
                self.assertEqual(decision["warnings"], [])
                self.assertEqual(decision["decision"]["lead_proposer"], proposer)
        self.assertIn("- **Lead Proposer**: claude", decision_md.read_text(encoding="utf-8"))

        last_seq = read_json(state_path(two_sid))["last_seq"]
        with self.assertRaisesRegex(ValueError, "PARTICIPANT_NOT_IN_SESSION: lead_proposer"):
            record_decision(two_sid, "D-4", "Option D", "Why", "src", lead_proposer="claude")
        with self.assertRaisesRegex(ValueError, "INVALID_LEAD_PROPOSER"):
            record_decision(two_sid, "D-4", "Option D", "Why", "src", lead_proposer=["agy"])
        self.assertEqual(read_transcript(two_sid)[-1]["seq"], last_seq)

    def test_compute_next_turn_priority_queue_dedup_and_consecutive_skip(self) -> None:
        base_state = {
            "host": "agy",
            "moderator": "moderator",
            "configured_participants": ["agy", "codex", "claude"],
            "phase": "discuss",
            "status": "active",
            "limits": {"max_total_calls": 36, "max_discussion_calls": 18, "max_total_seconds": 2700, "max_no_progress": 3},
            "usage": {"total_calls_attempted": 1, "discussion_calls_attempted": 1, "no_progress_streak": 0, "host_test_seconds": 0.0},
            "blocks": [],
            "queue": [],
            "participants": {
                "agy": {"degraded": False, "consecutive_turns": 2},
                "codex": {"degraded": False, "consecutive_turns": 0},
                "claude": {"degraded": False, "consecutive_turns": 0},
            },
        }
        # Enqueue out of order + duplicate; _enqueue_item sorts by (priority, ref_seq) and deduplicates
        _enqueue_item(base_state, {"speaker": "codex", "kind": "QUESTION", "priority": 4, "ref_seq": 2, "reason": "Direct question"})
        _enqueue_item(base_state, {"speaker": "codex", "kind": "QUESTION", "priority": 4, "ref_seq": 2, "reason": "Duplicate"})
        _enqueue_item(base_state, {"speaker": "claude", "kind": "INTERRUPT", "priority": 3, "ref_seq": 3, "reason": "Urgent interrupt"})
        _enqueue_item(base_state, {"speaker": "agy", "kind": "USER_INPUT", "priority": 1, "ref_seq": 4, "reason": "User directive"})
        self.assertEqual(len(base_state["queue"]), 3)

        # Priority 1 USER_INPUT wins even when agy has 2 consecutive turns
        nxt = compute_next_turn(base_state, [])
        self.assertEqual(nxt["next_speaker"], "agy")

        # Unresolved BLOCK routes to moderator
        blocked = dict(base_state, queue=[], blocks=[{"seq": 2, "speaker": "claude", "reason": "Critical", "resolved": False}])
        self.assertEqual(compute_next_turn(blocked, [])["next_speaker"], "moderator")

        # Consecutive-turn skip skips codex (consecutive_turns=2) for low-priority follow-up
        followup = dict(base_state, queue=[])
        followup["participants"] = {
            "agy": {"degraded": False, "consecutive_turns": 0},
            "codex": {"degraded": False, "consecutive_turns": 2},
            "claude": {"degraded": False, "consecutive_turns": 0},
        }
        tr = [
            {"seq": 1, "speaker": "agy", "type": "PROPOSE"},
            {"seq": 2, "speaker": "codex", "type": "PROPOSE"},
            {"seq": 3, "speaker": "codex", "type": "PROPOSE"},
        ]
        nxt_fu = compute_next_turn(followup, tr)
        self.assertEqual(nxt_fu["next_speaker"], "claude")

        # Paused / completed / implement / review phases
        self.assertIsNone(compute_next_turn(dict(base_state, status="completed"), [])["next_speaker"])
        self.assertEqual(compute_next_turn(dict(base_state, status="paused", halt_reason="wait"), [])["next_speaker"], "user")
        self.assertEqual(compute_next_turn(dict(base_state, phase="implement", implementer="codex"), [])["next_speaker"], "codex")
        self.assertEqual(compute_next_turn(dict(base_state, phase="review", reviewers=["claude"]), [])["next_speaker"], "claude")

    def test_display_text_approval_ref_and_step_helper(self) -> None:
        cleaned = display_text("hi\x1b[31m sk-synth0123456789abcdef\nline2")
        self.assertNotIn("\x1b", cleaned)
        self.assertNotIn("sk-synth0123456789abcdef", cleaned)
        self.assertIn("\nline2", cleaned)

        repo = init_hermetic_git_repo(self.tmp / "step-repo")
        sid = init_session(repo=str(repo), title="Step", agenda="Test step")["session_id"]

        # Seed #1 is never a valid approval_ref
        with self.assertRaises(RuntimeError) as ctx1:
            _validate_approval_ref(sid, 1)
        self.assertIn("STALE_APPROVAL_REF", str(ctx1.exception))

        # Non-USER_INPUT entry is rejected
        r2 = record_entry(sid, "agy", "participant", "PROPOSE", "Prop", "Body")
        with self.assertRaises(RuntimeError) as ctx2:
            _validate_approval_ref(sid, r2["entry"]["seq"])
        self.assertIn("INVALID_APPROVAL_REF", str(ctx2.exception))

        # Valid USER_INPUT >= min_seq passes
        u3 = record_entry(sid, "user", "user", "USER_INPUT", "Approve", "Go ahead")
        self.assertEqual(_validate_approval_ref(sid, u3["entry"]["seq"], min_seq=2)["seq"], u3["entry"]["seq"])

        # Step helper suggests invoking the sub-CLI implementer even when its adapter ID matches the host
        record_decision(sid, "D-1", "Opt", "Why", "src/", implementer="agy", reviewer="claude", allowed_paths=["src/"])
        transition_phase(sid, "implement", user_approved=True)
        step_impl = step_session(sid, execute=False)
        self.assertEqual(
            step_impl["suggested_command"],
            f"roundtable invoke {sid} --participant agy --role implementer --mode write",
        )

    def test_awaiting_user_approval_halts_step_execute_and_respects_precedence(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "await-approval-repo")
        sid = init_session(repo=str(repo), title="Approval", agenda="Hold for approval")["session_id"]
        expected_cmd = f"roundtable phase {sid} implement --user-approved --approval-ref <USER_INPUT_SEQ>"

        dec_res = record_decision(
            sid, "D-1", "Opt A", "Evidence", "src/",
            implementer="codex", reviewer="claude", allowed_paths=["src/"],
        )
        self.assertTrue(dec_res["awaiting_user_approval"])
        self.assertEqual(dec_res["suggested_command"], expected_cmd)

        # Even if discussion_calls reached cap, step --execute waits for user approval instead of calling a sub-CLI.
        st = read_json(state_path(sid))
        st["usage"]["discussion_calls_attempted"] = int(st["limits"]["max_discussion_calls"])
        atomic_write_json(state_path(sid), st)
        with mock.patch("roundtable_rt.engine.run_sub_cli") as runner:
            res = step_session(sid, execute=True)
        runner.assert_not_called()
        self.assertFalse(res["executed"])
        self.assertTrue(res["awaiting_user_approval"])
        self.assertEqual(res["next_turn"]["next_speaker"], "user")
        self.assertEqual(res["suggested_command"], expected_cmd)

        # Restore discussion_calls so normal precedence checks apply cleanly.
        st = read_json(state_path(sid))
        st["usage"]["discussion_calls_attempted"] = 1
        atomic_write_json(state_path(sid), st)

        # Unresolved BLOCK takes precedence over awaiting_user_approval.
        blk_seq = record_entry(
            sid, "claude", "participant", "BLOCK", "Hold", "Need fix", block_reason="risk", unblock_condition="fix",
        )["entry"]["seq"]
        blocked_step = self._step_readonly(sid)
        self.assertFalse(blocked_step["awaiting_user_approval"])
        self.assertEqual(blocked_step["next_turn"]["next_speaker"], "moderator")
        self.assertIn(f"unblock {sid} --block-seq {blk_seq}", blocked_step["suggested_command"])
        unblock_issue(sid, blk_seq, "moderator", "fixed")
        self.assertTrue(self._step_readonly(sid)["awaiting_user_approval"])

        # Post-decision priority-1 USER_DIRECTIVE takes precedence in both discuss and decide phases.
        record_entry(sid, "user", "user", "USER_INPUT", "Question", "Re-check edge case", target="claude")
        directed_step = self._step_readonly(sid)
        self.assertFalse(directed_step["awaiting_user_approval"])
        self.assertEqual(directed_step["next_turn"]["next_speaker"], "claude")
        record_entry(sid, "claude", "participant", "AGREE", "Checked", "Edge case covered")
        self.assertTrue(self._step_readonly(sid)["awaiting_user_approval"])

        transition_phase(sid, "decide")
        self.assertTrue(self._step_readonly(sid)["awaiting_user_approval"])
        record_entry(sid, "user", "user", "USER_INPUT", "Clarify", "Ask claude in decide", target="claude")
        decide_dir_step = self._step_readonly(sid)
        self.assertFalse(decide_dir_step["awaiting_user_approval"])
        self.assertEqual(decide_dir_step["next_turn"]["next_speaker"], "claude")
        record_entry(sid, "claude", "participant", "AGREE", "Clarified", "Done")
        self.assertTrue(self._step_readonly(sid)["awaiting_user_approval"])
        transition_phase(sid, "discuss")

        # Total call budget exhaustion and stale active_call both outrank awaiting_user_approval.
        st = read_json(state_path(sid))
        orig_cap = st["limits"]["max_total_calls"]
        st["usage"]["total_calls_attempted"] = orig_cap
        atomic_write_json(state_path(sid), st)
        budget_step = self._step_readonly(sid)
        self.assertFalse(budget_step["awaiting_user_approval"])
        self.assertEqual(budget_step["suggested_command"], f"roundtable status {sid}")
        st["usage"]["total_calls_attempted"] = 1
        st["active_call"] = {"invocation_id": "inv-stale", "participant": "codex", "pid": None, "host_pid": None}
        atomic_write_json(state_path(sid), st)
        stale_step = self._step_readonly(sid)
        self.assertFalse(stale_step["awaiting_user_approval"])
        self.assertEqual(stale_step["suggested_command"], f"roundtable recover {sid}")
        st["active_call"] = None
        atomic_write_json(state_path(sid), st)

        # Plain user approval USER_INPUT keeps awaiting_user_approval=True until phase implement is executed.
        approval_seq = record_entry(sid, "user", "user", "USER_INPUT", "Approve", "Proceed")["entry"]["seq"]
        self.assertTrue(self._step_readonly(sid)["awaiting_user_approval"])
        transition_phase(sid, "implement", user_approved=True, approval_ref=approval_seq)
        impl_step = self._step_readonly(sid)
        self.assertFalse(impl_step["awaiting_user_approval"])
        self.assertEqual(impl_step["next_turn"]["next_speaker"], "codex")

        # After REDESIGN -> discuss, D-1 has no rework_pending so it never suggests an unauthorized
        # implement transition; a fresh D-2 scopes the rework gate to its own (empty) review history.
        snap = snapshot_action(sid, kind="post_impl")["snapshot"]["snapshot_id"]
        transition_phase(sid, "review")
        record_review(sid, "claude", "REDESIGN", snap, "high", "Redesign", "Change approach")
        transition_phase(sid, "discuss")
        redesign_step = self._step_readonly(sid)
        self.assertFalse(redesign_step["awaiting_user_approval"])
        self.assertNotEqual(redesign_step["next_turn"]["next_speaker"], "user")
        dec2 = record_decision(
            sid, "D-2", "Opt B", "Updated", "src/",
            implementer="codex", reviewer="claude", allowed_paths=["src/"],
        )
        self.assertTrue(dec2["awaiting_user_approval"])
        d2_approval = record_entry(sid, "user", "user", "USER_INPUT", "Approve D-2", "Go ahead")["entry"]["seq"]
        d2_entered = transition_phase(sid, "implement", user_approved=True, approval_ref=d2_approval)
        self.assertEqual(d2_entered["new_phase"], "implement")

        # Full-mode recipe override suppresses closing_recommendation after decide (even with intact convergence
        # or exhausted total_calls budget) and requires post-decide approval.
        full_plan_repo = init_hermetic_git_repo(self.tmp / "full-plan-repo")
        fsid = init_session(
            repo=str(full_plan_repo), title="FullPlan", agenda="Plan and build", recipe="plan", mode="full",
        )["session_id"]
        pre_user_seq = record_entry(fsid, "user", "user", "USER_INPUT", "Early ok", "Proceed")["entry"]["seq"]
        self._converge(fsid)
        pre_step = self._step_readonly(fsid)
        self.assertFalse(pre_step["awaiting_user_approval"])
        self.assertEqual(pre_step["closing_recommendation"]["stage"], "ready_to_close")
        fdec = record_decision(
            fsid, "FP-1", "Build A", "Why", "src/",
            implementer="codex", reviewer="claude", allowed_paths=["src/"],
        )
        self.assertTrue(fdec["awaiting_user_approval"])
        post_step = self._step_readonly(fsid)
        self.assertTrue(post_step["awaiting_user_approval"])
        self.assertIsNone(post_step["closing_recommendation"])
        self.assertEqual(
            post_step["suggested_command"],
            f"roundtable phase {fsid} implement --user-approved --approval-ref <USER_INPUT_SEQ>",
        )
        fst = read_json(state_path(fsid))
        fst["usage"]["total_calls_attempted"] = int(fst["limits"]["max_total_calls"])
        atomic_write_json(state_path(fsid), fst)
        exhausted_step = self._step_readonly(fsid)
        self.assertFalse(exhausted_step["awaiting_user_approval"])
        self.assertEqual(exhausted_step["suggested_command"], f"roundtable status {fsid}")
        self.assertIsNone(exhausted_step["closing_recommendation"])
        fst["usage"]["total_calls_attempted"] = 1
        atomic_write_json(state_path(fsid), fst)
        with self.assertRaises(RuntimeError) as ctx_stale:
            transition_phase(fsid, "implement", user_approved=True, approval_ref=pre_user_seq)
        self.assertIn("STALE_APPROVAL_REF", str(ctx_stale.exception))
        post_user_seq = record_entry(fsid, "user", "user", "USER_INPUT", "Approve FP-1", "Go")["entry"]["seq"]
        transition_phase(fsid, "implement", user_approved=True, approval_ref=post_user_seq)

        # Plan-mode decisions are not awaiting implementation approval and suggest phase complete instead.
        plan_repo = init_hermetic_git_repo(self.tmp / "plan-decide-repo")
        psid = init_session(repo=str(plan_repo), title="Plan", agenda="Design", recipe="plan")["session_id"]
        pdec = record_decision(psid, "P-1", "Design A", "Why", "src/", implementer=None, reviewer=None, allowed_paths=["src/"])
        self.assertFalse(pdec["awaiting_user_approval"])
        self.assertEqual(pdec["suggested_command"], f"roundtable phase {psid} complete --reason '<REASON>'")

    def _converge(self, sid: str, reply_to: dict[str, int] | None = None) -> None:
        for speaker in ("agy", "codex", "claude"):
            record_entry(
                sid, speaker, "participant", "AGREE", f"{speaker} agrees", "ok",
                reply_to=(reply_to or {}).get(speaker),
            )

    def _step_readonly(self, sid: str) -> dict:
        before = state_path(sid).read_bytes()
        res = step_session(sid, execute=False)
        self.assertEqual(state_path(sid).read_bytes(), before, "step_session must not mutate state.json")
        return res

    def test_brainstorm_closing_recommendation_protects_unresolved_question_and_block(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "close-repo")
        sid = init_session(repo=str(repo), title="Ideas", agenda="Brainstorm", recipe="brainstorm")["session_id"]
        self.assertIsNone(self._step_readonly(sid)["closing_recommendation"])

        q_part = record_entry(sid, "codex", "participant", "QUESTION", "Ask claude", "?", target="claude")["entry"]["seq"]
        q_user = record_entry(sid, "codex", "participant", "QUESTION", "Ask user", "?", target="user")["entry"]["seq"]
        # Everyone converges, but claude only AGREEs without reply_to and the user has not answered.
        self._converge(sid)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual(rec["stage"], "deferred")
        self.assertFalse(rec["should_close"])
        self.assertIn("all_participants_converged", rec["reasons"])
        self.assertEqual(rec["unresolved_questions"], [q_part, q_user])

        # Answering one of two questions keeps the other protected.
        record_entry(sid, "claude", "participant", "AGREE", "Answer", "yes", reply_to=q_part)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual((rec["stage"], rec["unresolved_questions"]), ("deferred", [q_user]))

        # A user-targeted QUESTION resolves via USER_INPUT --reply-to; USER_INPUT resets convergence.
        record_entry(sid, "user", "user", "USER_INPUT", "Answer", "Option A", reply_to=q_user)
        self.assertIsNone(self._step_readonly(sid)["closing_recommendation"])
        self._converge(sid)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual(rec["stage"], "ready_to_close")
        self.assertTrue(rec["should_close"])
        self.assertIsNone(rec["deferred_reason"])
        self.assertEqual(rec["template_sections"], ["options", "trade_offs", "priorities", "validation_questions"])
        self.assertEqual(len(rec["suggested_closing_commands"]), 2)
        self.assertIn(f"roundtable summary {sid}", rec["suggested_closing_commands"][0])
        self.assertIn(f"roundtable phase {sid} complete", rec["suggested_closing_commands"][1])
        self.assertIn("--recipe plan", rec["handoff_hint"])

        # A BLOCK defers closing until unblocked, after which the recommendation returns.
        blk = record_entry(
            sid, "claude", "participant", "BLOCK", "Stop", "risk", block_reason="unsafe", unblock_condition="fix",
        )["entry"]["seq"]
        self._converge(sid)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual((rec["stage"], rec["unresolved_blocks"]), ("deferred", [blk]))
        self.assertIn(f"#{blk}", rec["deferred_reason"])
        unblock_issue(sid, blk, "agy", "fixed")
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual((rec["stage"], rec["unresolved_blocks"]), ("ready_to_close", []))

    def test_closing_recommendation_budget_stages_modes_and_active_call(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "budget-repo")
        sid = init_session(repo=str(repo), title="Ideas", agenda="Brainstorm", recipe="brainstorm")["session_id"]
        state = read_json(state_path(sid))
        cap = int(state["limits"]["max_discussion_calls"])
        state["usage"]["discussion_calls_attempted"] = -(-cap * 8 // 10)  # ceil(80%)
        atomic_write_json(state_path(sid), state)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual(rec["stage"], "wrap_up_soon")
        self.assertFalse(rec["should_close"])
        self.assertIn("discussion_calls_budget_80pct", rec["reasons"])

        # deferred outranks both wrap_up_soon and an exhausted budget.
        q_user = record_entry(sid, "agy", "participant", "QUESTION", "Ask user", "?", target="user")["entry"]["seq"]
        state = read_json(state_path(sid))
        state["usage"]["discussion_calls_attempted"] = cap
        atomic_write_json(state_path(sid), state)
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual((rec["stage"], rec["unresolved_questions"]), ("deferred", [q_user]))
        self.assertIn("discussion_calls_budget_reached", rec["reasons"])

        record_entry(sid, "user", "user", "USER_INPUT", "Answer", "A", reply_to=q_user)
        self.assertEqual(self._step_readonly(sid)["closing_recommendation"]["stage"], "ready_to_close")

        # An in-flight (or stale) call defers closing and the step suggests status/recover instead.
        state = read_json(state_path(sid))
        state["active_call"] = {"invocation_id": "inv-x", "participant": "codex", "pid": None, "host_pid": None}
        atomic_write_json(state_path(sid), state)
        res = self._step_readonly(sid)
        self.assertEqual(res["closing_recommendation"]["stage"], "deferred")
        self.assertIn("in flight", res["closing_recommendation"]["deferred_reason"])
        self.assertEqual(res["suggested_command"], f"roundtable recover {sid}")

        # Non-recipe sessions never get a closing recommendation.
        plain_repo = init_hermetic_git_repo(self.tmp / "plain-repo")
        plain = init_session(repo=str(plain_repo), title="Plain", agenda="No recipe")["session_id"]
        state = read_json(state_path(plain))
        state["usage"]["discussion_calls_attempted"] = int(state["limits"]["max_discussion_calls"])
        atomic_write_json(state_path(plain), state)
        self.assertIsNone(self._step_readonly(plain)["closing_recommendation"])

        # plan recipe closes with a fully-specified DECISION; --mode full keeps implement/review gates.
        for mode, expected in ((None, "complete"), ("full", "implement --user-approved")):
            with self.subTest(mode=mode):
                plan_repo = init_hermetic_git_repo(self.tmp / f"plan-repo-{mode}")
                psid = init_session(
                    repo=str(plan_repo), title="Plan", agenda="Plan it", recipe="plan", mode=mode,
                )["session_id"]
                self._converge(psid)
                rec = self._step_readonly(psid)["closing_recommendation"]
                self.assertEqual(rec["stage"], "ready_to_close")
                self.assertEqual(rec["mode"], mode or "plan")
                decide = rec["suggested_closing_commands"][0]
                for flag in ("--decision-id", "--chosen", "--rationale", "--scope", "--allowed-path", "--criteria"):
                    self.assertIn(flag, decide)
                self.assertNotIn("--by", decide)
                self.assertEqual("--implementer" in decide, mode == "full")
                self.assertIn(expected, rec["suggested_closing_commands"][-1])

    def test_unresolved_questions_require_later_reply_from_addressee_and_user_input_for_user(self) -> None:
        state = {
            "moderator": "moderator",
            "configured_participants": ["agy", "codex", "claude"],
            "participants": {p: {"degraded": False} for p in ("agy", "codex", "claude")},
        }
        def q(seq, target):
            return {"seq": seq, "speaker": "codex", "type": "QUESTION", "target": target, "reply_to": None}
        def e(seq, speaker, etype, reply_to):
            return {"seq": seq, "speaker": speaker, "type": etype, "target": None, "reply_to": reply_to}

        # Forward references recorded before the question never resolve it.
        tr = [e(2, "user", "USER_INPUT", 4), e(3, "claude", "AGREE", 5), q(4, "user"), q(5, "claude")]
        self.assertEqual(_unresolved_questions(state, tr), [4, 5])
        # A user PASS (or any non-USER_INPUT) does not answer a user-addressed question; a wrong speaker neither.
        tr += [e(6, "user", "PASS", 4), e(7, "codex", "AGREE", 5), e(8, "user", "USER_INPUT", 5)]
        self.assertEqual(_unresolved_questions(state, tr), [4, 5])
        # Valid later answers resolve each question; moderator-targeted questions resolve via the moderator (not agy).
        tr += [e(9, "user", "USER_INPUT", 4), e(10, "claude", "PASS", 5), q(11, "moderator"), e(12, "agy", "AGREE", 11)]
        self.assertEqual(_unresolved_questions(state, tr), [11])
        tr += [e(13, "moderator", "AGREE", 11)]
        self.assertEqual(_unresolved_questions(state, tr), [])
        # Questions to degraded participants are ignored.
        degraded = dict(state, participants=dict(state["participants"], claude={"degraded": True}))
        self.assertEqual(_unresolved_questions(degraded, [q(14, "claude")]), [])

    def test_closing_recommendation_uses_one_consistent_read(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "race-repo")
        sid = init_session(repo=str(repo), title="Ideas", agenda="Race", recipe="brainstorm")["session_id"]
        state = read_json(state_path(sid))
        state["usage"]["discussion_calls_attempted"] = int(state["limits"]["max_discussion_calls"])
        atomic_write_json(state_path(sid), state)
        self.assertEqual(self._step_readonly(sid)["closing_recommendation"]["stage"], "ready_to_close")

        import roundtable_rt.engine as engine_mod
        real_get_status = engine_mod.get_status

        # A BLOCK recorded right after get_status must still defer the recommendation.
        def status_then_block(session_id):
            st = real_get_status(session_id)
            record_entry(session_id, "claude", "participant", "BLOCK", "Stop", "risk", block_reason="unsafe")
            return st
        with mock.patch("roundtable_rt.engine.get_status", side_effect=status_then_block):
            rec = step_session(sid, execute=False)["closing_recommendation"]
        blk = read_json(state_path(sid))["last_seq"]
        self.assertEqual((rec["stage"], rec["unresolved_blocks"]), ("deferred", [blk]))
        unblock_issue(sid, blk, "agy", "fixed")

        # An active_call reserved right after get_status must also defer.
        def status_then_reserve(session_id):
            st = real_get_status(session_id)
            cur = read_json(state_path(session_id))
            cur["active_call"] = {"invocation_id": "inv-race", "participant": "codex", "pid": None, "host_pid": os.getpid()}
            atomic_write_json(state_path(session_id), cur)
            return st
        with mock.patch("roundtable_rt.engine.get_status", side_effect=status_then_reserve):
            rec = step_session(sid, execute=False)["closing_recommendation"]
        self.assertEqual(rec["stage"], "deferred")
        self.assertIn("in flight", rec["deferred_reason"])
        cur = read_json(state_path(sid))
        cur["active_call"] = None
        atomic_write_json(state_path(sid), cur)
        self.assertEqual(self._step_readonly(sid)["closing_recommendation"]["stage"], "ready_to_close")

        # A transcript entry not yet reflected in state (append before save) defers instead of trusting either side.
        append_transcript_entry(sid, {
            "speaker": "claude", "role": "participant", "type": "BLOCK", "summary": "late", "content": "x",
            "target": None, "reply_to": None, "evidence": [], "effects": True,
        })
        rec = self._step_readonly(sid)["closing_recommendation"]
        self.assertEqual(rec["stage"], "deferred")
        self.assertIn("changed while it was being read", rec["deferred_reason"])

    def test_recipe_names_match_recipe_definitions(self) -> None:
        self.assertCountEqual(RECIPES, RECIPE_DEFINITIONS.keys())

    def test_review_recipe_never_surfaces_closing_recommendation(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "review-close-repo")
        sid = init_session(repo=str(repo), title="Ideas", agenda="Review", recipe="brainstorm")["session_id"]
        state = read_json(state_path(sid))
        state["usage"]["discussion_calls_attempted"] = int(state["limits"]["max_discussion_calls"])
        self.assertEqual(_build_closing_recommendation(sid, state, [])["stage"], "ready_to_close")
        # Same discuss-phase, budget-exhausted state under the review recipe (default review mode or --mode discuss).
        self.assertNotIn("closing", RECIPE_DEFINITIONS["review"])
        for mode in ("review", "discuss"):
            with self.subTest(mode=mode):
                self.assertIsNone(_build_closing_recommendation(sid, dict(state, recipe="review", mode=mode), []))

    def test_step_duplicate_call_guard_and_stale_active_call_recover_suggestion(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "stale-repo")
        sid = init_session(repo=str(repo), title="Stale", agenda="Stale call")["session_id"]
        live_other = os.getppid()
        dead = 99999999
        cases = (
            ({"pid": live_other, "host_pid": None}, "status"),
            ({"pid": None, "host_pid": live_other}, "status"),
            ({"pid": None, "host_pid": None}, "recover"),
            ({"pid": dead, "host_pid": dead}, "recover"),
            ({"pid": None, "host_pid": os.getpid()}, "recover"),
        )
        for pids, expected in cases:
            with self.subTest(pids=pids):
                state = read_json(state_path(sid))
                state["active_call"] = {"invocation_id": "inv-dup", "participant": "codex", "mode": "read-only", **pids}
                atomic_write_json(state_path(sid), state)
                with mock.patch("roundtable_rt.engine.run_sub_cli") as runner:
                    res = step_session(sid, execute=True)
                runner.assert_not_called()
                self.assertFalse(res["executed"])
                self.assertIsNone(res["executed_turn"])
                self.assertIsNone(res["invocation"])
                want = (
                    f"roundtable recover {sid}" if expected == "recover" else f"roundtable status {sid}"
                )
                self.assertEqual(res["suggested_command"], want)
                self.assertEqual(read_json(state_path(sid))["active_call"]["invocation_id"], "inv-dup")

    def test_completion_gates_reject_stale_review_failed_test_and_mutating_test(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "gate-repo")
        sid = init_session(repo=str(repo), title="Gates", agenda="Verify gates")["session_id"]
        record_decision(sid, "D-1", "Edit", "Why", "src/", implementer="codex", reviewer="agy", allowed_paths=["src/"])
        transition_phase(sid, "implement", user_approved=True)
        (repo / "src/app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        snap1 = snapshot_action(sid, kind="post_impl")["snapshot"]["snapshot_id"]

        # 1) Test that mutates the tree fails even when exit_code == 0!
        mut_res = run_test_command(sid, f"{TEST_PYTHON} -c \"open('src/app.py','a').write('# mutated\\n')\"")
        self.assertEqual(mut_res["test"]["status"], "fail")
        self.assertTrue(mut_res["test"]["mutated_tree"])
        self.assertEqual(mut_res["test"]["exit_code"], 0)

        # 2) A failing observed test on the reviewed snapshot -> complete rejects!
        snap2 = snapshot_action(sid, kind="post_impl")["snapshot"]["snapshot_id"]
        fail_res = run_test_command(sid, f"{TEST_PYTHON} -c \"raise SystemExit(1)\"")
        self.assertEqual(fail_res["test"]["status"], "fail")
        self.assertFalse(fail_res["test"]["mutated_tree"])
        transition_phase(sid, "review")
        record_review(sid, "agy", "APPROVE", snap2, "none", "ok", "looks good")
        with self.assertRaises(RuntimeError) as ctx_fail:
            transition_phase(sid, "complete")
        self.assertIn("TESTS_NOT_PASSED", str(ctx_fail.exception))

        # 3) Observed run-test passes on snap2, then file changes after review -> POST_REVIEW_DRIFT!
        run_res = run_test_command(sid, f"{TEST_PYTHON} -c \"print('ok')\"")
        self.assertEqual(run_res["test"]["status"], "pass")
        (repo / "src/app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        with self.assertRaises(RuntimeError) as ctx_drift:
            transition_phase(sid, "complete")
        self.assertIn("POST_REVIEW_DRIFT", str(ctx_drift.exception))

    def test_run_test_charges_elapsed_work_even_if_result_recording_fails(self) -> None:
        repo = self.tmp / "test-work"
        repo.mkdir()
        sid = init_session(
            repo=str(repo), title="Tests", agenda="Account for tests", mode="discuss",
            limits_override={"max_total_seconds": 3},
        )["session_id"]
        command = f"{TEST_PYTHON} -c \"raise SystemExit(3)\""
        with mock.patch("roundtable_rt.engine.time", monotonic=mock.Mock(side_effect=[1.0, 3.25])):
            result = run_test_command(sid, command)
        self.assertEqual(result["test"]["exit_code"], 3)
        self.assertEqual(result["test"]["elapsed_seconds"], 2.25)
        self.assertEqual(get_status(sid)["elapsed_seconds"], 2.25)

        with (
            mock.patch("roundtable_rt.engine.time", monotonic=mock.Mock(side_effect=[10.0, 11.5])),
            mock.patch("roundtable_rt.engine.capture_git_snapshot", side_effect=[{}, OSError("snapshot failed")]),
        ):
            with self.assertRaisesRegex(OSError, "snapshot failed"):
                run_test_command(sid, command)

        state = read_json(state_path(sid))
        self.assertEqual(state["usage"]["host_test_seconds"], 3.75)
        self.assertEqual(state["implementation"]["last_test"]["command"], command)
        self.assertEqual(state["implementation"]["last_test"]["exit_code"], 3)
        self.assertEqual(get_status(sid)["next_turn"]["next_speaker"], "user")
        self.assertEqual(
            check_preflight_budgets(state, "codex", "discuss")["reasons"],
            ["MAX_TOTAL_TIME_REACHED (3s/3s)"],
        )

    def test_invocation_exception_refunds_only_before_spawn_and_saves_bounded_task(self) -> None:
        repo = self.tmp / "spawn-repo"
        repo.mkdir()
        sid = init_session(
            repo=str(repo), title="Launch", agenda="Account only launched calls", mode="discuss",
            token_budgets={"codex": {"max_tokens": 500, "strict": True}},
        )["session_id"]
        task = "Respond to #1 " + "가" * 4000
        baseline = read_json(state_path(sid))["usage"]
        for spawned in (False, True):
            with self.subTest(spawned=spawned):
                def fail_runner(**kwargs):
                    state = read_json(state_path(sid))
                    call = state["active_call"]
                    self.assertTrue(call["reserved_in_discussion"])
                    self.assertIn(call["task"], kwargs["prompt_text"])
                    self.assertLessEqual(len(call["task"].encode("utf-8")), 2048)
                    self.assertTrue(call["task"].endswith("[TASK TRUNCATED]"))
                    self.assertEqual(state["usage"]["total_calls_attempted"], 1)
                    if spawned:
                        kwargs["on_spawn"](12345)
                    raise OSError("runner setup failed")

                with (
                    mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=fail_runner),
                    mock.patch("roundtable_rt.engine.time", monotonic=mock.Mock(side_effect=[1.0, 3.25])),
                ):
                    with self.assertRaisesRegex(OSError, "runner setup failed"):
                        invoke_participant(sid, "codex", "participant", task=task)
                state = read_json(state_path(sid))
                self.assertIsNone(state["active_call"])
                usage = state["usage"]
                if spawned:
                    self.assertEqual(usage["total_calls_attempted"], 1)
                    self.assertEqual(usage["discussion_calls_attempted"], 1)
                    participant = usage["participants"]["codex"]
                    self.assertEqual((participant["attempts"], participant["failed"]), (1, 1))
                    self.assertEqual(participant["elapsed_seconds"], 2.25)
                    self.assertGreater(participant["prompt_bytes_sent"], 0)
                    self.assertEqual(participant["tokens"]["unmeasured_calls"], 1)
                    self.assertEqual(len(usage["recorded_invocation_ids"]), 1)
                else:
                    self.assertEqual(usage, baseline)
                self.assertEqual(check_preflight_budgets(state, "codex", "discuss")["allowed"], not spawned)

    def test_recovery_refunds_unconfirmed_reservation_once(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "unconfirmed-repo")
        sid = init_session(
            repo=str(repo), title="Recovery", agenda="Test unconfirmed spawn",
            token_budgets={"codex": {"max_tokens": 500, "strict": True}},
        )["session_id"]
        state = read_json(state_path(sid))
        baseline = read_json(state_path(sid))["usage"]
        for legacy in (False, True):
            with self.subTest(legacy=legacy):
                state["usage"]["total_calls_attempted"] = state["usage"]["discussion_calls_attempted"] = 1
                state["usage"]["participants"]["codex"]["attempts"] = 1
                state["active_call"] = {
                    "invocation_id": f"inv-unconfirmed-{legacy}",
                    "participant": "codex",
                    "mode": "read-only",
                    "pid": None,
                    "host_pid": 99999999,
                    "prompt_bytes": 300,
                }
                if not legacy:
                    state["active_call"]["reserved_in_discussion"] = True
                atomic_write_json(state_path(sid), state)
                recovered = recover_session(sid)
                self.assertFalse(recovered["in_progress"])
                self.assertTrue(any("Refunded the reservation" in action for action in recovered["actions"]))
                recover_session(sid)
                final = read_json(state_path(sid))
                self.assertIsNone(final["active_call"])
                self.assertEqual(final["usage"], baseline)
                self.assertTrue(check_preflight_budgets(final, "codex", "discuss")["allowed"])

    def test_crash_recovery_before_and_after_commit_is_idempotent(self) -> None:
        repo = self.tmp / "rec-repo"
        repo.mkdir()
        sid = init_session(
            repo=str(repo), title="Recovery", agenda="Test crash recovery", mode="discuss",
            limits_override={"max_call_seconds": 10},
        )["session_id"]
        add_knowledge(sid, "Verified fact 1", "agy")

        # Case A: crash BEFORE transcript commit -> cursors remain at 0, active_call cleared
        st = read_json(state_path(sid))
        st["active_call"] = {
            "invocation_id": "inv-crash-before",
            "participant": "codex",
            "role": "participant",
            "mode": "read-only",
            "pid": 99999999,
            "host_pid": 99999998,
            "started_epoch": 1.0,
            "delivered_up_to_seq": 1,
            "delivered_knowledge_seq": 1,
            "truncated_remaining": 0,
            "prompt_bytes": 100,
        }
        atomic_write_json(state_path(sid), st)

        r1 = recover_session(sid)
        self.assertFalse(r1["in_progress"])
        st_after_a = read_json(state_path(sid))
        self.assertIsNone(st_after_a["active_call"])
        self.assertEqual(st_after_a["participants"]["codex"]["cursor"], 0)
        self.assertEqual(st_after_a["participants"]["codex"]["knowledge_cursor"], 0)
        failed_usage = st_after_a["usage"]["participants"]["codex"]
        self.assertEqual(failed_usage["failed"], 1)
        self.assertEqual(failed_usage["elapsed_seconds"], 10.0)
        self.assertEqual(failed_usage["prompt_bytes_sent"], 100)
        self.assertEqual(failed_usage["tokens"]["unmeasured_calls"], 1)

        # Case B: crash AFTER transcript commit -> recovery advances cursors and repeated recovery is idempotent
        append_transcript_entry(
            sid,
            {
                "invocation_id": "inv-crash-after",
                "speaker": "codex",
                "role": "participant",
                "session_generation": 1,
                "type": "PROPOSE",
                "summary": "Committed before crash",
                "content": "Body",
                "effects": True,
                "meta": {"elapsed_seconds": 2.5},
            },
        )
        st_b = read_json(state_path(sid))
        st_b["active_call"] = {
            "invocation_id": "inv-crash-after",
            "participant": "codex",
            "role": "participant",
            "mode": "read-only",
            "pid": None,
            "reserved_in_discussion": True,
            "host_pid": 99999998,
            "started_epoch": 1.0,
            "delivered_up_to_seq": 1,
            "delivered_knowledge_seq": 1,
            "truncated_remaining": 0,
            "prompt_bytes": 250,
        }
        atomic_write_json(state_path(sid), st_b)

        recover_session(sid)
        st_after_b1 = read_json(state_path(sid))
        tr_len_1 = len(read_transcript(sid))
        # Advances cursor only as far as delivered_up_to_seq (1) and knowledge_cursor to 1
        self.assertEqual(st_after_b1["participants"]["codex"]["cursor"], 1)
        self.assertEqual(st_after_b1["participants"]["codex"]["knowledge_cursor"], 1)
        self.assertEqual(st_after_b1["usage"]["participants"]["codex"]["succeeded"], 1)
        self.assertEqual(st_after_b1["usage"]["participants"]["codex"]["elapsed_seconds"], 12.5)

        # Running recover_session again produces zero duplicate transcript entries or usage counts
        recover_session(sid)
        st_after_b2 = read_json(state_path(sid))
        self.assertEqual(len(read_transcript(sid)), tr_len_1)
        self.assertEqual(
            st_after_b2["usage"]["participants"]["codex"],
            st_after_b1["usage"]["participants"]["codex"],
        )

    def test_degrade_restore_unblock_moderator_check_override_replace_and_delete(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "ops-repo")
        sid = init_session(repo=str(repo), title="Ops", agenda="Lifecycle ops")["session_id"]

        # BLOCK & unblock
        blk = record_entry(sid, "agy", "participant", "BLOCK", "Hold", "Need fix", block_reason="Risk", unblock_condition="Mitigate")
        unb = unblock_issue(sid, blk["entry"]["seq"], "moderator", "Mitigated")
        self.assertTrue(unb["unblocked"]["resolved"])

        # Moderator check (always recorded as moderator)
        mc = moderator_check(sid, made_progress=True, evidence="Resolved #2")
        self.assertEqual(mc["entry"]["speaker"], "moderator")
        self.assertEqual(mc["no_progress_streak"], 0)

        # Degrade requires approval and preserves >=2 participants; restore re-enables
        with self.assertRaises(RuntimeError):
            degrade_participant(sid, "claude", "quota", user_approved=False)
        deg = degrade_participant(sid, "claude", "quota", user_approved=True)
        self.assertEqual(deg["active_participants"], ["agy", "codex"])
        rst = restore_participant(sid, "claude", "restored")
        self.assertEqual(rst["active_participants"], ["agy", "codex", "claude"])

        # Override limit requires approval
        with self.assertRaises(RuntimeError):
            override_limit(sid, "max_total_calls", 50, "need more", user_approved=False)
        ov = override_limit(sid, "max_total_calls", 50, "need more", user_approved=True)
        self.assertEqual(ov["override"]["new_value"], 50)

        # Replace session bumps generation
        rep = replace_participant_session(sid, "codex", "thread lost")
        self.assertEqual(rep["new_generation"], 2)

        # Delete requires approval
        with self.assertRaises(RuntimeError):
            delete_session(sid, user_approved=False)
        deleted = delete_session(sid, user_approved=True)
        self.assertEqual(deleted["deleted"], sid)
        self.assertFalse(state_path(sid).exists())

    def test_host_moderator_separation_allows_host_cli_sub_invocation_and_decoupled_rosters(self) -> None:
        from roundtable_rt.prompts import build_participant_prompt

        repo = init_hermetic_git_repo(self.tmp / "separated-host-repo")

        # 1) Host does not need to be in participants
        decoupled = init_session(
            repo=str(repo), title="Decoupled", agenda="Run codex+claude from agy host",
            host="agy", participants="codex,claude", blind_rounds=0,
        )
        dsid = decoupled["session_id"]
        self.assertEqual(decoupled["host"], "agy")
        self.assertEqual(decoupled["moderator"], "moderator")
        self.assertEqual(decoupled["configured_participants"], ["codex", "claude"])

        # REQUEST_TOOL routes to host even when host is not in configured_participants
        req_seq = record_entry(
            dsid, "codex", "participant", "REQUEST_TOOL", "Need check", "Please run check",
            target="moderator", requested_action="Run linter",
        )["entry"]["seq"]
        nxt_tool = step_session(dsid, execute=False)
        self.assertEqual((nxt_tool["next_turn"]["next_speaker"], nxt_tool["next_turn"]["role"]), ("host", "host"))
        self.assertIn(f"--speaker host --role host --type PROPOSE --reply-to {req_seq}", nxt_tool["suggested_command"])
        record_entry(dsid, "host", "host", "PROPOSE", "Lint clean", "No lint errors", reply_to=req_seq)
        after_tool = step_session(dsid, execute=False)
        self.assertIn(after_tool["next_turn"]["next_speaker"], ("codex", "claude"))

        # 2) Token budget works for participant matching host, and sub-CLI matching host can be invoked/degraded
        full = init_session(
            repo=str(repo), title="Full", agenda="All three as sub-CLIs", blind_rounds=0,
            host="agy", participants="agy,codex,claude",
            participant_models={"agy": "gemini-fast-sub", "codex": "gpt-5.4"},
            token_budgets={"agy": {"max_tokens": 5000, "strict": True}},
        )
        sid = full["session_id"]
        self.assertEqual(full["participant_models"]["agy"], "gemini-fast-sub")
        st_full = read_json(state_path(sid))
        self.assertEqual(st_full["token_budgets"]["agy"], {"max_tokens": 5000, "strict": True})
        self.assertEqual(st_full["usage"]["participants"]["agy"]["tokens"]["scope_note"], "CLI-reported values")

        # Invoking role="moderator" is rejected; invoking participant="agy" (matching host) succeeds
        with self.assertRaisesRegex(ValueError, "MODERATOR_NOT_SUBCLI"):
            invoke_participant(sid, "agy", "moderator", "read-only")
        dry = invoke_participant(sid, "agy", "participant", "read-only", dry_run=True)
        self.assertTrue(dry["ok"])
        self.assertEqual(dry["model"], "gemini-fast-sub")

        # Sub-CLI cannot emit a DECISION even if it bypasses the schema (rejected by policy validation)
        with mock.patch(
            "roundtable_rt.engine.run_sub_cli",
            return_value={
                "ok": True,
                "native_session_id": "agy-sub-1",
                "elapsed_seconds": 0.1,
                "token_report": None,
                "speech_act": {
                    "type": "DECISION",
                    "summary": "Hijack",
                    "content": "Trying to decide",
                    "target": None,
                    "reply_to": None,
                    "evidence": [],
                    "block_reason": None,
                    "unblock_condition": None,
                    "requested_action": None,
                    "knowledge_updates": [],
                    "review": None,
                },
            },
        ):
            hijack = invoke_participant(sid, "agy", "participant", "read-only")
        self.assertFalse(hijack["ok"])
        self.assertEqual(hijack["error_type"], "POLICY_VALIDATION_FAILED")
        self.assertIn("MODERATOR_REQUIRED", hijack["error_message"])

        # QUESTION to moderator vs QUESTION to agy never collide
        q_mod = record_entry(
            sid, "codex", "participant", "QUESTION", "Ask moderator", "Which priority?", target="moderator",
        )["entry"]["seq"]
        step_q_mod = step_session(sid, execute=False)
        self.assertEqual((step_q_mod["next_turn"]["next_speaker"], step_q_mod["next_turn"]["role"]), ("moderator", "moderator"))
        self.assertIn(f"--speaker moderator --role moderator --type PROPOSE --reply-to {q_mod}", step_q_mod["suggested_command"])

        # Participant agy replying does NOT resolve a moderator-addressed question
        record_entry(sid, "agy", "participant", "PROPOSE", "Agy note", "My view", reply_to=q_mod)
        from roundtable_rt.engine_step import _unresolved_questions
        self.assertIn(q_mod, _unresolved_questions(read_json(state_path(sid)), read_transcript(sid)))

        # Moderator replying resolves it, and agy receives the moderator's message in its delta (never skipped as self)
        mod_reply = record_entry(
            sid, "moderator", "moderator", "PROPOSE", "Moderator answer", "Prioritize safety", reply_to=q_mod,
        )["entry"]["seq"]
        self.assertNotIn(q_mod, _unresolved_questions(read_json(state_path(sid)), read_transcript(sid)))
        pkg = build_participant_prompt(read_json(state_path(sid)), read_transcript(sid), "agy", "participant", "read-only")
        self.assertIn("Prioritize safety", pkg["prompt"])
        self.assertIn(mod_reply, pkg["included_seqs"])
        self.assertNotIn(mod_reply, pkg["skipped_self_seqs"])

        # Dropping agy (matching host) works in 3-way meeting since host/moderator is separate
        deg_agy = degrade_participant(sid, "agy", "quota", user_approved=True)
        self.assertEqual(deg_agy["active_participants"], ["codex", "claude"])
        self.assertEqual(restore_participant(sid, "agy", "back")["active_participants"], ["agy", "codex", "claude"])


if __name__ == "__main__":
    unittest.main()
