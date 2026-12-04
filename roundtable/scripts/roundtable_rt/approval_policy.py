"""Explicit per-session pre-approval policy (opt-in at init; manual remains the default).

The policy only makes a case *eligible*. The host still decides whether to use it and asks the
user through its native chooser when a case is risky, ambiguous, or ineligible. Host tool
permissions (Full Access, Auto, accept edits) and repository config never create a grant.
Every check here is pure over (state, transcript[, snapshot]); callers recheck under the session lock.
"""

from __future__ import annotations

import os
from typing import Any

from .constants import HOST_SPEAKER, MODERATOR_SPEAKER, active_participants
from .git_ops import is_allowed_paths_subset, is_working_tree_dirty, normalize_scope_rule
from .storage import current_decision_seq, implementation_decision_approved, state_reviewers
from .usage import check_preflight_budgets, current_active_seconds

AUTHORIZATION_SOURCE = "session_preapproval"
CONSENT_SOURCE = "init_flags"
EXTENDABLE_LIMITS = ("max_total_calls", "max_total_seconds")
LIMIT_HALT_CODES = {
    "max_total_calls": "MAX_TOTAL_CALLS_REACHED",
    "max_total_seconds": "MAX_TOTAL_TIME_REACHED",
}
# Halt reasons written by check_preflight_budgets. Any other pause (drift, auth, tamper, user pause,
# path violations, call errors) is outside the policy and needs explicit user confirmation.
_PREFLIGHT_HALT_CODES = (
    "MAX_TOTAL_CALLS_REACHED",
    "MAX_TOTAL_TIME_REACHED",
    "MAX_DISCUSSION_CALLS_REACHED",
    "DISCUSSION_STALLED",
    "TOKEN_BUDGET_REACHED",
    "TOKEN_BUDGET_UNMEASURED",
)
_GLOB_CHARS = frozenset("*?[]{}")
_CAP_FLAGS = {"max_total_calls": "--auto-max-total-calls", "max_total_seconds": "--auto-max-total-seconds"}


def build_approval_policy(
    policy: str | None,
    implement_paths: list[str] | None,
    max_total_calls: int | None,
    max_total_seconds: int | None,
    *,
    mode: str,
    limits: dict[str, Any],
) -> dict[str, Any] | None:
    """Validate init flags and return the policy record (None for the default manual policy)."""
    eff = policy or "manual"
    if eff not in ("manual", "auto"):
        raise ValueError(f"INVALID_APPROVAL_POLICY: {policy!r} (expected 'manual' or 'auto')")
    paths = list(implement_paths or [])
    caps = {"max_total_calls": max_total_calls, "max_total_seconds": max_total_seconds}
    has_grants = bool(paths) or any(v is not None for v in caps.values())
    if eff == "manual":
        if has_grants:
            raise ValueError(
                "APPROVAL_POLICY_FLAGS_REQUIRE_AUTO: --auto-implement-path/--auto-max-* require --approval-policy auto"
            )
        return None
    if not has_grants:
        raise ValueError(
            "EMPTY_APPROVAL_POLICY: --approval-policy auto needs at least one --auto-implement-path "
            "or --auto-max-total-calls/--auto-max-total-seconds grant"
        )
    norm_paths: list[str] = []
    for raw in paths:
        try:
            norm = normalize_scope_rule(raw)
        except ValueError as exc:
            raise ValueError(f"INVALID_AUTO_IMPLEMENT_PATH: {exc}") from None
        if norm in (".", "*") or any(ch in _GLOB_CHARS for ch in norm):
            raise ValueError(
                f"INVALID_AUTO_IMPLEMENT_PATH: {raw!r} is a wildcard or whole-repository rule; name concrete paths"
            )
        if norm not in norm_paths:
            norm_paths.append(norm)
    if norm_paths and mode != "full":
        raise ValueError(f"AUTO_IMPLEMENT_REQUIRES_FULL_MODE: session mode is {mode!r}")
    eff_caps: dict[str, int] = {}
    for name, cap in caps.items():
        if cap is None:
            continue
        if type(cap) is not int:
            raise ValueError(f"INVALID_AUTO_CAP: {_CAP_FLAGS[name]} must be an integer")
        start = int(limits[name])
        if cap <= start:
            raise ValueError(
                f"INVALID_AUTO_CAP: {_CAP_FLAGS[name]} ({cap}) must exceed the starting {name} ({start})"
            )
        eff_caps[name] = cap
    return {
        "mode": "auto",
        "implement_paths": norm_paths,
        "extension_caps": eff_caps,
        "consent_source": CONSENT_SOURCE,
    }


