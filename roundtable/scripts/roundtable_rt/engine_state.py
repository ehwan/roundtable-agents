"""Leaf session-state helpers shared by engine and its read-only submodules (depends only on storage)."""

from __future__ import annotations

from typing import Any

from .security import assert_safe_runtime_location
from .storage import (  # noqa: F401  (re-export pure review-cycle helpers)
    aggregate_review_cycle,
    atomic_write_json,
    current_cycle_records,
    current_decision_seq,
    cycle_expected_reviewers,
    cycle_key,
    decision_reviewers,
    filter_supported_limits,
    has_review_for_current_decision,
    hidden_peer_review_seqs,
    latest_cycle_records_for_decision,
    normalize_reviewer_list,
    read_json,
    refresh_cycle_cache,
    review_cycle_is_current,
    session_dir,
    set_state_reviewers,
    state_path,
    state_reviewers,
    utc_now,
    validate_state_schema,
)


def _load_state(session_id: str) -> dict[str, Any]:
    """Load state after checking the runtime's schema version."""
    sp = state_path(session_id)
    if not sp.exists():
        raise FileNotFoundError(f"Roundtable session not found: {session_id}")
    state = read_json(sp)
    validate_state_schema(state, session_id=session_id)
    assert_safe_runtime_location(state.get("repo_root"))
    # Keep all fields during a call so write-turn integrity checks see unexpected changes.
    if not state.get("active_call") and isinstance(limits := state.get("limits"), dict):
        state["limits"] = filter_supported_limits(limits)
    return state


def _save_state(session_id: str, state: dict[str, Any]) -> None:
    validate_state_schema(state, session_id=session_id)
    state["updated_at"] = utc_now()
    atomic_write_json(state_path(session_id), state)


def work_root(state: dict[str, Any]) -> str:
    """Return the active working tree root (always the session's repo_root)."""
    return state["repo_root"]
