"""Opt-in repeated parallel discussion rounds (``step --execute --parallel-round``).

One host command runs one read-only discussion round. Each round:

1. Under the session lock, it checks the meeting gates, freezes a shared briefing plus transcript and
   knowledge cutoffs, builds every member prompt from that one view (rejecting before any spawn when a
   prompt or the whole batch budget cannot fit), reserves every attempt, and persists the ordered
   batch. A sentinel ``active_call`` keeps every existing single-call guard and phase transition closed.
2. The members run concurrently through the normal contained runner, each with its own native session,
   model, effort and per-call timeout.
3. After every worker settles, one locked pass commits the replies in member order. A newer transcript
   entry (user input, host action) suppresses the whole staged set; a committed BLOCK suppresses later
   members. Every confirmed launch is charged once; unlaunched slots are refunded.

``--retry-round`` reruns only missing members against the same briefing and cutoffs. Recovery
(``recover_session``) reconciles a crashed batch by invocation ID and never relaunches a slot.
"""

from __future__ import annotations

import hashlib
import math
import os
import threading
import time
import uuid
from concurrent.futures import Future, ThreadPoolExecutor
from typing import Any

from .cli_runner import run_sub_cli
from .config import validate_effort_level, validate_model_name
from .constants import (
    PARALLEL_ROUND_SCHEMA_VERSION,
    active_participants,
    redact_secrets,
    redact_secrets_deep,
)
from .engine_state import _load_state, _save_state, work_root
from .engine_step import _unresolved_questions, compute_next_turn
from .platform_compat import is_pid_alive, is_process_group_alive
from .prompts import build_participant_prompt
from .storage import (
    append_live_event,
    append_transcript_entry,
    blind_discussion_state,
    read_transcript,
    session_lock,
    unix_now,
    utc_now,
    write_diagnostic_log,
)
from .usage import check_80pct_warnings, check_preflight_budgets, pause_clock, record_call_usage

BATCH_KIND = "parallel_round"
# Single clock for the shared round deadline (same domain as the runner's time.monotonic()).
_monotonic = time.monotonic
HISTORY_LIMIT = 20
_PAUSING_ERRORS = ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE")
_SETTLED_SLOT_STATES = ("committed", "failed", "refunded", "suppressed")


class ParallelRoundRejected(RuntimeError):
    """The round was refused before any reservation or spawn."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(f"{code}: {message}")
        self.code = code
        self.detail = message


class _DeadlineExceeded(RuntimeError):
    """The shared batch deadline passed before the prompt could be delivered."""


def _engine() -> Any:
    from . import engine  # Lazy: engine imports this module lazily as well.

    return engine


def is_batch_call(active_call: dict[str, Any] | None) -> bool:
    return isinstance(active_call, dict) and active_call.get("kind") == BATCH_KIND


# Batches currently executing in this process (the owner pid alone cannot tell a live in-process
# batch from one left behind by an earlier crashed call in the same long-lived process).
_LIVE_BATCHES: set[str] = set()
_LIVE_LOCK = threading.Lock()


def batch_needs_recovery(state: dict[str, Any]) -> bool:
    """True when a parallel batch marker was left behind by a dead (or no longer running) owner."""
    ac = state.get("active_call")
    if not is_batch_call(ac):
        return False
    host_pid = ac.get("host_pid")
    if host_pid == os.getpid():
        with _LIVE_LOCK:
            return ac.get("invocation_id") not in _LIVE_BATCHES
    return not is_pid_alive(host_pid)


def require_settled_batch(state: dict[str, Any]) -> None:
    """Fence host appends behind recovery: an interrupted batch may have committed transcript entries
    (for example a BLOCK) whose effects are not yet applied; a newer append would skip them."""
    if batch_needs_recovery(state):
        raise RuntimeError(
            "RECOVERY_REQUIRED: an interrupted parallel round must be reconciled first; run `roundtable recover <ID>`"
        )


def parallel_round_status(state: dict[str, Any]) -> dict[str, Any] | None:
    """Compact read-only view of the current parallel round for status output."""
    pr = state.get("parallel_round")
    if not isinstance(pr, dict):
        return None
    members = list(pr.get("members") or [])
    submitted = dict(pr.get("submitted") or {})
    batch = pr.get("batch") or None
    return {
        "round": pr.get("round"),
        "status": pr.get("status"),
        "closed_reason": pr.get("closed_reason"),
        "members": members,
        "submitted": submitted,
        "missing": [m for m in members if m not in submitted],
        "failed": dict(pr.get("failed") or {}),
        "suppressed": list(pr.get("suppressed") or []),
        "cutoff_seq": pr.get("cutoff_seq"),
        "cutoff_k_seq": pr.get("cutoff_k_seq"),
        "briefing_sha256": pr.get("briefing_sha256"),
        "batch": None if not batch else {
            "batch_id": batch.get("batch_id"),
            "attempt": batch.get("attempt"),
            "slots": {
                p: {"state": s.get("state"), "pid": s.get("pid"), "invocation_id": s.get("invocation_id")}
                for p, s in (batch.get("slots") or {}).items()
            },
        },
    }


# ---------------------------------------------------------------------------
# Phase 1: gates, frozen view, all-or-nothing reservation
# ---------------------------------------------------------------------------


def _check_common_gates(state: dict[str, Any]) -> None:
    ac = state.get("active_call")
    if ac:
        if is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid")):
            raise ParallelRoundRejected("CALL_IN_PROGRESS", f"{ac.get('participant')} is running")
        raise ParallelRoundRejected("RECOVERY_REQUIRED", "run `roundtable recover` before starting a round")
    if state["status"] != "active":
        raise ParallelRoundRejected(
            "SESSION_NOT_ACTIVE", f"status={state['status']}, halt_reason={state.get('halt_reason')}"
        )
    if state["phase"] != "discuss" or state.get("mode") == "review":
        raise ParallelRoundRejected(
            "PARALLEL_ROUND_FORBIDDEN_IN_PHASE",
            f"phase={state['phase']} mode={state.get('mode')}; parallel rounds apply to read-only discussion only",
        )
    blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]
    if blocks:
        raise ParallelRoundRejected("UNRESOLVED_BLOCK", f"BLOCK #{blocks[0]['seq']} must be resolved first")


def _stale_entries(pr: dict[str, Any], transcript: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Entries after the frozen cutoff that are not this round's own committed replies."""
    own = {int(seq) for seq in (pr.get("submitted") or {}).values()}
    cutoff = int(pr.get("cutoff_seq", 0))
    return [e for e in transcript if int(e.get("seq", 0)) > cutoff and int(e["seq"]) not in own]


