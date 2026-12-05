"""Turn scheduler, discussion convergence, and read-only step/closing-recommendation helpers."""

from __future__ import annotations

import json
import os
import time
from typing import Any

from .approval_mode import approval_mode, pending_auto_input
from .constants import (
    CLOSING_WRAP_UP_RATIO,
    HOST_SPEAKER,
    MODERATOR_SPEAKER,
    RECIPE_DEFINITIONS,
    SUB_CLIS,
    active_participants,
    is_moderator_speaker,
)
from .git_ops import validate_allowed_paths
from .security import assert_safe_runtime_location
from .platform_compat import is_pid_alive
from .storage import (
    aggregate_review_cycle,
    blind_discussion_state,
    blind_round_pending_participants,
    current_decision_seq,
    has_review_for_current_decision,
    implementation_decision_approved,
    read_json,
    read_transcript,
    review_cycle_is_current,
    state_path,
    state_reviewers,
    validate_state_schema,
)
from .usage import current_active_seconds


def _pending_user_directive(state: dict[str, Any], active_p: list[str]) -> dict[str, Any] | None:
    """Return the first active priority-1 USER_DIRECTIVE that postdates any recorded DECISION."""
    dec = state.get("decision")
    dec_seq = int(dec.get("recorded_seq") or 0) if isinstance(dec, dict) else 0
    for item in state.get("queue") or []:
        cand = item.get("speaker")
        if int(item.get("priority", 99)) == 1 and (
            cand in active_p or cand in (MODERATOR_SPEAKER, HOST_SPEAKER)
        ):
            ref_seq = item.get("ref_seq")
            if ref_seq is None or dec_seq == 0 or int(ref_seq) > dec_seq:
                return item
    return None


def _has_unapproved_full_decision(state: dict[str, Any]) -> bool:
    """Return True when a full-mode meeting has a recorded DECISION not yet approved for implementation."""
    if state.get("mode") != "full":
        return False
    dec = state.get("decision")
    if not isinstance(dec, dict) or not dec.get("decision_id"):
        return False
    return not implementation_decision_approved(state)


def _implementation_scope_required(state: dict[str, Any]) -> bool:
    paths = validate_allowed_paths((state.get("decision") or {}).get("allowed_paths"))
    return not paths or "." in paths or "*" in paths


def _available_independent_reviewer(state: dict[str, Any]) -> bool:
    active = active_participants(state)
    return any(
        reviewer != state.get("implementer")
        and reviewer in active
        and not state["participants"][reviewer].get("needs_recovery")
        for reviewer in state_reviewers(state)
    )


def _active_workflow_blocks(state: dict[str, Any]) -> list[dict[str, Any]]:
    blocks = [block for block in state.get("blocks", []) if not block.get("resolved")]
    if blocks and state.get("mode") == "review" and state["phase"] == "review":
        # A standalone REDESIGN may be expressed as BLOCK. The recorded verdict is the deliverable.
        redesign_seqs = {
            verdict["seq"] for verdict in aggregate_review_cycle(state)["verdicts"].values()
            if verdict["verdict"] == "REDESIGN"
        }
        return [block for block in blocks if block["seq"] not in redesign_seqs]
    return blocks


def _awaiting_implementation_approval(state: dict[str, Any], *, check_scope_and_reviewer: bool = True) -> bool:
    """Return True when a recorded DECISION is ready for implementation authorization."""
    if state.get("status") != "active" or state.get("active_call"):
        return False
    phase = state.get("phase")
    if phase not in ("discuss", "decide", "implement"):
        return False
    if not _has_unapproved_full_decision(state):
        return False
    limits = state.get("limits") or {}
    usage = state.get("usage") or {}
    max_total = limits.get("max_total_calls")
    if max_total is not None and int(usage.get("total_calls_attempted", 0)) >= int(max_total):
        return False
    max_seconds = limits.get("max_total_seconds")
    if max_seconds is not None and current_active_seconds(state) >= float(max_seconds):
        return False
    impl = state.get("implementer")
    if not impl:
        return False
    active_p = active_participants(state)
    if impl not in active_p:
        return False
    reviewers = state_reviewers(state)
    if impl in reviewers:
        return False
    if check_scope_and_reviewer and (
        not _available_independent_reviewer(state) or _implementation_scope_required(state)
    ):
        return False
    impl_state = state.get("implementation") or {}
    # Mirror transition_phase(..., "implement") rework gate so we never suggest an unauthorized transition.
    rev_state = state.get("review") or {}
    has_prior_review = has_review_for_current_decision(state)
    pass_active = bool(impl_state.get("pass_active", False))
    if has_prior_review and not pass_active:
        max_rev = int(limits.get("max_revisions", 0))
        rev_used = int(usage.get("revisions_used", 0))
        if rev_used > max_rev or not rev_state.get("rework_pending"):
            return False
    if any(not b.get("resolved") for b in (state.get("blocks") or [])):
        return False
    if _pending_user_directive(state, active_p) is not None:
        return False
    return True