def describe_policy(policy: dict[str, Any]) -> str:
    lines = ["Approval Policy: auto (session pre-approval; host may still ask)"]
    if policy.get("implement_paths"):
        lines.append("- first implementation within: " + ", ".join(policy["implement_paths"]))
    for name, cap in (policy.get("extension_caps") or {}).items():
        lines.append(f"- extend exhausted {name} up to {cap}")
    return "\n".join(lines)


def active_policy(state: dict[str, Any]) -> dict[str, Any] | None:
    pol = state.get("approval_policy")
    if isinstance(pol, dict) and pol.get("mode") == "auto":
        return pol
    return None


def policy_summary(state: dict[str, Any]) -> dict[str, Any]:
    pol = active_policy(state)
    if not pol:
        return {"mode": "manual"}
    return {
        "mode": "auto",
        "implement_paths": list(pol.get("implement_paths") or []),
        "extension_caps": dict(pol.get("extension_caps") or {}),
        "consent_source": pol.get("consent_source"),
        "consent_ref": pol.get("consent_ref"),
    }


def require_host_process() -> None:
    if os.environ.get("ROUNDTABLE_SUBCLI") == "1":
        raise RuntimeError("PREAPPROVAL_HOST_ONLY: only the interactive host may use session pre-approval")


def _norm_set(paths: list[str]) -> set[str]:
    return {normalize_scope_rule(p) for p in paths}


def preapproved_write_hold(state: dict[str, Any], transcript: list[dict[str, Any]]) -> int | None:
    """Return the newest user input or directive that needs explicit re-approval."""
    impl = state.get("implementation") or {}
    if impl.get("impl_approval_source") != AUTHORIZATION_SOURCE or not implementation_decision_approved(state):
        return None

    approval_seq = impl.get("impl_approval_seq")
    if approval_seq is None:
        # Older sessions recorded the approval in the transcript only.
        dec_seq = current_decision_seq(state)
        approval_seq = next((
            entry["seq"] for entry in reversed(transcript)
            if entry.get("type") == "APPROVAL"
            and (entry.get("meta") or {}).get("authorization_source") == AUTHORIZATION_SOURCE
            and (entry.get("meta") or {}).get("decision_recorded_seq") == dec_seq
        ), dec_seq)

    latest = max((
        entry["seq"] for entry in transcript
        if entry.get("speaker") == "user" and entry.get("type") == "USER_INPUT"
    ), default=0)
    active = active_participants(state)
    for item in state.get("queue") or []:
        if item.get("kind") == "USER_DIRECTIVE" and (
            item.get("speaker") in active or item.get("speaker") in (MODERATOR_SPEAKER, HOST_SPEAKER)
        ):
            latest = max(latest, int(item.get("ref_seq") or 0))
    return latest if latest > approval_seq else None