def _close_round(pr: dict[str, Any], status: str, reason: str | None) -> None:
    pr["status"] = status
    pr["closed_reason"] = reason


def _archive_round(state: dict[str, Any]) -> None:
    pr = state.get("parallel_round")
    if not isinstance(pr, dict):
        return
    if pr.get("status") == "open":
        _close_round(pr, "closed", "superseded")
    history = list(pr.get("history") or [])
    history.append({
        "round": pr.get("round"),
        "status": pr.get("status"),
        "closed_reason": pr.get("closed_reason"),
        "members": pr.get("members"),
        "submitted": pr.get("submitted"),
        "failed": pr.get("failed"),
        "suppressed": pr.get("suppressed"),
        "briefing_sha256": pr.get("briefing_sha256"),
        "cutoff_seq": pr.get("cutoff_seq"),
    })
    pr["history"] = history[-HISTORY_LIMIT:]


def _check_meeting_gates(state: dict[str, Any], transcript: list[dict[str, Any]]) -> list[str]:
    """Shared new-round/retry gate: queued host/user actions and non-participant turns come first."""
    active = active_participants(state)
    host_items = [q for q in state.get("queue") or [] if q.get("speaker") not in active]
    if host_items:
        item = host_items[0]
        raise ParallelRoundRejected(
            "PENDING_HOST_ACTION",
            f"{item.get('speaker')} must handle {item.get('kind') or 'a queued item'} "
            f"(ref #{item.get('ref_seq')}) before the next round",
        )
    # User-addressed questions are not queued; an unanswered one must reach the user first.
    targets = {int(e.get("seq", 0)): e.get("target") for e in transcript}
    user_questions = [s for s in _unresolved_questions(state, transcript) if targets.get(s) == "user"]
    if user_questions:
        raise ParallelRoundRejected(
            "PENDING_USER_QUESTION", f"QUESTION #{user_questions[0]} awaits a USER_INPUT --reply-to answer"
        )
    nxt = compute_next_turn(state, transcript)
    if nxt.get("next_speaker") not in active:
        raise ParallelRoundRejected(
            "MEETING_GATE", f"next turn belongs to {nxt.get('next_speaker')}: {nxt.get('reason', '')}"
        )
    return active


def _mark_native_stale(state: dict[str, Any], member: str, native_sid: str | None) -> None:
    """A launched but uncommitted turn may live on in the provider session: resume from a fresh one."""
    if native_sid:
        p_state = state["participants"][member]
        p_state["native_session_id"] = native_sid
        p_state["needs_recovery"] = True


def _plan_new_round(
    state: dict[str, Any], transcript: list[dict[str, Any]], briefing: str | None
) -> tuple[list[str], dict[str, Any], list[str]]:
    notes: list[str] = []
    if briefing is None or not briefing.strip():
        raise ParallelRoundRejected("BRIEFING_REQUIRED", "a new parallel round needs --briefing or --briefing-file")
    rounds = blind_discussion_state(state)
    if rounds is not None and (rounds.get("submitted") or int(rounds.get("current_round", 1)) != 1):
        raise ParallelRoundRejected(
            "BLIND_OPENING_IN_PROGRESS",
            "finish the sequential blind opening already in progress before starting parallel rounds",
        )
    active = _check_meeting_gates(state, transcript)
    if len(active) < 2:
        raise ParallelRoundRejected("TOO_FEW_PARTICIPANTS", "a parallel round needs at least two active participants")

    prev = state.get("parallel_round")
    if isinstance(prev, dict) and prev.get("status") == "open":
        missing = [m for m in prev.get("members") or [] if m not in (prev.get("submitted") or {})]
        notes.append(f"Closed incomplete round {prev.get('round')} (missing: {', '.join(missing) or '-'}) for the new briefing")
    if rounds is not None:
        rounds.update(active=False, current_round=0, ended_reason="parallel_round")
        notes.append("Replaced the unstarted sequential blind opening with this parallel round")

    clean = redact_secrets(briefing)
    k_entries = state.get("knowledge_entries") or []
    round_no = int((prev or {}).get("round", 0)) + 1 if isinstance(prev, dict) else 1
    pr = {
        "round": round_no,
        "status": "open",
        "closed_reason": None,
        "briefing": clean,
        "briefing_sha256": hashlib.sha256(clean.encode("utf-8")).hexdigest(),
        "cutoff_seq": int(transcript[-1]["seq"]) if transcript else 0,
        "cutoff_k_seq": max((int(k.get("k_seq", 0)) for k in k_entries), default=0),
        "members": list(active),
        "submitted": {},
        "failed": {},
        "suppressed": [],
        "attempts": 0,
        "batch": None,
        "history": [],
    }
    return list(active), pr, notes