def _decision_suggested_command(session_id: str, state: dict[str, Any]) -> str | None:
    """Return the suggested follow-up command immediately after recording a DECISION."""
    if _awaiting_implementation_approval(state):
        if approval_mode(state) == "auto":
            return f"roundtable step {session_id} --execute"
        return f"roundtable phase {session_id} implement --user-approved --approval-ref <USER_INPUT_SEQ>"
    if (
        state.get("status") == "active"
        and not state.get("active_call")
        and state.get("mode") == "plan"
        and not any(not b.get("resolved") for b in (state.get("blocks") or []))
    ):
        return f"roundtable phase {session_id} complete --reason '<REASON>'"
    return None


def _automatic_input_turn(state: dict[str, Any], transcript: list[dict[str, Any]]) -> dict[str, Any] | None:
    pending = pending_auto_input(state, transcript)
    directive = _pending_user_directive(state, active_participants(state))
    if pending is not None or directive is not None:
        ref_seq = pending if pending is not None else directive["ref_seq"]
        return {"next_speaker": HOST_SPEAKER, "role": "host", "ref_seq": ref_seq,
                "reason": f"Address user input #{ref_seq} before automatic implementation"}
    questions = _unresolved_questions(state, transcript)
    if questions:
        question = next(entry for entry in transcript if entry["seq"] == questions[0])
        target = question["target"]
        role = "user" if target == "user" else "moderator" if target == MODERATOR_SPEAKER else "participant"
        return {"next_speaker": target, "role": role, "ref_seq": question["seq"], "priority": 4,
                "reason": f"Answer question #{question['seq']} before automatic implementation"}
    return None


def _pending_host_tool_turn(state: dict[str, Any]) -> dict[str, Any] | None:
    for item in state.get("queue") or []:
        if item.get("kind") == "REQUEST_TOOL" and item.get("speaker") == HOST_SPEAKER:
            return {
                "next_speaker": HOST_SPEAKER, "role": "host", "priority": item["priority"],
                "ref_seq": item["ref_seq"], "reason": item["reason"],
            }
    return None


def _observed_test_on_snapshot(test: dict[str, Any], snapshot_id: str | None) -> bool:
    return bool(
        snapshot_id and test.get("snapshot_id") == snapshot_id
        and test.get("observed") and not test.get("mutated_tree")
    )


def _passing_test_on_snapshot(test: dict[str, Any], snapshot_id: str | None) -> bool:
    return (
        _observed_test_on_snapshot(test, snapshot_id)
        and test.get("status") == "pass" and test.get("exit_code") == 0
    )


def _failed_test_seq(state: dict[str, Any], snapshot_id: str | None) -> int | None:
    impl = state.get("implementation") or {}
    test = impl.get("last_test") or {}
    seq = test.get("recorded_seq") or 0
    if (
        seq > max(int(impl.get("last_test_rework_seq") or 0), current_decision_seq(state))
        and _observed_test_on_snapshot(test, snapshot_id)
        and test.get("status") == "fail"
    ):
        return seq
    return None


def _review_rework_followup(state: dict[str, Any], reason: str) -> tuple[str, str]:
    if _implementation_scope_required(state) or not _available_independent_reviewer(state):
        return "hold", "Rework needs restricted paths and an available independent reviewer"
    return "implement", reason


