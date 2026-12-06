"""Regression tests for sequential blind discussion and its persisted delivery bounds."""

from __future__ import annotations

import re
from unittest import mock

from tests._support import HermeticUnitTestCase, init_hermetic_git_repo, role_text_fixture

from roundtable_rt.constants import STATE_SCHEMA_VERSION
from roundtable_rt.engine import (
    _apply_delivered_cursors,
    add_knowledge,
    degrade_participant,
    get_status,
    init_session,
    invoke_participant,
    record_entry,
    recover_session,
    replace_participant_session,
    transition_phase,
    update_summary,
)
from roundtable_rt.storage import append_transcript_entry, atomic_write_json, read_json, session_dir, state_path


class BlindDiscussionTests(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "blind-repo")

    def start(self, **options):
        return init_session(repo=str(self.repo), title="Blind openings", agenda="Compare approaches", **options)

    def submit(self, sid, speaker, content="A proposal", kind="PROPOSE", **options):
        return record_entry(sid, speaker, "participant", kind, content[:60], content, **options)["entry"]

    def prompt(self, sid, speaker):
        return invoke_participant(sid, speaker, "participant", dry_run=True)["prompt_package"]

    def state(self, sid):
        return read_json(state_path(sid))

    def test_default_budget_boundary(self) -> None:
        res = self.start(limits_override={"max_discussion_calls": 4})
        self.assertEqual(res["blind_rounds"], 1)
        sid = res["session_id"]
        self.assertEqual(self.state(sid)["schema_version"], STATE_SCHEMA_VERSION)
        self.assertEqual(get_status(sid)["next_turn"]["blind_pending"], ["agy", "claude", "codex"])
        for roster, cap in (("codex,claude", 4), ("agy,codex,claude", 6)):
            with self.subTest(roster=roster), self.assertRaisesRegex(ValueError, "BLIND_ROUNDS_EXCEED_BUDGET"):
                self.start(blind_rounds=2, participants=roster, limits_override={"max_discussion_calls": cap})
        self.assertEqual(
            self.start(mode="review", blind_rounds=4, limits_override={"max_discussion_calls": 1})["blind_rounds"], 0
        )

    def test_prompts_and_cursors_use_cutoffs_frozen_at_reservation(self) -> None:
        sid = self.start(blind_rounds=2)["session_id"]
        add_knowledge(sid, "Preflight knowledge")
        with self.assertRaisesRegex(RuntimeError, "SUMMARY_FORBIDDEN_DURING_BLIND_ROUND"):
            update_summary(sid, "Cannot publish")
        self.assertFalse((session_dir(sid) / "summary.md").exists())

        def mock_cli(**kwargs):
            self.assertIn("Preflight knowledge", kwargs["prompt_text"])
            self.assertTrue(self.state(sid)["blind_rounds"]["barrier_locked"])
            add_knowledge(sid, "Knowledge saved during the first call")
            return {
                "ok": True, "native_session_id": "mock-agy", "elapsed_seconds": 0.1,
                "speech_act": {
                    "type": "PROPOSE", "summary": "Agy round one", "content": "Hidden proposal",
                    "knowledge_updates": ["Hidden participant knowledge"],
                },
            }

        with mock.patch("roundtable_rt.engine.run_sub_cli", side_effect=mock_cli):
            self.assertTrue(invoke_participant(sid, "agy", "participant")["ok"])
        first = self.prompt(sid, "codex")
        resume = self.prompt(sid, "agy")
        state = self.state(sid)
        self.assertEqual((state["participants"]["agy"]["cursor"], state["participants"]["agy"]["knowledge_cursor"]), (1, 1))
        state["summary_watermark_seq"] = state["last_seq"]
        atomic_write_json(state_path(sid), state)
        (session_dir(sid) / "summary.md").write_text("Hidden in summary", encoding="utf-8")
        self.assertEqual(replace_participant_session(sid, "claude", "Mock loss")["recovery_cursor"], 0)
        recovery = self.prompt(sid, "claude")
        for package, branch in ((first, "first"), (resume, "resume"), (recovery, "recovery")):
            with self.subTest(branch=branch):
                self.assertEqual(package["call_kind"], branch)
                self.assertEqual(package["upper_seq"], 1)
                self.assertEqual(package["delivered_knowledge_seq"], 1)
                self.assertTrue(package["blind_filtered"])
                self.assertIn(".roundtable-tmp/", package["prompt"])
                for hidden in ("Hidden proposal", "Hidden participant knowledge", "Hidden in summary", "Knowledge saved during"):
                    self.assertNotIn(hidden, package["prompt"])
        self.assertEqual(recovery["delta_start_cursor"], 0)
        self.submit(sid, "codex")
        closing = self.submit(sid, "claude")
        next_prompt = self.prompt(sid, "codex")
        self.assertEqual(next_prompt["upper_seq"], closing["seq"])
        self.assertIn("Hidden proposal", next_prompt["prompt"])
        self.assertIn("Knowledge saved during the first call", next_prompt["prompt"])

    def test_deferred_queue_through_two_rounds_and_normal_routing_after_one(self) -> None:
        for rounds in (1, 2):
            with self.subTest(rounds=rounds):
                sid = self.start(blind_rounds=rounds)["session_id"]
                question = self.submit(sid, "agy", kind="QUESTION", target="codex")["seq"]
                request = self.submit(sid, "codex", kind="REQUEST_TOOL", requested_action="Check evidence")["seq"]
                self.assertEqual(get_status(sid)["next_turn"]["next_speaker"], "claude")
                self.assertEqual([q["ref_seq"] for q in self.state(sid)["queue"]], [question, request])
                self.submit(sid, "claude")
                if rounds == 1:
                    self.assertEqual(get_status(sid)["next_turn"]["ref_seq"], question)
                    continue
                next_turn = get_status(sid)["next_turn"]
                self.assertEqual(next_turn["blind_round"], 2)
                self.assertEqual(next_turn["blind_pending"], ["agy", "codex", "claude"])
                self.submit(sid, "agy")
                self.submit(sid, "codex", reply_to=question)
                self.assertEqual([q["ref_seq"] for q in self.state(sid)["queue"]], [request])
                self.submit(sid, "claude", kind="INTERRUPT", target="agy", requested_action="Discuss after closing")
                self.assertEqual(get_status(sid)["next_turn"]["next_speaker"], "agy")
                self.assertEqual([q["ref_seq"] for q in self.state(sid)["queue"]][1:], [request])

    def test_block_user_input_and_phase_exit(self) -> None:
        for kind, reason, speaker in (("BLOCK", "block", "moderator"), ("USER_INPUT", "user_input", "codex")):
            with self.subTest(kind=kind):
                sid = self.start(blind_rounds=2)["session_id"]
                self.submit(sid, "agy")
                if kind == "BLOCK":
                    self.submit(sid, "codex", kind=kind, block_reason="Risk", unblock_condition="Mitigate")
                else:
                    record_entry(sid, "user", "user", kind, "Change course", "Visible intervention", target="codex")
                    self.assertIn("Visible intervention", self.prompt(sid, "codex")["prompt"])
                status = get_status(sid)
                self.assertEqual(status["blind_rounds"]["ended_reason"], reason)
                self.assertEqual(status["blind_rounds"]["completed_rounds"], 0)
                self.assertEqual(status["next_turn"]["next_speaker"], speaker)
                update_summary(sid, "Summary permitted")
        sid = self.start()["session_id"]
        transition_phase(sid, "paused")
        self.assertTrue(self.state(sid)["blind_rounds"]["active"])
        transition_phase(sid, "discuss")
        transition_phase(sid, "decide")
        self.assertEqual(self.state(sid)["blind_rounds"]["ended_reason"], "phase_exit")

    def test_closing_seq_and_degrade_replay(self) -> None:
        for degrade in (False, True):
            with self.subTest(degrade=degrade):
                sid = self.start(blind_rounds=2)["session_id"]
                self.submit(sid, "agy")
                self.submit(sid, "codex")
                entry = {
                    "speaker": "claude", "role": "participant", "type": "PROPOSE", "summary": "Closing idea",
                    "knowledge_updates": ["Closing fact"], "effects": True,
                }
                if degrade:
                    entry = {"speaker": "user", "role": "user", "type": "DEGRADE", "summary": "Approved",
                             "meta": {"degraded_participant": "claude"}, "effects": True}
                closing = append_transcript_entry(sid, entry)["seq"]
                append_transcript_entry(sid, {
                    "speaker": "system", "role": "system", "type": "NOTE", "summary": "Later entry",
                    "knowledge_updates": ["Later fact"], "effects": True,
                })
                recover_session(sid)
                state = self.state(sid)
                rounds = state["blind_rounds"]
                self.assertEqual((rounds["completed_rounds"], rounds["current_round"]), (1, 2))
                self.assertEqual(rounds["round_barrier_seq"], closing)
                self.assertGreater(state["last_seq"], closing)
                self.assertEqual(rounds["round_barrier_k_seq"], 0 if degrade else 1)
                self.assertEqual(state["participants"]["claude"]["degraded"], degrade)
                self.assertNotIn("Later", self.prompt(sid, "agy")["prompt"])
                recover_session(sid)
                self.assertEqual(self.state(sid)["blind_rounds"], rounds)
        sid = self.start(blind_rounds=2)["session_id"]
        self.submit(sid, "agy")
        self.submit(sid, "codex")
        result = degrade_participant(sid, "claude", "Unavailable", user_approved=True)
        rounds = self.state(sid)["blind_rounds"]
        self.assertEqual(rounds["round_barrier_seq"], result["entry"]["seq"])
        self.assertEqual(rounds["current_round"], 2)

    def test_session_replacement_forgets_delivered_role_instructions(self) -> None:
        sid = self.start()["session_id"]
        state = self.state(sid)
        state["participants"]["claude"]["instructed_role_context"] = "participant|discuss"
        atomic_write_json(state_path(sid), state)
        replace_participant_session(sid, "claude", "Mock loss")
        claude = self.state(sid)["participants"]["claude"]
        self.assertIsNone(claude["instructed_role_context"])

        # The replacement's recovery call resends the full text; a delivery without it clears the record.
        package = self.prompt(sid, "claude")
        self.assertEqual(package["call_kind"], "recovery")
        self.assertIn(role_text_fixture("participant"), package["prompt"])
        claude["instructed_role_context"] = "participant|discuss"
        _apply_delivered_cursors(claude, {"delivered_up_to_seq": 0, "instructed_role_context": None}, 1)
        self.assertIsNone(claude["instructed_role_context"])

    def test_water_filling_and_recovery_fallback_preserve_contiguous_delivery(self) -> None:
        # The budget must keep the full headers (not the compact fallback) and still leave room to share,
        # while both long submissions overflow it so water-filling caps them to equal shares.
        sid = self.start(blind_rounds=2, limits_override={"max_input_bytes": 6000})["session_id"]
        self.submit(sid, "agy", "Short kept in full")
        self.submit(sid, "codex", "가" * 2400)
        closing = self.submit(sid, "claude", "界" * 2800)
        package = self.prompt(sid, "agy")
        caps = re.findall(r"ROUND_FAIR_CAP: original_bytes=\d+, cap_bytes=(\d+)", package["prompt"])
        self.assertEqual(len(caps), 2)
        self.assertEqual(caps[0], caps[1])
        self.assertIn("Short kept in full", package["prompt"])
        self.assertTrue(package["fair_capped"])
        self.assertFalse(package["single_entry_truncated"])
        self.assertEqual(package["delivered_up_to_seq"], closing["seq"])
        self.assertLessEqual(package["prompt_bytes"], 6000)
        self.assertNotIn("\ufffd", package["prompt"])

        # Recovery must replay this older entry before it can advance over round submissions.
        sid = init_session(
            repo=str(self.repo), title="Tight recovery", agenda="Compare",
            excerpt="界" * 2000, blind_rounds=2, limits_override={"max_input_bytes": 4000},
        )["session_id"]
        self.submit(sid, "agy", "Short")
        self.submit(sid, "codex", "가" * 900)
        self.submit(sid, "claude", "界" * 900)
        replace_participant_session(sid, "agy", "Mock loss")
        package = self.prompt(sid, "agy")
        self.assertFalse(package["fair_capped"])
        self.assertLessEqual(package["prompt_bytes"], 4000)
        self.assertEqual(package["included_seqs"], [1])
        self.assertEqual(package["delivered_up_to_seq"], 1)
        self.assertEqual(package["truncated_remaining"], 3)
        self.assertNotIn("\ufffd", package["prompt"])