def _plan_retry(
    state: dict[str, Any], transcript: list[dict[str, Any]], briefing: str | None
) -> tuple[list[str], dict[str, Any], list[str]]:
    if briefing:
        raise ParallelRoundRejected("BRIEFING_NOT_ALLOWED", "--retry-round reuses the frozen briefing; omit --briefing")
    pr = state.get("parallel_round")
    if not isinstance(pr, dict) or pr.get("status") != "open":
        raise ParallelRoundRejected("NO_OPEN_ROUND", "there is no incomplete parallel round to retry")
    active = active_participants(state)
    missing = [m for m in pr["members"] if m not in pr["submitted"] and m in active]
    if not missing:
        raise ParallelRoundRejected("NO_OPEN_ROUND", "every active member of the round already replied")
    stale = _stale_entries(pr, transcript)
    if stale:
        return [], pr, [f"STALE:{stale[0]['seq']}"]
    # A committed peer reply (REQUEST_TOOL, user/moderator QUESTION, ...) may have queued a host action.
    _check_meeting_gates(state, transcript)
    return missing, pr, []


def _build_member_prompt(
    session_id: str, state: dict[str, Any], transcript: list[dict[str, Any]], pr: dict[str, Any], member: str, task: str
) -> dict[str, Any]:
    eng = _engine()
    eng._validate_sub_cli(state, member, "invoke")
    handoff = eng._build_handoff_for_invocation(session_id, state, "participant", None)
    try:
        pkg = build_participant_prompt(
            state=state,
            transcript=transcript,
            participant=member,
            role="participant",
            mode="read-only",
            task=task,
            handoff_context=handoff,
            active_repo_root=work_root(state),
            parallel_round={
                "round": pr["round"],
                "briefing": pr["briefing"],
                "cutoff_seq": pr["cutoff_seq"],
                "cutoff_k_seq": pr["cutoff_k_seq"],
            },
        )
    except RuntimeError as exc:
        raise ParallelRoundRejected("BRIEFING_DOES_NOT_FIT", f"{member}: {exc}") from exc
    if not pkg.get("briefing_included"):
        raise ParallelRoundRejected("BRIEFING_DOES_NOT_FIT", f"{member}: the full briefing does not fit max_input_bytes")
    return pkg


def _eligible_refs(state: dict[str, Any], member: str, pkg: dict[str, Any]) -> list[int]:
    """Transcript seqs this reply may answer from the queue.

    Always the current prompt's fully included seqs. On a confirmed resume of the same native session,
    also the earlier fully delivered refs still queued for this member (their full text is already in
    that session's context, though the delta cursor has moved past them). First calls, recovery
    prompts and replaced sessions never inherit old visibility.
    """
    eligible = {int(s) for s in pkg["fully_included_seqs"]}
    p_state = state["participants"][member]
    native_sid = None if p_state.get("needs_recovery") else p_state.get("native_session_id")
    prior = p_state.get("parallel_delivered_refs") or {}
    if pkg["call_kind"] == "resume" and native_sid and prior.get("native_session_id") == native_sid:
        queued = {
            int(item.get("ref_seq") or 0)
            for item in state.get("queue") or []
            if item.get("speaker") == member
        }
        eligible |= {int(s) for s in prior.get("refs") or [] if int(s) in queued}
    return sorted(eligible)


def _check_batch_budget(state: dict[str, Any], members: list[str]) -> tuple[int, float]:
    """Return (timeout, absolute deadline) pinned at the moment the remaining budget is measured."""
    limits, usage = state["limits"], state["usage"]
    need = len(members)
    if usage["total_calls_attempted"] + need > limits["max_total_calls"]:
        raise ParallelRoundRejected(
            "BATCH_EXCEEDS_BUDGET",
            f"{need} call(s) exceed max_total_calls ({usage['total_calls_attempted']}/{limits['max_total_calls']})",
        )
    if usage["discussion_calls_attempted"] + need > limits["max_discussion_calls"]:
        raise ParallelRoundRejected(
            "BATCH_EXCEEDS_BUDGET",
            f"{need} call(s) exceed max_discussion_calls ({usage['discussion_calls_attempted']}/{limits['max_discussion_calls']})",
        )
    timeouts = []
    measured_at = _monotonic()
    for member in members:
        pf = check_preflight_budgets(state, member, "discuss")
        if not pf["allowed"]:
            raise ParallelRoundRejected("BATCH_EXCEEDS_BUDGET", f"{member}: {'; '.join(pf['reasons'])}")
        timeouts.append(int(pf["effective_call_timeout_seconds"]))
    timeout = min(timeouts) if timeouts else 0
    if timeout < 1:
        raise ParallelRoundRejected("BATCH_EXCEEDS_BUDGET", "no meeting time left for a call")
    return timeout, measured_at + timeout