def _review_followup(state: dict[str, Any], cycle: dict[str, Any]) -> tuple[str, str] | None:
    if not cycle["closed"]:
        return None
    verdict = cycle["verdict"]
    if state.get("mode") == "review":
        return "complete", f"Review delivered: {verdict}"
    if state.get("mode") != "full":
        return None
    if verdict == "REDESIGN":
        return "discuss", "Reopen discussion for the requested redesign"
    if verdict == "REQUEST_CHANGES":
        if state["review"].get("rework_pending"):
            return _review_rework_followup(state, "Address the current review cycle's requested changes")
        return None
    test = (state.get("implementation") or {}).get("last_test") or {}
    snapshot_id = cycle["snapshot_id"]
    if _passing_test_on_snapshot(test, snapshot_id):
        return "complete", "Complete after review and required host test"
    if test.get("mutated_tree") and test.get("before_snapshot_id") == snapshot_id:
        return "inspect", "Host test changed the reviewed snapshot. Inspect the worktree."
    failure_seq = _failed_test_seq(state, snapshot_id)
    if failure_seq is not None:
        if state["usage"]["revisions_used"] >= state["limits"]["max_revisions"]:
            return "limit", f"MAX_REVISIONS_EXCEEDED: no rework slot for TEST_RESULT #{failure_seq}"
        return _review_rework_followup(state, f"Address failed host TEST_RESULT #{failure_seq}")
    return "test", "Run the agreed tests on the approved snapshot"


def _next_review_turn(state: dict[str, Any]) -> dict[str, Any]:
    """Sequential blind review scheduler: one pending reviewer at a time, moderator once the cycle closes."""
    active_p = active_participants(state)
    impl = state.get("implementer")
    if not review_cycle_is_current(state):
        candidates = [r for r in state_reviewers(state) if r in active_p and r != impl]
        if candidates:
            return {"next_speaker": candidates[0], "role": "reviewer", "reason": "Independent reviewer to review snapshot"}
        return {"next_speaker": "user", "role": "user", "reason": "No independent reviewer assigned — user confirmation required"}
    agg = aggregate_review_cycle(state)
    cycle_meta = {
        "review_cycle": agg["review_cycle"],
        "review_verdict": agg["verdict"],
        "pending_reviewers": list(agg["pending"]),
    }
    if agg["closed"]:
        followup = _review_followup(state, agg)
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": followup[1] if followup else f"Review cycle {agg['review_cycle']} closed with {agg['verdict']}",
            "review_action": followup[0] if followup else None,
            **cycle_meta,
        }
    runnable = [r for r in agg["pending"] if r in active_p and r != impl]
    if runnable:
        total = len(agg["expected"])
        done = total - len(agg["pending"])
        reason = "Independent reviewer to review snapshot"
        if total > 1:
            reason = f"Sequential blind review ({done + 1}/{total}) — independent reviewer to review snapshot"
        return {"next_speaker": runnable[0], "role": "reviewer", "reason": reason, **cycle_meta}
    if not agg["expected"] and not agg["verdicts"]:
        reason = (
            "No active designated reviewer remains — user confirmation required"
            if state_reviewers(state) or (state.get("review") or {}).get("history")
            else "No independent reviewer assigned — user confirmation required"
        )
        return {"next_speaker": "user", "role": "user", "reason": reason, **cycle_meta}
    return {
        "next_speaker": "user",
        "role": "user",
        "reason": "Remaining designated reviewers are unavailable — user confirmation required",
        **cycle_meta,
    }


