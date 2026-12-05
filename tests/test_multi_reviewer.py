"""Atomic multi-reviewer cycles and sequential blind review."""

from __future__ import annotations

import unittest

from tests._support import TEST_PYTHON, HermeticUnitTestCase, init_hermetic_git_repo

from roundtable_rt.constants import STATE_SCHEMA_VERSION
from roundtable_rt.engine import (
    _build_handoff_for_invocation,
    add_knowledge,
    compute_next_turn,
    degrade_participant,
    init_session,
    record_decision,
    record_entry,
    record_review,
    resolve_reviewers,
    run_test_command,
    snapshot_action,
    transition_phase,
)
from roundtable_rt.engine_state import _load_state, aggregate_review_cycle
from roundtable_rt.prompts import build_participant_prompt
from roundtable_rt.storage import atomic_write_json, read_json, read_transcript, state_path


class ResolveReviewersTests(unittest.TestCase):
    def test_rejects_duplicates_implementer_degraded_and_supports_all(self) -> None:
        pool = ["agy", "codex", "claude"]
        self.assertEqual(resolve_reviewers("claude", None, pool=pool), ["claude"])
        self.assertEqual(resolve_reviewers(None, None, pool=pool), [])
        self.assertEqual(resolve_reviewers(None, "all", pool=pool, implementer="codex"), ["agy", "claude"])
        self.assertEqual(resolve_reviewers(None, "claude,agy", pool=pool, implementer="codex"), ["claude", "agy"])
        with self.assertRaisesRegex(ValueError, "DUPLICATE_REVIEWER"):
            resolve_reviewers(None, ["claude", "claude"], pool=pool)
        with self.assertRaisesRegex(ValueError, "INDEPENDENT_REVIEW_VIOLATION"):
            resolve_reviewers(None, ["codex"], pool=pool, implementer="codex")
        with self.assertRaisesRegex(ValueError, "DEGRADED_PARTICIPANT_ASSIGNED"):
            resolve_reviewers(None, ["agy"], pool=pool, degraded={"agy"})