def implementation_preapproval(
    state: dict[str, Any],
    transcript: list[dict[str, Any]],
    decision_ref: int | None = None,
) -> dict[str, Any]:
    """Eligibility of the first implementation under the session policy (checkout checked separately)."""
    from .engine_step import _awaiting_implementation_approval, _pending_user_directive, _unresolved_questions

    pol = active_policy(state)
    reasons: list[str] = []
    out: dict[str, Any] = {"action": "implement", "eligible": False, "reasons": reasons}
    if not pol or not pol.get("implement_paths"):
        reasons.append("NO_IMPLEMENT_GRANT: the session has no pre-approved implementation paths")
        return out
    policy_paths = list(pol["implement_paths"])
    out.update(policy_paths=policy_paths, consent_ref=pol.get("consent_ref"))
    if state.get("mode") != "full":
        reasons.append(f"MODE_NOT_FULL: session mode is {state.get('mode')!r}")
    if state.get("status") != "active":
        reasons.append(f"SESSION_NOT_ACTIVE: status is {state.get('status')!r}")
    if state.get("active_call"):
        reasons.append("CALL_IN_PROGRESS: a participant call or round is in flight")
    if state.get("phase") not in ("discuss", "decide"):
        reasons.append(f"PHASE_NOT_ELIGIBLE: phase is {state.get('phase')!r}")
    dec = state.get("decision")
    if not isinstance(dec, dict) or not dec.get("decision_id"):
        reasons.append("DECISION_REQUIRED: no recorded DECISION")
        return out
    dec_seq = current_decision_seq(state)
    out.update(decision_id=dec.get("decision_id"), decision_recorded_seq=dec_seq)
    if not dec_seq or (decision_ref is not None and decision_ref != dec_seq):
        reasons.append(f"STALE_DECISION_REF: #{decision_ref} is not the current DECISION #{dec_seq}")
    impl_state = state.get("implementation") or {}
    if impl_state.get("impl_approved_decision_id") is not None or impl_state.get("pre_impl_snapshot") is not None:
        reasons.append("NOT_FIRST_IMPLEMENTATION: pre-approval covers only the meeting's first implementation")
    impl = state.get("implementer")
    active_p = active_participants(state)
    if impl in active_p:
        if state["participants"][impl].get("needs_recovery"):
            reasons.append("IMPLEMENTER_NEEDS_RECOVERY: recover the implementer session first")
        reasons.extend(check_preflight_budgets(state, impl, "implement")["reasons"])
    usable_reviewers = [
        r for r in state_reviewers(state)
        if r in active_p and r != impl and not state["participants"][r].get("needs_recovery")
    ]
    if not usable_reviewers:
        reasons.append("NO_INDEPENDENT_REVIEWER: assign a healthy active reviewer other than the implementer")
    if any(not b.get("resolved") for b in (state.get("blocks") or [])):
        reasons.append("UNRESOLVED_BLOCK: resolve every BLOCK first")
    if _pending_user_directive(state, active_p) is not None or any(
        entry.get("speaker") == "user" and entry.get("type") == "USER_INPUT" and entry["seq"] > dec_seq
        for entry in transcript
    ):
        reasons.append("PENDING_USER_INPUT: consider the user input received after this DECISION")
    open_q = _unresolved_questions(state, transcript)
    if open_q:
        reasons.append("UNRESOLVED_QUESTION: " + ", ".join(f"#{s}" for s in open_q))
    if not reasons and not _awaiting_implementation_approval(state):
        reasons.append("NOT_AWAITING_APPROVAL: implementer, reviewer, budget, or rework gates are not satisfied")
    dec_paths = list(dec.get("allowed_paths") or [])
    out["decision_paths"] = dec_paths
    if not dec_paths:
        reasons.append("DECISION_PATHS_EMPTY: an unrestricted DECISION needs explicit user approval")
    else:
        try:
            widened = is_allowed_paths_subset(dec_paths, policy_paths)
            effective = _norm_set(list(impl_state.get("allowed_paths") or []))
            dec_norm = _norm_set(dec_paths)
        except ValueError as exc:
            reasons.append(f"INVALID_DECISION_PATHS: {exc}")
        else:
            if widened:
                reasons.append("PATHS_OUTSIDE_GRANT: " + ", ".join(widened))
            if effective != dec_norm:
                reasons.append("EFFECTIVE_PATHS_MISMATCH: enforced allowed_paths differ from the current DECISION")
    out["eligible"] = not reasons
    return out


def checkout_preapproval_reasons(state: dict[str, Any], snapshot: dict[str, Any]) -> list[str]:
    """Checkout must be a clean Git tree identical to the init baseline."""
    if not snapshot.get("is_git"):
        return ["CHECKOUT_NOT_GIT: pre-approval needs a Git checkout"]
    reasons: list[str] = []
    if is_working_tree_dirty(snapshot):
        reasons.append("DIRTY_WORKING_TREE: pre-approval needs a clean checkout")
    init_snapshot_id = (active_policy(state) or {}).get("init_snapshot_id")
    if not init_snapshot_id or snapshot.get("snapshot_id") != init_snapshot_id:
        reasons.append("CHECKOUT_CHANGED_SINCE_INIT: the checkout differs from the init baseline")
    return reasons


def budget_used(state: dict[str, Any], limit_name: str, now_ts: float | None = None) -> int | float:
    if limit_name == "max_total_calls":
        return int((state.get("usage") or {}).get("total_calls_attempted", 0))
    return current_active_seconds(state, now_ts)


def _halt_parts(halt_reason: Any) -> list[str]:
    if not halt_reason:
        return []
    return [p.strip() for p in str(halt_reason).split(";") if p.strip()]


def _halt_code(reason: str) -> str:
    return reason.partition(" (")[0]