def compute_next_turn(state: dict[str, Any], transcript: list[dict[str, Any]]) -> dict[str, Any]:
    """Dynamic priority-based turn scheduler (Section 5 & A04)."""
    phase = state["phase"]
    status = state["status"]
    limits = state["limits"]
    usage = state["usage"]

    if status in ("completed", "aborted"):
        return {"next_speaker": None, "role": None, "reason": f"Meeting ended ({status})"}
    if status == "paused":
        return {"next_speaker": "user", "role": "user", "reason": state.get("halt_reason") or "Paused — user confirmation required"}

    active_blocks = _active_workflow_blocks(state)
    if active_blocks and (phase == "implement" or (phase == "review" and state.get("mode") == "review")):
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": f"Unresolved BLOCK #{active_blocks[0]['seq']} must be resolved",
        }
    if phase in ("implement", "review"):
        host_turn = _pending_host_tool_turn(state)
        if host_turn:
            return host_turn
    review_turn = _next_review_turn(state) if phase == "review" else None
    if state.get("mode") == "review" and review_turn and review_turn.get("review_action") == "complete":
        return review_turn

    # Budget / time exhaustion guard
    if usage["total_calls_attempted"] >= limits["max_total_calls"]:
        return {"next_speaker": "user", "role": "user", "reason": "Total call limit reached — user decision required"}
    max_total_seconds = limits.get("max_total_seconds")
    if max_total_seconds is not None and current_active_seconds(state) >= max_total_seconds:
        return {"next_speaker": "user", "role": "user", "reason": "Meeting time limit reached — user decision required"}

    if phase == "implement":
        auto = approval_mode(state) == "auto"
        if auto:
            input_turn = _automatic_input_turn(state, transcript)
            if input_turn:
                return input_turn
        if state.get("decision") and not implementation_decision_approved(state):
            if not _available_independent_reviewer(state) or _implementation_scope_required(state):
                return {
                    "next_speaker": MODERATOR_SPEAKER, "role": "moderator",
                    "reason": "The current decision needs restricted paths and an available independent reviewer",
                }
            return {
                "next_speaker": HOST_SPEAKER if auto else "user",
                "role": "host" if auto else "user",
                "reason": "The current implementation decision needs authorization",
                "automatic_phase": "implement" if auto else None,
            }
        impl = state.get("implementer")
        if impl:
            impl_state = state.get("implementation") or {}
            snapshot_id = (impl_state.get("last_known_snapshot") or {}).get("snapshot_id")
            failure_seq = _failed_test_seq(state, snapshot_id) or impl_state.get("test_rework_seq")
            turn = {"next_speaker": impl, "role": "implementer", "reason": "Designated single implementer proceeds"}
            if failure_seq is not None:
                turn["task"] = f"Address failed host TEST_RESULT #{failure_seq} within the approved scope."
            return turn
        return {"next_speaker": MODERATOR_SPEAKER, "role": "moderator", "reason": "Implementer must be assigned"}

    if review_turn is not None:
        return review_turn

    if phase in ("discuss", "decide") and _awaiting_implementation_approval(state):
        dec_id = (state.get("decision") or {}).get("decision_id", "")
        if approval_mode(state) == "auto":
            input_turn = _automatic_input_turn(state, transcript)
            if input_turn:
                return input_turn
            return {"next_speaker": HOST_SPEAKER, "role": "host", "automatic_phase": "implement",
                    "reason": f"Automatic implementation gate for decision {dec_id}"}
        return {
            "next_speaker": "user",
            "role": "user",
            "reason": f"Awaiting user approval to implement decision {dec_id}",
        }

    if phase == "decide":
        active_p = active_participants(state)
        directive = _pending_user_directive(state, active_p)
        if directive is not None:
            return {
                "next_speaker": directive["speaker"],
                "role": directive.get("role") or "participant",
                "reason": directive.get("reason", directive.get("kind", "Queue assignment")),
                "priority": 1,
                "ref_seq": directive.get("ref_seq"),
            }
        return {"next_speaker": MODERATOR_SPEAKER, "role": "moderator", "reason": "Moderator to write decision and assign roles"}

    # phase == "discuss"
    rounds = blind_discussion_state(state)
    if usage["no_progress_streak"] >= limits["max_no_progress"]:
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": f"Discussion stalled ({usage['no_progress_streak']}/{limits['max_no_progress']}) — moderator conclusion from existing evidence or user decision required",
        }
    if usage["discussion_calls_attempted"] >= limits["max_discussion_calls"]:
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": f"Discussion call limit reached ({usage['discussion_calls_attempted']}/{limits['max_discussion_calls']}) — moderator conclusion or user decision required",
        }

    # Check priority queue: 1=USER_DIRECTIVE, 2=BLOCK, 3=INTERRUPT, 4=QUESTION/CHALLENGE, 5=REQUEST_TOOL
    active_p = active_participants(state)
    if rounds is not None:
        if active_blocks:
            return {
                "next_speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "reason": f"Review unresolved BLOCK #{active_blocks[0]['seq']}",
            }
        pending = blind_round_pending_participants(state, rounds)
        if pending:
            last_spoke, _ = _discussion_convergence(active_p, transcript)
            pending.sort(key=lambda p: (last_spoke.get(p, 0), p))
            return {
                "next_speaker": pending[0],
                "role": "participant",
                "reason": f"Blind opening round {rounds['current_round']}/{rounds['total_rounds']}",
                "blind_round": rounds["current_round"],
                "blind_rounds_total": rounds["total_rounds"],
                "blind_pending": pending,
            }
    queue = state.get("queue") or []
    for item in queue:
        cand = item.get("speaker")
        if cand in (MODERATOR_SPEAKER, HOST_SPEAKER):
            return {
                "next_speaker": cand,
                "role": item.get("role") or ("host" if cand == HOST_SPEAKER else "moderator"),
                "reason": item.get("reason", item.get("kind", "Queue assignment")),
                "priority": int(item.get("priority", 99)),
                "ref_seq": item.get("ref_seq"),
            }
        if cand in active_p:
            consec = int(state["participants"][cand].get("consecutive_turns", 0))
            prio = int(item.get("priority", 99))
            # Anti-monopoly: block >2 consecutive unless priority <= 4 (user/block/interrupt/direct question)
            if consec >= 2 and prio > 4:
                continue
            return {
                "next_speaker": cand,
                "role": item.get("role") or "participant",
                "reason": item.get("reason", item.get("kind", "Queue assignment")),
                "priority": prio,
                "ref_seq": item.get("ref_seq"),
            }

    if active_blocks:
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": f"Review unresolved BLOCK #{active_blocks[0]['seq']}",
        }

    # Pick an active participant who has spoken least recently (or hasn't spoken since last USER_INPUT/PROPOSE)
    last_spoke, passed_since_last_change = _discussion_convergence(active_p, transcript)

    # If all active participants have signaled PASS/CONSENSUS/AGREE since last substantive message, hand to moderator
    if active_p and len(passed_since_last_change) >= len(active_p):
        return {
            "next_speaker": MODERATOR_SPEAKER,
            "role": "moderator",
            "reason": "All participants signaled consensus/pass — moderator to summarize conclusion",
        }

    # Prefer active participants who haven't passed yet and spoke earliest
    candidates = [p for p in active_p if p not in passed_since_last_change] or list(active_p)
    candidates.sort(key=lambda p: (last_spoke.get(p, 0), p))
    chosen = candidates[0] if candidates else MODERATOR_SPEAKER
    return {
        "next_speaker": chosen,
        "role": "participant" if chosen in active_p else "moderator",
        "reason": "Regular follow-up turn (least recent speaker)",
    }