class MultiReviewerFlowTests(HermeticUnitTestCase):
    def _session(self, name: str, reviewers: list[str] | str = ("claude", "agy")) -> tuple[str, object, str]:
        repo = init_hermetic_git_repo(self.tmp / name)
        sid = init_session(repo=str(repo), title="Multi", agenda="Multi-reviewer")["session_id"]
        record_decision(
            sid, "D-1", "Edit", "Why", "src/", implementer="codex",
            reviewers=list(reviewers) if not isinstance(reviewers, str) else reviewers, allowed_paths=["src/"],
        )
        transition_phase(sid, "implement", user_approved=True)
        (repo / "src/app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")
        snap = snapshot_action(sid, kind="post_impl")["snapshot"]["snapshot_id"]
        transition_phase(sid, "review")
        return sid, repo, snap

    def test_default_single_reviewer_state_shape(self) -> None:
        sid, _, snap = self._session("single", ["claude"])
        st = _load_state(sid)
        self.assertEqual((st["reviewers"], st["schema_version"]), (["claude"], STATE_SCHEMA_VERSION))
        raw = read_json(state_path(sid))
        for section in (raw, raw["decision"], raw["review"]):
            self.assertNotIn("reviewer", section)
        result = record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "fix it")
        self.assertNotIn("reviewer", result["review"])
        st = read_json(state_path(sid))
        for section in (st, st["decision"], st["review"]):
            self.assertNotIn("reviewer", section)
            self.assertEqual(section["reviewers"], ["claude"])
        self.assertEqual(st["review"]["history"][-1]["reviewer"], "claude")
        self.assertEqual(st["usage"]["revisions_used"], 1)
        self.assertTrue(st["review"]["rework_pending"])

    def test_all_reviewers_option_excludes_implementer(self) -> None:
        sid, _, _ = self._session("all", "all")
        self.assertEqual(sorted(_load_state(sid)["reviewers"]), ["agy", "claude"])

    def test_all_policy_applies_to_decision_and_explicit_assignment_takes_priority(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "policy-decision")
        result = init_session(repo=str(repo), title="Multi", agenda="Review policy", review_policy="all")
        sid = result["session_id"]
        self.assertEqual((result["reviewers"], result["reviewers_source"]), ([], "none"))
        self.assertEqual(_load_state(sid)["review_policy"], "all")

        for index, (options, expected, source) in enumerate((
            ({}, ["agy", "claude"], "policy"),
            ({"reviewer": "claude"}, ["claude"], "cli"),
            ({"reviewers": []}, [], "cli"),
        ), start=1):
            with self.subTest(options=options):
                result = record_decision(sid, f"D-{index}", "Edit", "Why", "src/", implementer="codex", **options)
                for recorded in (result["decision"], _load_state(sid)):
                    self.assertEqual((recorded["reviewers"], recorded["reviewers_source"]), (expected, source))

    def test_all_policy_standalone_review_and_explicit_override(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "policy-review")
        (repo / ".roundtable.toml").write_text('[defaults]\nreview_policy = "all"\n', encoding="utf-8")
        for options, expected, source in (
            ({}, ["agy", "codex", "claude"], "policy"),
            ({"reviewers": ["claude"]}, ["claude"], "cli"),
            ({"review_policy": "single"}, [], "none"),
        ):
            with self.subTest(options=options):
                result = init_session(repo=str(repo), title="Review", agenda="Review policy", recipe="review", **options)
                self.assertEqual((result["reviewers"], result["reviewers_source"]), (expected, source))
                state = _load_state(result["session_id"])
                self.assertEqual(state["review"]["pending_reviewers"], expected)

    def test_all_policy_safely_handles_a_missing_implementer_or_empty_pool(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "policy-fallback")
        plan = init_session(repo=str(repo), title="Plan", agenda="Review policy", mode="plan", review_policy="all")
        decision = record_decision(plan["session_id"], "D-1", "Plan", "Why", "src/")["decision"]
        self.assertEqual((decision["reviewers"], decision["reviewers_source"]), ([], "none"))

        result = init_session(repo=str(repo), title="Edit", agenda="Review policy", review_policy="all")
        sid = result["session_id"]
        state = _load_state(sid)
        state["participants"]["agy"]["degraded"] = True
        atomic_write_json(state_path(sid), state)
        decision = record_decision(sid, "D-1", "Edit", "Why", "src/", implementer="codex")["decision"]
        self.assertEqual(decision["reviewers"], ["claude"])

        state = _load_state(sid)
        state["participants"]["claude"]["degraded"] = True
        atomic_write_json(state_path(sid), state)
        decision = record_decision(sid, "D-2", "Edit", "Why", "src/", implementer="codex")["decision"]
        self.assertEqual((decision["reviewers"], decision["reviewers_source"]), ([], "policy"))
        self.assertEqual(_load_state(sid)["reviewers"], [])
        with self.assertRaisesRegex(ValueError, "NO_ELIGIBLE_REVIEWER"):
            record_decision(sid, "D-3", "Edit", "Why", "src/", implementer="codex", reviewers="all")

    def test_sequential_cycle_charges_once_and_requires_unanimous_approval(self) -> None:
        sid, repo, snap = self._session("flow")
        st = _load_state(sid)
        self.assertEqual(compute_next_turn(st, [])["next_speaker"], "claude")

        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix A", "issue A",
                      findings=[{"severity": "high", "location": "src/app.py", "issue": "A", "suggestion": "a"}])
        st = _load_state(sid)
        self.assertEqual(st["usage"]["revisions_used"], 0)  # cycle still open
        self.assertFalse(st["review"]["rework_pending"])
        self.assertEqual(compute_next_turn(st, [])["next_speaker"], "agy")
        with self.assertRaisesRegex(RuntimeError, "DUPLICATE_REVIEW_IN_CYCLE"):
            record_review(sid, "claude", "APPROVE", snap, "none", "ok", "flip")
        with self.assertRaisesRegex(ValueError, "INDEPENDENT_REVIEW_VIOLATION"):
            record_review(sid, "codex", "APPROVE", snap, "none", "ok", "self")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_CYCLE_OPEN"):
            record_decision(sid, "D-X", "Other", "Why", "src/", implementer="codex", reviewer="agy")

        # Blind: agy must not see claude's verdict while the cycle is open; the cursor stays before it.
        transcript = read_transcript(sid)
        rc_seq = max(int(e["seq"]) for e in transcript if e.get("type") == "REVIEW_VERDICT")
        pkg = build_participant_prompt(st, transcript, "agy", "reviewer", "read-only")
        self.assertTrue(pkg["blind_filtered"])
        self.assertIn(rc_seq, pkg["blind_filtered_seqs"])
        self.assertNotIn("issue A", pkg["prompt"])
        self.assertLess(pkg["delivered_up_to_seq"], rc_seq)

        # Republishing the review target cannot reset the open cycle.
        (repo / "src/app.py").write_text("def add(a, b):\n    return a + b + 2\n", encoding="utf-8")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_CYCLE_OPEN"):
            snapshot_action(sid, kind="review_target")
        (repo / "src/app.py").write_text("def add(a, b):\n    return a + b + 0\n", encoding="utf-8")

        record_review(sid, "agy", "REQUEST_CHANGES", snap, "medium", "fix B", "issue B")
        st = _load_state(sid)
        self.assertEqual(st["usage"]["revisions_used"], 1)  # once per cycle
        self.assertTrue(st["review"]["rework_pending"])
        self.assertEqual(compute_next_turn(st, [])["next_speaker"], "moderator")

        handoff = _build_handoff_for_invocation(sid, st, "implementer", None)
        self.assertEqual({r["reviewer"] for r in handoff["last_review"]}, {"claude", "agy"})

        # Rework with no code change still opens a new cycle (snapshot-independent boundary).
        transition_phase(sid, "implement")
        transition_phase(sid, "review")
        st = _load_state(sid)
        self.assertEqual(st["review"]["review_cycle"], 2)
        record_review(sid, "claude", "APPROVE", snap, "none", "ok", "ok")
        run_test_command(sid, f"{TEST_PYTHON} -c \"print('ok')\"")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_NOT_APPROVED"):
            transition_phase(sid, "complete")
        record_review(sid, "agy", "APPROVE", snap, "none", "ok", "ok")
        st = _load_state(sid)
        self.assertEqual(st["usage"]["revisions_used"], 1)
        self.assertEqual(st["review"]["approved_snapshot_id"], snap)
        self.assertEqual(transition_phase(sid, "complete")["status"], "completed")

    def test_redesign_closes_cycle_early_and_allows_new_decision(self) -> None:
        sid, _, snap = self._session("redesign")
        record_review(sid, "claude", "REDESIGN", snap, "high", "redo", "redo")
        st = _load_state(sid)
        turn = compute_next_turn(st, [])
        self.assertEqual((turn["next_speaker"], turn["review_verdict"]), ("moderator", "REDESIGN"))
        with self.assertRaisesRegex(RuntimeError, "REVIEW_CYCLE_CLOSED"):
            record_review(sid, "agy", "APPROVE", snap, "none", "ok", "ok")
        self.assertEqual(st["usage"]["revisions_used"], 0)
        record_decision(sid, "D-2", "New", "Why", "src/", implementer="codex", reviewers=["agy"])
        self.assertEqual(_load_state(sid)["reviewers"], ["agy"])

    def test_degrade_keeps_submitted_verdicts_and_drops_pending_reviewer(self) -> None:
        sid, _, snap = self._session("degrade")
        record_review(sid, "claude", "APPROVE", snap, "none", "ok", "ok")
        approval = record_entry(sid, "user", "user", "USER_INPUT", "Degrade agy", "ok")["entry"]["seq"]
        res = degrade_participant(sid, "agy", "down", user_approved=True, approval_ref=approval)
        self.assertIn("reviewer", res["cleared_roles"])
        st = _load_state(sid)
        self.assertEqual(st["reviewers"], ["claude"])
        self.assertEqual((st["review"]["verdict"], st["review"]["approved_snapshot_id"]), ("APPROVE", snap))

    def test_degrade_after_negative_submit_is_sticky(self) -> None:
        sid, _, snap = self._session("sticky")
        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "fix")
        approval = record_entry(sid, "user", "user", "USER_INPUT", "Degrade claude", "ok")["entry"]["seq"]
        degrade_participant(sid, "claude", "down", user_approved=True, approval_ref=approval)
        st = _load_state(sid)
        self.assertEqual(st["reviewers"], ["claude", "agy"])
        self.assertTrue(st["review"]["history"][-1]["degraded_after_submit"])
        record_review(sid, "agy", "APPROVE", snap, "none", "ok", "ok")
        st = _load_state(sid)
        self.assertEqual(st["review"]["verdict"], "REQUEST_CHANGES")
        self.assertEqual(st["usage"]["revisions_used"], 1)

    def test_blind_knowledge_cursor_stops_before_hidden_peer_entry(self) -> None:
        sid, _, snap = self._session("knowledge")
        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "fix")
        add_knowledge(sid, "public fact", source="host")
        st = _load_state(sid)
        hist_seq = st["review"]["history"][-1]["seq"]
        st["knowledge_entries"].insert(0, {"k_seq": 1, "source": f"#{hist_seq}/claude", "text": "peer secret"})
        for i, item in enumerate(st["knowledge_entries"], start=1):
            item["k_seq"] = i
        pkg = build_participant_prompt(st, read_transcript(sid), "agy", "reviewer", "read-only")
        self.assertNotIn("peer secret", pkg["prompt"])
        self.assertLess(pkg["delivered_knowledge_seq"], 1)


