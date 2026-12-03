"""Leaf session-state helpers shared by engine and its read-only submodules (depends only on storage)."""

from __future__ import annotations

from typing import Any, Callable

from .constants import MAX_STATE_SCHEMA_VERSION, MIN_STATE_SCHEMA_VERSION
from .security import assert_safe_runtime_location
from .storage import (  # noqa: F401  (re-export pure review-cycle and migration helpers)
    CURRENT_STATE_SCHEMA_VERSION,
    STATE_MIGRATIONS,
    aggregate_review_cycle,
    atomic_write_json,
    current_cycle_records,
    current_decision_seq,
    cycle_expected_reviewers,
    cycle_key,
    decision_reviewers,
    has_review_for_current_decision,
    hidden_peer_review_seqs,
    latest_cycle_records_for_decision,
    load_and_migrate_state_dict,
    migrate_state_dict,
    normalize_reviewer_list,
    read_json,
    refresh_cycle_cache,
    review_cycle_is_current,
    session_dir,
    set_state_reviewers,
    state_path,
    state_reviewers,
    utc_now,
    validate_state_schema as _validate_state_schema_base,
)


def validate_state_schema(
    state: Any,
    *,
    session_id: str | None = None,
    min_version: int | None = None,
    max_version: int | None = None,
) -> int:
    return _validate_state_schema_base(
        state,
        session_id=session_id,
        min_version=MIN_STATE_SCHEMA_VERSION if min_version is None else min_version,
        max_version=MAX_STATE_SCHEMA_VERSION if max_version is None else max_version,
        known_migrations=set(STATE_MIGRATIONS),
    )


def migrate_state(
    state: dict[str, Any],
    *,
    target_version: int = MAX_STATE_SCHEMA_VERSION,
    migrations: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Apply pure vN -> vN+1 migrations up to ``target_version`` without mutating the input."""
    return migrate_state_dict(state, target_version=target_version, migrations=migrations)


def migrate_state_if_needed(
    session_id: str,
    state: dict[str, Any],
    *,
    target_version: int = MAX_STATE_SCHEMA_VERSION,
    migrations: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] | None = None,
) -> dict[str, Any]:
    """Upgrade an older session state under caller's session lock, writing a backup first."""
    migrated, changed = migrate_state(state, target_version=target_version, migrations=migrations)
    if not changed:
        return state
    old_ver = state.get("schema_version")
    backup = session_dir(session_id) / f"state.v{old_ver}.bak.json"
    if not backup.exists():
        atomic_write_json(backup, state)
    _save_state(session_id, migrated)
    return migrated


def _load_state(session_id: str) -> dict[str, Any]:
    """Load state and migrate older schemas in memory.

    Read-only callers never touch disk; the first locked ``_save_state`` persists the upgraded
    state and writes a one-time ``state.vN.bak.json`` backup of the older on-disk copy.
    """
    sp = state_path(session_id)
    if not sp.exists():
        raise FileNotFoundError(f"Roundtable session not found: {session_id}")
    state = read_json(sp)
    validate_state_schema(state, session_id=session_id)
    state = load_and_migrate_state_dict(state, session_id=session_id)
    # Discard redundant reviewer fields from previously saved states.
    state.pop("reviewer", None)
    for key in ("decision", "review"):
        section = state.get(key)
        if isinstance(section, dict):
            section.pop("reviewer", None)
    assert_safe_runtime_location(state.get("repo_root"))
    return state


def _backup_older_state_before_upgrade(session_id: str, new_version: Any) -> None:
    sp = state_path(session_id)
    if not sp.exists() or type(new_version) is not int:
        return
    try:
        on_disk = read_json(sp)
    except Exception:
        return
    old_ver = on_disk.get("schema_version") if isinstance(on_disk, dict) else None
    if type(old_ver) is int and old_ver < new_version:
        backup = session_dir(session_id) / f"state.v{old_ver}.bak.json"
        if not backup.exists():
            atomic_write_json(backup, on_disk)


def _save_state(session_id: str, state: dict[str, Any]) -> None:
    validate_state_schema(state, session_id=session_id)
    _backup_older_state_before_upgrade(session_id, state.get("schema_version"))
    state["updated_at"] = utc_now()
    atomic_write_json(state_path(session_id), state)


def work_root(state: dict[str, Any]) -> str:
    """Return the active working tree root (always the session's repo_root)."""
    return state["repo_root"]