def _discussion_convergence(
    active_p: list[str], transcript: list[dict[str, Any]]
) -> tuple[dict[str, int], set[str]]:
    """Return (last spoken seq per active participant, participants who passed since the last substantive entry)."""
    last_spoke: dict[str, int] = {p: 0 for p in active_p}
    passed_since_last_change: set[str] = set()
    last_substantive_seq = 0
    for entry in transcript:
        sp = entry.get("speaker")
        et = entry.get("type")
        seq = int(entry.get("seq", 0))
        if sp in last_spoke:
            last_spoke[sp] = seq
        if et in ("USER_INPUT", "PROPOSE", "DISAGREE", "CHALLENGE", "QUESTION", "INTERRUPT", "BLOCK"):
            last_substantive_seq = seq
            passed_since_last_change.clear()
        elif et in ("PASS", "CONSENSUS", "AGREE") and sp in active_p and seq > last_substantive_seq:
            passed_since_last_change.add(sp)
    return last_spoke, passed_since_last_change


def _step_sub_cli_turn(status: dict[str, Any]) -> dict[str, str] | None:
    if status["status"] != "active" or status.get("active_call"):
        return None
    turn = status["next_turn"] or {}
    speaker = turn.get("next_speaker")
    role = turn.get("role") or "participant"
    if (
        role in ("host", "moderator", "user")
        or speaker in (MODERATOR_SPEAKER, HOST_SPEAKER, "user", None)
        or speaker not in SUB_CLIS
        or speaker not in status["active_participants"]
    ):
        return None
    mode = "write" if status["phase"] == "implement" and role == "implementer" else "read-only"
    return {"speaker": speaker, "role": role, "mode": mode}


def _active_call_is_stale(active_call: dict[str, Any] | None) -> bool:
    """Mirror recover_session liveness: stale when the child pid is dead and host_pid is missing, dead, or ourselves."""
    if not active_call:
        return False
    if is_pid_alive(active_call.get("pid")):
        return False
    host_pid = active_call.get("host_pid")
    if host_pid and host_pid != os.getpid() and is_pid_alive(host_pid):
        return False
    return True


def _override_limit_command(session_id: str, limit: str) -> str:
    return f"roundtable override-limit {session_id} --limit {limit} --value <VALUE> --reason '<REASON>' --user-approved"