class ReviewFindingRegressionTests(HermeticUnitTestCase):
    """Regression coverage for review #18 findings."""

    def _session(self, name: str) -> tuple[str, object, str]:
        return MultiReviewerFlowTests._session(self, name)  # type: ignore[arg-type]

    def test_f2_blind_filter_is_role_independent_and_review_needs_reviewer_role(self) -> None:
        from unittest import mock

        from roundtable_rt.engine import invoke_participant

        sid, _, snap = self._session("f2")
        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "secret finding A")
        st = _load_state(sid)
        pkg = build_participant_prompt(st, read_transcript(sid), "agy", "participant", "read-only")
        self.assertTrue(pkg["blind_filtered"])
        self.assertNotIn("secret finding A", pkg["prompt"])

        fake = {
            "ok": True, "native_session_id": "agy-1", "elapsed_seconds": 0.1, "usage": None,
            "speech_act": {
                "type": "AGREE", "summary": "ok", "content": "ok", "target": None, "reply_to": None,
                "evidence": [], "block_reason": None, "unblock_condition": None, "requested_action": None,
                "knowledge_updates": [],
                "review": {"verdict": "APPROVE", "snapshot_id": snap, "severity": "none",
                           "unverified_scope": [], "findings": []},
            },
        }
        with mock.patch("roundtable_rt.engine.run_sub_cli", return_value=fake):
            res = invoke_participant(sid, "agy", "participant", "read-only")
        self.assertFalse(res["ok"])
        self.assertIn("REVIEW_ROLE_REQUIRED", res["error_message"])
        self.assertNotIn("agy", aggregate_review_cycle(_load_state(sid))["verdicts"])

    def test_f3_blind_recovery_ignores_summary_watermark_and_caps_cursor(self) -> None:
        sid, _, snap = self._session("f3")
        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "hidden peer verdict")
        st = _load_state(sid)
        rc_seq = st["review"]["history"][-1]["seq"]
        st["summary_watermark_seq"] = int(st["last_seq"])  # summary written after the peer verdict
        st["participants"]["agy"]["needs_recovery"] = True
        pkg = build_participant_prompt(st, read_transcript(sid), "agy", "reviewer", "read-only")
        self.assertEqual(pkg["call_kind"], "recovery")
        self.assertEqual(pkg["delta_start_cursor"], 0)
        self.assertIn(rc_seq, pkg["blind_filtered_seqs"])
        self.assertLess(pkg["delivered_up_to_seq"], rc_seq)
        self.assertNotIn("hidden peer verdict", pkg["prompt"])

    def test_f4_standalone_review_waits_for_all_reviewers_without_early_redesign(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "f4")
        sid = init_session(
            repo=str(repo), title="Standalone", agenda="Review", mode="review", reviewers=["claude", "agy"],
        )["session_id"]
        snap = _load_state(sid)["review"]["target_snapshot_id"]
        record_review(sid, "claude", "APPROVE", snap, "none", "ok", "ok")
        with self.assertRaisesRegex(RuntimeError, "REVIEW_NOT_APPROVED"):
            transition_phase(sid, "complete")
        record_review(sid, "agy", "APPROVE", snap, "none", "ok", "ok")
        self.assertEqual(transition_phase(sid, "complete")["status"], "completed")

    def test_f5_over_budget_rework_handoff_keeps_findings_digest_and_seq(self) -> None:
        from roundtable_rt.prompts import _serialize_handoff_within_budget
        import json as _json

        long_issue = "x" * 4000
        handoff = {
            "decision": {"decision_id": "D-1", "rationale": "r" * 6000},
            "work_root": "/repo",
            "allowed_paths": ["src/"],
            "last_review": [
                {"seq": 41, "reviewer": "claude", "verdict": "REQUEST_CHANGES", "summary": "s",
                 "findings": [{"severity": "high", "location": "src/a.py:1", "issue": "A " + long_issue}]},
                {"seq": 42, "reviewer": "agy", "verdict": "REQUEST_CHANGES", "summary": "s",
                 "findings": [{"severity": "medium", "location": "src/b.py:2", "issue": "B " + long_issue}]},
            ],
            "last_review_cycle": {"review_cycle": 1, "verdicts": {"claude": "REQUEST_CHANGES", "agy": "REQUEST_CHANGES"}},
        }
        out = _json.loads(_serialize_handoff_within_budget(handoff, 1500))
        digest = out["last_review_digest"]
        self.assertEqual([d["seq"] for d in digest], [41, 42])
        self.assertEqual(digest[0]["findings"][0]["location"], "src/a.py:1")
        self.assertTrue(digest[1]["findings"][0]["issue"].startswith("B "))