def extension_preapproval(
    state: dict[str, Any],
    limit_name: str,
    new_value: int | None = None,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Eligibility of extending an exhausted total time/call budget within the selected cap."""
    pol = active_policy(state)
    reasons: list[str] = []
    out: dict[str, Any] = {"action": "extend", "limit": limit_name, "eligible": False, "reasons": reasons}
    if limit_name not in EXTENDABLE_LIMITS:
        reasons.append(f"LIMIT_NOT_EXTENDABLE: only {', '.join(EXTENDABLE_LIMITS)} can use pre-approval")
        return out
    cap = ((pol or {}).get("extension_caps") or {}).get(limit_name)
    if cap is None:
        reasons.append(f"NO_EXTENSION_GRANT: the session has no pre-approved cap for {limit_name}")
        return out
    current = int(state["limits"][limit_name])
    used = budget_used(state, limit_name, now_ts)
    out.update(cap=int(cap), current_limit=current, used=used, consent_ref=pol.get("consent_ref"))
    if used < current:
        reasons.append(f"BUDGET_NOT_EXHAUSTED: {limit_name} used {used:g} of {current}")
    status = state.get("status")
    if status not in ("active", "paused"):
        reasons.append(f"SESSION_NOT_OPEN: status is {status!r}")
    if state.get("phase") not in ("discuss", "decide", "implement", "review"):
        reasons.append("PHASE_NOT_ELIGIBLE: resume a manually paused meeting explicitly")
    if state.get("active_call"):
        reasons.append("CALL_IN_PROGRESS: a participant call or round is in flight")
    if any(not b.get("resolved") for b in (state.get("blocks") or [])):
        reasons.append("UNRESOLVED_BLOCK: resolve every BLOCK first")
    if status == "paused":
        parts = _halt_parts(state.get("halt_reason"))
        other = [p for p in parts if _halt_code(p) not in _PREFLIGHT_HALT_CODES]
        if not parts or other:
            reasons.append(
                "PAUSED_FOR_OTHER_REASON: " + ("; ".join(other) if other else "paused without a budget halt")
            )
    if used >= cap:
        reasons.append(f"CAP_REACHED: {limit_name} used {used:g} already reaches the selected cap {cap}")
    if new_value is not None and not (used < int(new_value) <= int(cap)):
        reasons.append(
            f"OUT_OF_BOUNDS: {limit_name} must satisfy used ({used:g}) < value ({new_value}) <= cap ({cap})"
        )
    out["eligible"] = not reasons
    return out


def apply_extension_status(state: dict[str, Any], limit_name: str, now_ts: float | None = None) -> bool:
    """After raising a limit, drop only its own halt code; resume only if nothing else holds the session.

    Returns True when the caller should resume the session.
    """
    if state.get("status") != "paused":
        return False
    code = LIMIT_HALT_CODES[limit_name]
    remaining = [p for p in _halt_parts(state.get("halt_reason")) if _halt_code(p) != code]
    for other, other_code in LIMIT_HALT_CODES.items():
        if other == limit_name or any(_halt_code(p) == other_code for p in remaining):
            continue
        used = budget_used(state, other, now_ts)
        if used >= int(state["limits"][other]):
            remaining.append(f"{other_code} ({used:g}/{state['limits'][other]})")
    if remaining:
        state["halt_reason"] = "; ".join(remaining)
        return False
    return True


def _explain(res: dict[str, Any]) -> str:
    if res["eligible"]:
        ref = res.get("consent_ref")
        return (
            f"Eligible under the session pre-approval granted at init (#{ref}). The host still judges whether "
            "this matches the user's intent and asks through the native chooser if it is risky or ambiguous."
        )
    return "Needs explicit user confirmation through the native chooser: " + "; ".join(res["reasons"])


def approval_candidates(
    session_id: str,
    state: dict[str, Any],
    transcript: list[dict[str, Any]],
    now_ts: float | None = None,
) -> list[dict[str, Any]]:
    """Read-only candidates for step/status. Never mutates state."""
    pol = active_policy(state)
    if not pol or state.get("status") in ("completed", "aborted"):
        return []
    out: list[dict[str, Any]] = []
    dec = state.get("decision")
    if (
        pol.get("implement_paths")
        and isinstance(dec, dict)
        and dec.get("decision_id")
        and state.get("phase") in ("discuss", "decide")
        and not implementation_decision_approved(state)
    ):
        res = implementation_preapproval(state, transcript)
        res["explanation"] = _explain(res)
        res["deferred_checks"] = ["clean checkout identical to the init baseline (verified on execution)"]
        res["suggested_command"] = (
            f"roundtable phase {session_id} implement --use-preapproval "
            f"--decision-ref {res['decision_recorded_seq']} --reason '<WHY_THE_PLAN_MATCHES_USER_INTENT>'"
            if res["eligible"] else None
        )
        out.append(res)
    for name in EXTENDABLE_LIMITS:
        if name not in (pol.get("extension_caps") or {}):
            continue
        if budget_used(state, name, now_ts) < int(state["limits"][name]):
            continue
        res = extension_preapproval(state, name, now_ts=now_ts)
        res["explanation"] = _explain(res)
        res["suggested_command"] = (
            f"roundtable override-limit {session_id} --limit {name} --value <NEW_LIMIT> "
            "--use-preapproval --reason '<WHY_MORE_BUDGET_IS_NEEDED>'"
            if res["eligible"] else None
        )
        out.append(res)
    return out