def _halt_action(
    session_id: str, reason: str | None, *, phase: str, automatic_budget: bool = False,
) -> dict[str, Any]:
    code = (reason or "").partition(":")[0].partition(" ")[0] or "PAUSED"
    limits = {
        "MAX_REVISIONS_EXCEEDED": "max_revisions",
        "MAX_TOTAL_CALLS_REACHED": "max_total_calls",
        "MAX_DISCUSSION_CALLS_REACHED": "max_discussion_calls",
        "MAX_TOTAL_TIME_REACHED": "max_total_seconds",
        "DISCUSSION_STALLED": "max_no_progress",
    }
    needs_user = True
    if not reason or code in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE"):
        command = f"roundtable resume {session_id}"
        needs_user = False
    elif code == "SESSION_STATE_TAMPERED" or "ALLOWED_PATHS_VIOLATION" in reason:
        command = None
    elif phase == "implement" and code in (
        "PARTIAL_WRITE_AFTER_FAILURE", "PARTIAL_WRITE_RECOVERY_REQUIRED", "EXTERNAL_DRIFT_DETECTED",
    ):
        return {
            "code": code,
            "command": (
                f"roundtable phase {session_id} implement --user-approved --allow-drift-override "
                "--approval-ref <USER_INPUT_SEQ>"
            ),
            "needs_user": True,
            "guidance": (
                f"Inspect the diff with `roundtable snapshot {session_id} --kind check`. "
                "If the user explicitly approves the changes, record the approval as a new USER_INPUT "
                "and use its sequence number in the recovery command."
            ),
        }
    elif code in (
        "PARTIAL_WRITE_AFTER_FAILURE", "PARTIAL_WRITE_RECOVERY_REQUIRED",
        "EXTERNAL_DRIFT_DETECTED", "POST_REVIEW_DRIFT", "SNAPSHOT_MISMATCH",
    ):
        command = f"roundtable snapshot {session_id} --kind check"
    elif code in limits:
        needs_user = not automatic_budget
        command = (
            f"roundtable step {session_id} --execute"
            if automatic_budget else _override_limit_command(session_id, limits[code])
        )
    else:
        command = f"roundtable status {session_id}"
        code = "PAUSED" if not code.isupper() else code
    return {"code": code, "command": command, "needs_user": needs_user}


def _suggest_command(session_id: str, status: dict[str, Any]) -> str | None:
    status_command = f"roundtable status {session_id}"
    if status.get("active_call"):
        if _active_call_is_stale(status["active_call"]):
            return f"roundtable recover {session_id}"
        return status_command
    if status.get("automatic_budget"):
        return f"roundtable step {session_id} --execute"
    if status["status"] == "paused":
        return status_command
    if status["status"] != "active":
        return None
    if status.get("awaiting_user_approval"):
        return f"roundtable phase {session_id} implement --user-approved --approval-ref <USER_INPUT_SEQ>"

    turn = status["next_turn"] or {}
    if turn.get("automatic_phase"):
        return f"roundtable step {session_id} --execute"
    speaker = turn.get("next_speaker")
    role = turn.get("role") or "participant"
    phase = status["phase"]
    mode = status.get("mode")
    ref_seq = turn.get("ref_seq")
    if role == "host" or speaker == HOST_SPEAKER:
        reply_flag = f" --reply-to {ref_seq}" if ref_seq else ""
        return (
            f"roundtable record {session_id} --speaker host --role host "
            f"--type PROPOSE{reply_flag} --summary '...' --content '...'"
        )
    if role == "moderator" or speaker == MODERATOR_SPEAKER:
        active_blocks = status.get("active_blocks") or []
        if active_blocks and (turn.get("priority") == 2 or "BLOCK" in str(turn.get("reason", ""))):
            bseq = active_blocks[0]["seq"]
            return f"roundtable unblock {session_id} --block-seq {bseq} --by moderator --reason '...'"
        if turn.get("priority") == 4 and ref_seq:
            return (
                f"roundtable record {session_id} --speaker moderator --role moderator "
                f"--type PROPOSE --reply-to {ref_seq} --summary '...' --content '...'"
            )
        if phase == "review" and turn.get("review_verdict"):
            action = turn.get("review_action")
            if action in ("complete", "implement", "discuss"):
                return f"roundtable phase {session_id} {action} --reason '{turn['reason']}'"
            if action == "test":
                return f"roundtable run-test {session_id} --command '<TEST_COMMAND>'"
            if action == "inspect":
                return f"roundtable snapshot {session_id} --kind check"
            if action == "limit":
                return _override_limit_command(session_id, "max_revisions")
            return None
        if mode == "discuss":
            if turn.get("discussion_summary_current"):
                return f"roundtable phase {session_id} complete --reason 'Discussion summarized'"
            return f"roundtable summary {session_id} --content '<SUMMARY>'"
        if mode == "plan":
            return (
                f"roundtable decide {session_id} --decision-id <DECISION_ID> "
                "--chosen '<CHOSEN_OPTION>' --rationale '<RATIONALE>' --scope '<SCOPE>' "
                "--allowed-path <PATH> --criteria '<ACCEPTANCE_CRITERION>'"
            )
        return (
            f"roundtable decide {session_id} --decision-id <DECISION_ID> "
            "--chosen '<CHOSEN_OPTION>' --rationale '<RATIONALE>' --scope '<SCOPE>' "
            "--implementer <IMPLEMENTER> --reviewer <REVIEWER> --allowed-path <PATH>"
        )

    sub_cli_turn = _step_sub_cli_turn(status)
    if sub_cli_turn:
        task_flag = f" --task '{turn['task']}'" if turn.get("task") else ""
        return (
            f"roundtable invoke {session_id} --participant {speaker} --role {role} "
            f"--mode {sub_cli_turn['mode']}{task_flag}"
        )
    return status_command if speaker == "user" else None