class ReviewFinding23RegressionTests(HermeticUnitTestCase):
    """Regression coverage for review #23 findings."""

    def _session(self, name: str) -> tuple[str, object, str]:
        return MultiReviewerFlowTests._session(self, name)  # type: ignore[arg-type]

    def test_g1_blind_filter_survives_review_discuss_review(self) -> None:
        sid, _, snap = self._session("g1")
        record_review(sid, "claude", "REQUEST_CHANGES", snap, "high", "fix", "peer finding G1")
        transition_phase(sid, "discuss", reason="side discussion")
        st = _load_state(sid)
        self.assertEqual(st["phase"], "discuss")
        pkg = build_participant_prompt(st, read_transcript(sid), "agy", "participant", "read-only")
        self.assertTrue(pkg["blind_filtered"])
        self.assertNotIn("peer finding G1", pkg["prompt"])
        # Same snapshot: back to review keeps the open cycle; agy can still submit exactly once.
        transition_phase(sid, "review")
        record_review(sid, "agy", "APPROVE", snap, "none", "ok", "ok")
        st = _load_state(sid)
        self.assertEqual(st["review"]["verdict"], "REQUEST_CHANGES")
        self.assertEqual(st["usage"]["revisions_used"], 1)

    def test_g3_standalone_review_with_all_reviewers_degraded_needs_user_approval(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "g3")
        sid = init_session(
            repo=str(repo), title="Standalone", agenda="Review", mode="review", reviewers=["claude"],
        )["session_id"]
        approval = record_entry(sid, "user", "user", "USER_INPUT", "Degrade claude", "ok")["entry"]["seq"]
        degrade_participant(sid, "claude", "down", user_approved=True, approval_ref=approval)
        self.assertEqual(_load_state(sid)["reviewers"], [])
        self.assertEqual(compute_next_turn(_load_state(sid), [])["next_speaker"], "user")
        with self.assertRaisesRegex(RuntimeError, "REVIEWERS_DEGRADED"):
            transition_phase(sid, "complete")
        self.assertEqual(transition_phase(sid, "complete", user_approved=True)["status"], "completed")

    def test_g4_small_budget_rework_prompt_keeps_review_seq_refs(self) -> None:
        sid, _, _ = self._session("g4")
        st = _load_state(sid)
        # The agenda block is required framing (never sliced), so keep it small enough to fit.
        st["agenda"] = "agenda " * 100
        st["limits"]["max_input_bytes"] = 8000
        handoff = {
            "decision": {"decision_id": "D-1", "rationale": "r" * 4000},
            "work_root": "/repo",
            "allowed_paths": ["src/"],
            "last_review": [
                {"seq": 41, "reviewer": "claude", "verdict": "REQUEST_CHANGES", "summary": "s",
                 "findings": [{"severity": "high", "location": "src/a.py:1", "issue": "A " + "x" * 3000}]},
                {"seq": 42, "reviewer": "agy", "verdict": "REQUEST_CHANGES", "summary": "s",
                 "findings": [{"severity": "medium", "location": "src/b.py:2", "issue": "B " + "y" * 3000}]},
            ],
            "last_review_cycle": {"review_cycle": 1, "verdicts": {"claude": "REQUEST_CHANGES", "agy": "REQUEST_CHANGES"}},
        }
        pkg = build_participant_prompt(
            st, read_transcript(sid), "codex", "implementer", "write",
            allowed_paths=["src/"], handoff_context=handoff,
        )
        self.assertLessEqual(pkg["prompt_bytes"], 8000)
        self.assertIn('"seq":41', pkg["prompt"])
        self.assertIn('"seq":42', pkg["prompt"])
        self.assertIn("src/b.py:2", pkg["prompt"])


if __name__ == "__main__":
    unittest.main()