def _reserve(
    session_id: str, briefing: str | None, retry_round: bool, task: str
) -> dict[str, Any]:
    """Validate, freeze and reserve the batch under one lock. Raises ParallelRoundRejected."""
    with session_lock(session_id):
        state = _load_state(session_id)
        transcript = read_transcript(session_id)
        _check_common_gates(state)
        if retry_round:
            members, pr, notes = _plan_retry(state, transcript, briefing)
            if notes and notes[0].startswith("STALE:"):
                _close_round(pr, "closed", "stale")
                _save_state(session_id, state)
                raise ParallelRoundRejected(
                    "ROUND_STALE",
                    f"entry #{notes[0][6:]} was recorded after the round cutoff #{pr['cutoff_seq']}; "
                    "the round is closed, start a new round with a fresh briefing",
                )
        else:
            members, pr, notes = _plan_new_round(state, transcript, briefing)
        timeout, deadline_monotonic = _check_batch_budget(state, members)
        if not retry_round:
            _archive_round(state)
            prev = state.get("parallel_round")
            pr["history"] = list(prev.get("history") or []) if isinstance(prev, dict) else []
            state["parallel_round"] = pr
        packages = {m: _build_member_prompt(session_id, state, transcript, pr, m, task) for m in members}
        models: dict[str, tuple[str | None, str | None]] = {}
        for member in members:
            eff_model = (state.get("participant_models") or {}).get(member)
            eff_effort = (state.get("participant_efforts") or {}).get(member)
            models[member] = (
                validate_model_name(member, eff_model) if eff_model is not None else None,
                validate_effort_level(member, eff_effort) if eff_effort is not None else None,
            )

        # Everything fits: persist the reservation (v4 promotion is permanent for this session).
        state["schema_version"] = max(int(state["schema_version"]), PARALLEL_ROUND_SCHEMA_VERSION)
        batch_id = f"batch-{uuid.uuid4().hex[:12]}"
        now_iso, now_epoch = utc_now(), unix_now()
        slots: dict[str, dict[str, Any]] = {}
        for member in members:
            pkg = packages[member]
            p_state = state["participants"][member]
            state["usage"]["total_calls_attempted"] += 1
            state["usage"]["discussion_calls_attempted"] += 1
            state["usage"]["participants"][member]["attempts"] += 1
            slots[member] = {
                "invocation_id": f"inv-{uuid.uuid4().hex[:12]}",
                "participant": member,
                "state": "reserved",
                "pid": None,
                "native_session_id": None if p_state.get("needs_recovery") else p_state.get("native_session_id"),
                "session_generation": int(p_state.get("session_generation", 1)),
                "prompt_bytes": pkg["prompt_bytes"],
                "call_kind": pkg["call_kind"],
                "upper_seq": pkg["upper_seq"],
                "delivered_up_to_seq": pkg["delivered_up_to_seq"],
                # Queue consumption bound: only entries whose full text reached this member.
                "visible_upper_seq": min(int(pkg["upper_seq"]), int(pkg["fully_delivered_up_to_seq"])),
                # Exact transcript seqs whose full text this prompt carried (no snippets or omission
                # markers): only queue requests among them can be answered by this reply.
                "visible_seqs": _eligible_refs(state, member, pkg),
                "delivered_knowledge_seq": pkg["delivered_knowledge_seq"],
                "knowledge_upper_seq": pkg["knowledge_upper_seq"],
                "truncated_remaining": pkg["truncated_remaining"],
                "single_entry_truncated": pkg["single_entry_truncated"],
                "blind_filtered": True,
                "task_truncated": pkg["task_truncated"],
            }
        pr["attempts"] = int(pr.get("attempts", 0)) + 1
        pr["batch"] = {
            "batch_id": batch_id,
            "attempt": pr["attempts"],
            "members": list(members),
            "host_pid": os.getpid(),
            "started_at": now_iso,
            "started_epoch": now_epoch,
            "timeout_seconds": timeout,
            # One absolute deadline for the whole batch; no member may start or run past it.
            "deadline_epoch": now_epoch + timeout,
            "slots": slots,
        }
        state["active_call"] = {
            "kind": BATCH_KIND,
            "invocation_id": batch_id,
            "participant": "parallel-round",
            "role": "participant",
            "mode": "read-only",
            "task": f"parallel round {pr['round']} ({','.join(members)})",
            "work_root": work_root(state),
            "started_at": now_iso,
            "started_epoch": now_epoch,
            "host_pid": os.getpid(),
            "pid": None,
        }
        _save_state(session_id, state)
        return {
            "batch_id": batch_id,
            "round": pr["round"],
            "members": list(members),
            "timeout": timeout,
            "deadline_monotonic": deadline_monotonic,
            "packages": packages,
            "models": models,
            "slots": {m: dict(s) for m, s in slots.items()},
            "work_root": work_root(state),
            "notes": notes,
        }