def _unresolved_questions(state: dict[str, Any], transcript: list[dict[str, Any]]) -> list[int]:
    """QUESTION seqs whose addressee has not answered with an explicit reply_to.

    Queue consumption is not proof of an answer (a PASS pops the queue item), so resolution is
    judged only by a later entry from the addressee whose reply_to points at the QUESTION.
    Questions addressed to user are answered by a user USER_INPUT --reply-to <seq>. Questions to
    participants that are no longer active are ignored so a degraded participant cannot pin the meeting.
    """
    active_p = active_participants(state)
    # Transcript is append-only in seq order, so a question is registered before any valid answer is seen;
    # replies recorded earlier than the question (forward references) never resolve it.
    open_questions: dict[int, str] = {}
    for entry in transcript:
        seq = int(entry.get("seq", 0))
        speaker = entry.get("speaker")
        reply_to = entry.get("reply_to")
        if isinstance(reply_to, int) and not isinstance(reply_to, bool) and reply_to in open_questions:
            addressee = open_questions[reply_to]
            if seq > reply_to:
                if addressee == "user":
                    if speaker == "user" and entry.get("type") == "USER_INPUT":
                        del open_questions[reply_to]
                elif addressee == MODERATOR_SPEAKER:
                    if is_moderator_speaker(speaker):
                        del open_questions[reply_to]
                elif speaker == addressee:
                    del open_questions[reply_to]
        if entry.get("type") != "QUESTION":
            continue
        target = entry.get("target")
        if target == "moderator":
            open_questions[seq] = MODERATOR_SPEAKER
        elif target == "user" or target in active_p:
            open_questions[seq] = target
    return sorted(open_questions)


def _closing_commands(session_id: str, state: dict[str, Any], recipe: str) -> list[str]:
    summary_cmd = f"roundtable summary {session_id} --content '<SUMMARY>'"
    complete_cmd = f"roundtable phase {session_id} complete --reason '<REASON>'"
    decide_base = (
        f"roundtable decide {session_id} --decision-id <DECISION_ID> "
        "--chosen '<CHOSEN_OPTION>' --rationale '<RATIONALE>' --scope '<SCOPE>'"
    )
    decide_tail = " --allowed-path <PATH> --criteria '<ACCEPTANCE_CRITERION>'"
    decide_cmd = decide_base + decide_tail
    if state.get("mode") == "full":
        # Full mode keeps the decide -> implement -> review gates instead of a direct completion.
        return [
            decide_base + " --implementer <IMPLEMENTER> --reviewer <REVIEWER>" + decide_tail,
            f"roundtable phase {session_id} implement --user-approved --approval-ref <USER_INPUT_SEQ>",
        ]
    actions = (RECIPE_DEFINITIONS.get(recipe, {}).get("closing") or {}).get("close_actions") or []
    by_action = {"summary": summary_cmd, "decide": decide_cmd, "complete": complete_cmd}
    return [by_action[a] for a in actions if a in by_action]


