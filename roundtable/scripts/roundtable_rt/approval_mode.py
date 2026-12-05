"""Policy helpers for the user-owned Roundtable approval mode."""

from __future__ import annotations

import os
from typing import Any

from .constants import AUTO_AUTHORIZATION_SOURCE
from .platform_compat import MAX_WAIT_SECONDS
from .storage import current_decision_seq
from .usage import current_active_seconds


AUTO_LIMIT_CODES = {
    "max_total_calls": "MAX_TOTAL_CALLS_REACHED",
    "max_total_seconds": "MAX_TOTAL_TIME_REACHED",
    "max_discussion_calls": "MAX_DISCUSSION_CALLS_REACHED",
}


def require_approval_host() -> None:
    if os.environ.get("ROUNDTABLE_SUBCLI") == "1":
        raise RuntimeError("HOST_ONLY: only the interactive host can record or apply meeting authorization")


def approval_mode(state: dict[str, Any]) -> str:
    return (state.get("approval") or {}).get("mode", "manual")


def automatic_metadata(state: dict[str, Any]) -> dict[str, Any]:
    decision = state.get("decision") or {}
    setting = state["approval"]
    return {
        "authorization_source": AUTO_AUTHORIZATION_SOURCE,
        "approval_mode_source": setting["source"],
        "approval_mode_ref": setting.get("user_input_ref"),
        "decision_id": decision.get("decision_id"),
        "decision_recorded_seq": current_decision_seq(state),
        "allowed_paths": list(decision.get("allowed_paths") or []),
    }


def pending_auto_input(state: dict[str, Any], transcript: list[dict[str, Any]]) -> int | None:
    """Hold a decision until the host has addressed later user instructions."""
    decision_seq = current_decision_seq(state)
    if not decision_seq:
        return None
    approved_input = (state.get("implementation") or {}).get("impl_user_approval_ref") or 0
    mode_input = (state.get("approval") or {}).get("user_input_ref")
    pending: set[int] = set()
    for entry in transcript:
        seq = entry["seq"]
        if seq <= max(decision_seq, approved_input):
            continue
        if entry.get("type") == "USER_INPUT" and entry.get("speaker") == "user" and seq != mode_input:
            pending.add(seq)
        elif entry.get("role") in ("host", "moderator") and entry.get("type") in ("PROPOSE", "AGREE"):
            pending.discard(entry.get("reply_to"))
        elif entry.get("type") == "APPROVAL" and entry.get("role") == "system" and (entry.get("meta") or {}).get("approval_mode"):
            pending.discard(entry.get("reply_to"))
    return max(pending, default=None)


def automatic_limit_ceiling(name: str, initial: int) -> int:
    return min(2 * initial, MAX_WAIT_SECONDS) if name == "max_total_seconds" else 2 * initial


def automatic_limit_plan(
    state: dict[str, Any], now_ts: float,
) -> tuple[dict[str, int], str | None]:
    """Plan increases together so exhaustion of one cap cannot partially extend the others."""
    phase = state["phase"]
    if phase not in ("discuss", "decide", "implement", "review"):
        return {}, None
    prior_codes = {reason.strip().split(" ", 1)[0] for reason in (state.get("halt_reason") or "").split(";")}
    if state["status"] == "paused" and not prior_codes <= set(AUTO_LIMIT_CODES.values()):
        return {}, None
    usage = state["usage"]
    if phase == "discuss" and usage["no_progress_streak"] >= state["limits"]["max_no_progress"]:
        return {}, None
    used = {"max_total_calls": usage["total_calls_attempted"]}
    if state["limits"].get("max_total_seconds") is not None:
        used["max_total_seconds"] = current_active_seconds(state, now_ts)
    if phase == "discuss":
        used["max_discussion_calls"] = usage["discussion_calls_attempted"]
    initial_limits = state["approval"]["initial_limits"]
    changes: dict[str, int] = {}
    for name, amount in used.items():
        current = state["limits"][name]
        if amount < current:
            continue
        initial = initial_limits[name]
        if initial is None:
            return {}, f"AUTO_BUDGET_CEILING: {name} had no starting limit"
        ceiling = automatic_limit_ceiling(name, initial)
        if amount >= ceiling or current >= ceiling:
            return {}, f"AUTO_BUDGET_CEILING: {name} reached its automatic ceiling ({ceiling})"
        increment = (initial + 1) // 2
        # An elapsed timer can cross more than one increment between calls.
        next_limit = current + max(1, int((amount - current) // increment) + 1) * increment
        changes[name] = min(ceiling, next_limit)
    return changes, None