# ---------------------------------------------------------------------------
# Phase 2: concurrent execution outside the lock
# ---------------------------------------------------------------------------


def _owned_batch(state: dict[str, Any], batch_id: str) -> dict[str, Any]:
    ac = state.get("active_call")
    batch = (state.get("parallel_round") or {}).get("batch") or {}
    if not is_batch_call(ac) or ac.get("invocation_id") != batch_id or batch.get("batch_id") != batch_id:
        raise RuntimeError(f"INVOCATION_OWNERSHIP_LOST: batch {batch_id} was cleared or replaced")
    return batch


def _run_member(
    session_id: str, plan: dict[str, Any], member: str, cancel: threading.Event, spawned: dict[str, bool]
) -> dict[str, Any]:
    batch_id = plan["batch_id"]
    slot = plan["slots"][member]
    inv_id = slot["invocation_id"]
    model, effort = plan["models"][member]
    deadline = float(plan["deadline_monotonic"])

    def on_spawn(pid: int) -> None:
        spawned[member] = True
        with session_lock(session_id):
            st = _load_state(session_id)
            live = _owned_batch(st, batch_id)["slots"][member]
            live.update(pid=pid, state="launched")
            _save_state(session_id, st)
        # Runs before the runner writes the prompt to stdin: raising here kills the child unprompted.
        if cancel.is_set():
            raise RuntimeError("PARALLEL_ROUND_CANCELLED before the prompt was sent")
        if _monotonic() >= deadline:
            raise _DeadlineExceeded("PARALLEL_ROUND_DEADLINE passed before the prompt was sent")

    def on_event(activity: dict[str, Any]) -> None:
        try:
            with session_lock(session_id, timeout_sec=0.05):
                event = {**activity, "ts": utc_now(), "participant": member, "invocation_id": inv_id}
                append_live_event(session_id, event)
        except (OSError, TimeoutError):
            return

    started = _monotonic()
    remaining = deadline - started
    if remaining <= 0:
        return {
            "ok": False,
            "spawned": False,
            "error_type": "DEADLINE_EXCEEDED",
            "error_message": f"{member} could not start before the shared round deadline",
            "elapsed_seconds": 0.0,
            "native_session_id": slot["native_session_id"],
            "speech_act": None,
            "usage": None,
        }
    # Journal launch intent before spawning: a crash between spawn and PID registration is then
    # charged as an ambiguous launch instead of being refunded as never started.
    try:
        if cancel.is_set():
            raise RuntimeError("PARALLEL_ROUND_CANCELLED before launch")
        with session_lock(session_id):
            st = _load_state(session_id)
            _owned_batch(st, batch_id)["slots"][member]["state"] = "launching"
            _save_state(session_id, st)
    except Exception as exc:  # noqa: BLE001 - nothing was launched
        return {
            "ok": False,
            "spawned": False,
            "error_type": "CANCELLED" if cancel.is_set() else "RUNNER_EXCEPTION",
            "error_message": redact_secrets(f"{type(exc).__name__}: {exc}")[:1024],
            "elapsed_seconds": 0.0,
            "native_session_id": slot["native_session_id"],
            "speech_act": None,
            "usage": None,
        }
    try:
        return run_sub_cli(
            participant=member,
            repo_root=plan["work_root"],
            mode="read-only",
            prompt_text=plan["packages"][member]["prompt"],
            # Whole seconds for the runner contract; the absolute deadline caps the real wait.
            timeout_seconds=max(1, math.ceil(remaining)),
            deadline_monotonic=deadline,
            # POSIX: the provider CLI starts only after on_spawn durably registered the group PID.
            launch_gate=True,
            native_session_id=slot["native_session_id"],
            model=model,
            effort=effort,
            on_spawn=on_spawn,
            on_event=on_event,
            cancel_event=cancel,
        )
    except BaseException as exc:  # noqa: BLE001 - reported as a member failure, never lost
        return {
            "ok": False,
            "spawned": spawned.get(member, False),
            "error_type": (
                "CANCELLED" if cancel.is_set()
                else "DEADLINE_EXCEEDED" if isinstance(exc, _DeadlineExceeded)
                else "RUNNER_EXCEPTION"
            ),
            "error_message": redact_secrets(f"{type(exc).__name__}: {exc}")[:1024],
            "elapsed_seconds": round(max(0.0, _monotonic() - started), 3),
            "native_session_id": slot["native_session_id"],
            "speech_act": None,
            "usage": None,
        }


# ---------------------------------------------------------------------------
# Phase 3: deterministic commit
# ---------------------------------------------------------------------------


def _refund_slot(state: dict[str, Any], member: str) -> None:
    usage = state["usage"]
    usage["total_calls_attempted"] -= 1
    usage["discussion_calls_attempted"] -= 1
    usage["participants"][member]["attempts"] -= 1