def _read_consistent_view(
    session_id: str, attempts: int = 3
) -> tuple[dict[str, Any], list[dict[str, Any]], bool]:
    """Lock-free read of (state, transcript) that reflect the same committed point.

    Writers append to the transcript before saving state, so a transcript seq beyond state['last_seq']
    (or state changing between reads) means a write is in flight. Retry a few times, then report
    the view as inconsistent so callers can defer instead of acting on mixed snapshots.
    """
    sp = state_path(session_id)
    state: dict[str, Any] = {}
    transcript: list[dict[str, Any]] = []
    for _ in range(max(1, attempts)):
        before = sp.read_bytes()
        state = json.loads(before.decode("utf-8"))
        validate_state_schema(state, session_id=session_id)
        assert_safe_runtime_location(state.get("repo_root"))
        transcript = read_transcript(session_id, ignore_corrupt_tail=True)
        last_tr_seq = int(transcript[-1].get("seq", 0)) if transcript else 0
        if before == sp.read_bytes() and last_tr_seq <= int(state.get("last_seq", 0)):
            return state, transcript, True
    return state, transcript, False


def _build_closing_recommendation(
    session_id: str,
    state: dict[str, Any],
    transcript: list[dict[str, Any]],
    consistent: bool = True,
    now_ts: float | None = None,
) -> dict[str, Any] | None:
    """Pure read-only, non-destructive wrap-up guidance for recipe meetings in discuss phase.

    Every input (status, phase, usage, limits, blocks, active_call, transcript) comes from one read.
    """
    recipe = state.get("recipe")
    closing = (RECIPE_DEFINITIONS.get(recipe or "", {}) or {}).get("closing")
    if (
        not closing
        or state.get("status") != "active"
        or state.get("phase") != "discuss"
        or _has_unapproved_full_decision(state)
    ):
        return None

    usage = state["usage"]
    limits = state["limits"]
    elapsed = current_active_seconds(state, now_ts if now_ts is not None else time.time())
    ready_reasons: list[str] = []
    wrap_reasons: list[str] = []
    if int(usage.get("no_progress_streak", 0)) >= int(limits["max_no_progress"]):
        ready_reasons.append("discussion_stalled")
    budgets = (
        ("discussion_calls", usage.get("discussion_calls_attempted", 0), limits.get("max_discussion_calls")),
        ("total_calls", usage.get("total_calls_attempted", 0), limits.get("max_total_calls")),
        ("elapsed_seconds", elapsed, limits.get("max_total_seconds")),
    )
    for name, used, cap in budgets:
        if not cap:
            continue
        if float(used) >= float(cap):
            ready_reasons.append(f"{name}_budget_reached")
        elif float(used) >= CLOSING_WRAP_UP_RATIO * float(cap):
            wrap_reasons.append(f"{name}_budget_80pct")
    active_p = active_participants(state)
    _, passed = _discussion_convergence(active_p, transcript)
    blind_active = blind_discussion_state(state) is not None
    if not blind_active and active_p and len(passed) >= len(active_p):
        ready_reasons.append("all_participants_converged")

    if not ready_reasons and not wrap_reasons:
        return None

    open_questions = _unresolved_questions(state, transcript)
    open_blocks = [int(b["seq"]) for b in state.get("blocks") or [] if not b.get("resolved")]
    deferred: list[str] = []
    if not consistent:
        deferred.append(
            "the session changed while it was being read; step again (run roundtable recover if this persists)"
        )
    if state.get("active_call"):
        deferred.append("a participant call is in flight; wait for it or recover before closing")
    if open_blocks:
        deferred.append("unresolved BLOCK " + ", ".join(f"#{s}" for s in open_blocks) + " (use roundtable unblock)")
    if open_questions:
        deferred.append(
            "unanswered QUESTION " + ", ".join(f"#{s}" for s in open_questions)
            + " (answer with record --reply-to <seq>)"
        )

    if deferred:
        stage = "deferred"
    elif ready_reasons:
        stage = "ready_to_close"
    else:
        stage = "wrap_up_soon"
    return {
        "recipe": recipe,
        "mode": state.get("mode"),
        "stage": stage,
        "should_close": stage == "ready_to_close",
        "reasons": ready_reasons + wrap_reasons,
        "deferred_reason": "; ".join(deferred) or None,
        "unresolved_questions": open_questions,
        "unresolved_blocks": open_blocks,
        "template_sections": list(closing.get("template_sections") or []),
        "suggested_closing_commands": _closing_commands(session_id, state, recipe),
        "handoff_hint": closing.get("handoff_hint"),
    }