def _charge_failure(state: dict[str, Any], slot: dict[str, Any], result: dict[str, Any]) -> None:
    record_call_usage(
        state,
        invocation_id=slot["invocation_id"],
        participant=slot["participant"],
        succeeded=False,
        elapsed_seconds=float(result.get("elapsed_seconds") or 0.0),
        prompt_bytes=int(slot.get("prompt_bytes", 0)),
        token_report=result.get("usage"),
        native_session_id=result.get("native_session_id") or slot.get("native_session_id"),
    )


def _suppress(state: dict[str, Any], pr: dict[str, Any], slot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    member = slot["participant"]
    spawned = result.get("spawned") is not False
    if spawned:
        _charge_failure(state, slot, result)
        # The native session holds a turn the transcript never received; start a fresh one.
        p_state = state["participants"][member]
        if result.get("native_session_id"):
            p_state["native_session_id"] = result["native_session_id"]
        p_state["needs_recovery"] = True
        slot["state"] = "suppressed"
    else:
        _refund_slot(state, member)
        slot["state"] = "refunded"
    if member not in pr["suppressed"]:
        pr["suppressed"].append(member)
    return {"participant": member, "ok": False, "suppressed": True, "invocation_id": slot["invocation_id"]}


def _fail(session_id: str, state: dict[str, Any], pr: dict[str, Any], slot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    member = slot["participant"]
    err_type = result.get("error_type") or "CLI_ERROR"
    err_msg = result.get("error_message") or "Unknown CLI error"
    spawned = result.get("spawned") is not False
    if spawned:
        _charge_failure(state, slot, result)
        slot["state"] = "failed"
    else:
        _refund_slot(state, member)
        slot["state"] = "refunded"
    pr["failed"][member] = err_type
    log_path = write_diagnostic_log(
        session_id,
        f"parallel-round-error-{member}",
        {
            "invocation_id": slot["invocation_id"],
            "participant": member,
            "round": pr["round"],
            "error_type": err_type,
            "error_message": err_msg,
            "spawned": spawned,
            "returncode": result.get("returncode"),
            "stderr": result.get("stderr_redacted", ""),
            "cursor_preserved": state["participants"][member]["cursor"],
        },
    )
    if err_type == "SESSION_NOT_FOUND":
        state["participants"][member]["needs_recovery"] = True
    elif err_type in _PAUSING_ERRORS and state["status"] == "active":
        state["status"] = "paused"
        state["halt_reason"] = f"{err_type} ({member}): {err_msg}"
        pause_clock(state)
    return {
        "participant": member,
        "ok": False,
        "invocation_id": slot["invocation_id"],
        "error_type": err_type,
        "error_message": err_msg,
        "spawned": spawned,
        "log_file": str(log_path),
    }


def _commit(session_id: str, state: dict[str, Any], pr: dict[str, Any], slot: dict[str, Any], result: dict[str, Any]) -> dict[str, Any]:
    eng = _engine()
    member = slot["participant"]
    speech_act = result["speech_act"]
    extracted_sid = result.get("native_session_id") or slot.get("native_session_id")
    try:
        eng._validate_target(state, speech_act.get("target"))
        if isinstance(speech_act.get("review"), dict):
            raise RuntimeError("REVIEW_ROLE_REQUIRED: review verdicts are accepted only from role=reviewer invocations")
        eng._validate_decision_and_review(state, member, speech_act["type"], None, speech_act.get("review"))
    except (ValueError, RuntimeError) as exc:
        policy = dict(result, ok=False, error_type="POLICY_VALIDATION_FAILED", error_message=str(exc))
        _mark_native_stale(state, member, extracted_sid)
        return _fail(session_id, state, pr, slot, policy)

    entry_payload: dict[str, Any] = {
        "invocation_id": slot["invocation_id"],
        "speaker": member,
        "role": "participant",
        "session_generation": slot["session_generation"],
        "type": speech_act["type"],
        "summary": redact_secrets(speech_act["summary"]),
        "content": redact_secrets(speech_act["content"]),
        "target": speech_act.get("target"),
        "reply_to": speech_act.get("reply_to"),
        "evidence": redact_secrets_deep(list(speech_act.get("evidence") or [])),
        "block_reason": redact_secrets(speech_act["block_reason"]) if speech_act.get("block_reason") else None,
        "unblock_condition": redact_secrets(speech_act["unblock_condition"]) if speech_act.get("unblock_condition") else None,
        "requested_action": redact_secrets(speech_act["requested_action"]) if speech_act.get("requested_action") else None,
        "knowledge_updates": redact_secrets_deep(list(speech_act.get("knowledge_updates") or [])),
        "review": None,
        "effects": True,
        "meta": {
            "native_session_id": extracted_sid,
            "elapsed_seconds": result.get("elapsed_seconds", 0.0),
            "prompt_bytes": slot["prompt_bytes"],
            "call_kind": slot["call_kind"],
            "blind_round": None,
            "parallel_round": pr["round"],
            "batch_id": (pr.get("batch") or {}).get("batch_id"),
            # Queue consumption (normal commit and crash replay) is bounded by what this reply saw.
            "visible_upper_seq": int(slot.get("visible_upper_seq", slot["upper_seq"])),
            "visible_seqs": list(slot.get("visible_seqs") or []),
            "token_report": result.get("usage"),
            "path_violations": [],
        },
    }
    committed = append_transcript_entry(session_id, entry_payload)
    state["last_seq"] = max(int(state.get("last_seq", 0)), int(committed["seq"]))
    _adopt_commit(state, pr, slot, committed, result.get("elapsed_seconds", 0.0), result.get("usage"))
    eng._apply_speech_act_effects(session_id, state, committed)
    return {
        "participant": member,
        "ok": True,
        "invocation_id": slot["invocation_id"],
        "seq": committed["seq"],
        "type": committed["type"],
        "entry": committed,
    }


def _adopt_commit(
    state: dict[str, Any], pr: dict[str, Any], slot: dict[str, Any], committed: dict[str, Any],
    elapsed: float, token_report: dict[str, Any] | None,
) -> None:
    member = slot["participant"]
    p_state = state["participants"][member]
    native_sid = (committed.get("meta") or {}).get("native_session_id")
    if native_sid:
        p_state["native_session_id"] = native_sid
        p_state["needs_recovery"] = False
    _engine()._apply_delivered_cursors(p_state, slot, int(committed["seq"]))
    # Remember what this native session has fully received, so later resumed rounds can answer
    # still-queued requests whose text the delta no longer repeats. Bound to the session id: a
    # replaced or recovered session starts from an empty set.
    if p_state.get("native_session_id") and isinstance(slot.get("visible_seqs"), list):
        p_state["parallel_delivered_refs"] = {
            "native_session_id": p_state["native_session_id"],
            "refs": sorted(int(s) for s in slot["visible_seqs"]),
        }
    record_call_usage(
        state,
        invocation_id=slot["invocation_id"],
        participant=member,
        succeeded=True,
        elapsed_seconds=float(elapsed or 0.0),
        prompt_bytes=int(slot.get("prompt_bytes", 0)),
        token_report=token_report,
        native_session_id=p_state.get("native_session_id"),
    )
    pr["submitted"][member] = int(committed["seq"])
    pr["failed"].pop(member, None)
    slot["state"] = "committed"


def _settle_round_status(state: dict[str, Any], pr: dict[str, Any], reason: str | None) -> None:
    if reason is not None:
        _close_round(pr, "closed", reason)
    elif all(m in pr["submitted"] for m in pr["members"] if m in active_participants(state)):
        _close_round(pr, "complete", None)
    else:
        pr["status"] = "open"


def _finalize(
    session_id: str, plan: dict[str, Any], results: dict[str, dict[str, Any]], cancelled: bool
) -> dict[str, Any]:
    batch_id = plan["batch_id"]
    with session_lock(session_id):
        state = _load_state(session_id)
        batch = _owned_batch(state, batch_id)
        pr = state["parallel_round"]
        transcript = read_transcript(session_id)
        reason: str | None = None
        if cancelled:
            reason = "cancelled"
        else:
            stale = _stale_entries(pr, transcript)
            if stale:
                reason = "user_input" if any(e.get("type") == "USER_INPUT" for e in stale) else "intervening_entry"
            elif state["status"] != "active" or state["phase"] != "discuss":
                reason = "session_not_active"

        members_out: list[dict[str, Any]] = []
        for member in plan["members"]:
            slot = batch["slots"][member]
            result = results.get(member) or {"ok": False, "spawned": slot.get("pid") is not None,
                                             "error_type": "CANCELLED", "error_message": "no result"}
            if reason is not None:
                if result.get("ok"):
                    members_out.append(_suppress(state, pr, slot, result))
                else:
                    members_out.append(_fail(session_id, state, pr, slot, result))
                    # Cancelled/suppressed mid-turn: the provider session may hold a partial turn.
                    if result.get("spawned") is not False:
                        _mark_native_stale(state, member, result.get("native_session_id") or slot.get("native_session_id"))
                continue
            if result.get("ok"):
                out = _commit(session_id, state, pr, slot, result)
                members_out.append(out)
                if out.get("ok") and out.get("type") == "BLOCK":
                    reason = "block"
            else:
                members_out.append(_fail(session_id, state, pr, slot, result))

        _settle_round_status(state, pr, reason)
        pr["batch"] = None
        state["active_call"] = None
        warnings = check_80pct_warnings(state)
        _save_state(session_id, state)
        missing = [m for m in pr["members"] if m not in pr["submitted"]]
        return {
            "ok": all(m.get("ok") for m in members_out),
            "round": pr["round"],
            "batch_id": batch_id,
            "round_status": pr["status"],
            "closed_reason": pr.get("closed_reason"),
            "members": members_out,
            "missing": missing,
            "retry_command": (
                f"roundtable step {session_id} --execute --parallel-round --retry-round"
                if pr["status"] == "open" and missing and state["status"] == "active" else None
            ),
            "status": state["status"],
            "halt_reason": state.get("halt_reason"),
            "warnings": warnings,
        }


def run_parallel_round(
    session_id: str,
    briefing: str | None = None,
    retry_round: bool = False,
    task: str = "",
) -> dict[str, Any]:
    """Run one parallel read-only discussion round (or retry its missing members)."""
    if os.environ.get("ROUNDTABLE_SUBCLI") == "1":
        raise RuntimeError("RECURSIVE_INVOCATION_FORBIDDEN: sub-CLIs may never invoke roundtable sub-CLIs")
    try:
        plan = _reserve(session_id, briefing, retry_round, task)
    except ParallelRoundRejected as exc:
        return {"ok": False, "rejected": True, "launched": False, "error_type": exc.code, "error_message": exc.detail}

    cancel = threading.Event()
    spawned: dict[str, bool] = {}
    results: dict[str, dict[str, Any]] = {}
    members = plan["members"]
    started = time.monotonic()
    executor: ThreadPoolExecutor | None = None
    futures: dict[str, Future[dict[str, Any]]] = {}
    with _LIVE_LOCK:
        _LIVE_BATCHES.add(plan["batch_id"])
    try:
        try:
            executor = ThreadPoolExecutor(max_workers=len(members), thread_name_prefix="rt-parallel-round")
            for member in members:
                futures[member] = executor.submit(_run_member, session_id, plan, member, cancel, spawned)
            for member in members:
                results[member] = futures[member].result()
        except BaseException:
            # Ctrl-C or another host failure: stop every child, join workers, settle charges, re-raise.
            cancel.set()
            if executor is not None:
                executor.shutdown(wait=True, cancel_futures=True)
            for member, future in futures.items():
                if member not in results:
                    try:
                        results[member] = future.result()
                    except BaseException:  # noqa: BLE001
                        results[member] = {"ok": False, "spawned": spawned.get(member, False),
                                           "error_type": "CANCELLED", "error_message": "cancelled"}
            _finalize(session_id, plan, results, cancelled=True)
            raise
        executor.shutdown(wait=True)
        outcome = _finalize(session_id, plan, results, cancelled=False)
    finally:
        with _LIVE_LOCK:
            _LIVE_BATCHES.discard(plan["batch_id"])
    outcome.update(
        launched=True,
        rejected=False,
        wall_seconds=round(time.monotonic() - started, 3),
        notes=plan["notes"],
        task_truncated={m: plan["packages"][m]["task_truncated"] for m in members},
    )
    return outcome


# ---------------------------------------------------------------------------
# Crash recovery (called by recover_session under the session lock)
# ---------------------------------------------------------------------------


def reconcile_batch(session_id: str, state: dict[str, Any], transcript: list[dict[str, Any]]) -> dict[str, Any]:
    """Settle an interrupted batch by invocation ID without relaunching or double charging."""
    ac = state["active_call"]
    pr = state.get("parallel_round") or {}
    batch = pr.get("batch") or {}
    if batch.get("batch_id") != ac.get("invocation_id"):
        state["active_call"] = None
        return {"in_progress": False, "actions": ["Cleared orphaned parallel-round reservation marker"]}
    host_pid = batch.get("host_pid")
    slots = batch.get("slots") or {}
    # POSIX children lead their own process group (pgid == registered pid): a dead launcher with
    # surviving descendants still counts as running. Windows relies on its kill-on-close Job Object.
    live = [p for p, s in slots.items() if is_pid_alive(s.get("pid")) or is_process_group_alive(s.get("pid"))]
    if not batch_needs_recovery(state):
        return {"in_progress": True, "message": f"Parallel round batch {batch['batch_id']} is still owned by live host pid={host_pid}"}
    if live:
        return {"in_progress": True, "message": f"Parallel round members still running: {', '.join(live)}"}

    by_inv = {e.get("invocation_id"): e for e in transcript if e.get("invocation_id")}
    notes: list[str] = []
    block_seen = False
    for member in batch.get("members") or list(slots):
        slot = slots[member]
        if slot.get("state") in _SETTLED_SLOT_STATES:
            continue
        committed = by_inv.get(slot["invocation_id"])
        if committed is not None:
            meta = committed.get("meta") or {}
            _adopt_commit(state, pr, slot, committed, float(meta.get("elapsed_seconds", 0.0)), meta.get("token_report"))
            block_seen = block_seen or committed.get("type") == "BLOCK"
            notes.append(f"{member}: reconciled committed #{committed['seq']}")
        elif slot.get("pid") is None and slot.get("state") == "reserved":
            # No launch intent was journaled, so no process can exist for this slot.
            _refund_slot(state, member)
            slot["state"] = "refunded"
            notes.append(f"{member}: never launched, refunded")
        else:
            elapsed = max(0.0, time.time() - float(batch.get("started_epoch", time.time())))
            _charge_failure(state, slot, {"elapsed_seconds": elapsed, "usage": None})
            _mark_native_stale(state, member, slot.get("native_session_id"))
            slot["state"] = "failed"
            pr.setdefault("failed", {})[member] = "INTERRUPTED"
            notes.append(
                f"{member}: interrupted before commit, charged"
                + (" (launch intent without registered PID)" if slot.get("pid") is None else "")
            )
    write_diagnostic_log(session_id, "interrupted-parallel-round", {"batch_id": batch["batch_id"], "notes": notes})
    _settle_round_status(state, pr, "block" if block_seen else None)
    pr["batch"] = None
    state["active_call"] = None
    return {
        "in_progress": False,
        "actions": [f"Reconciled interrupted parallel round {pr.get('round')} batch {batch['batch_id']}: " + "; ".join(notes)],
    }
