"""Leaf session-state helpers shared by engine and its read-only submodules (depends only on storage)."""

from __future__ import annotations

import copy
from typing import Any, Callable

from .constants import MAX_STATE_SCHEMA_VERSION, MIN_STATE_SCHEMA_VERSION
from .security import assert_safe_runtime_location
from .storage import (
    atomic_write_json,
    read_json,
    session_dir,
    state_path,
    utc_now,
    validate_state_schema as _validate_state_schema_base,
)

# Pure state migration registry keyed by source schema_version -> function returning (v+1) state dict.
STATE_MIGRATIONS: dict[int, Callable[[dict[str, Any]], dict[str, Any]]] = {}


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
    registry = STATE_MIGRATIONS if migrations is None else migrations
    version = validate_state_schema(state, max_version=target_version)
    if version == target_version:
        return state, False
    current = copy.deepcopy(state)
    while version < target_version:
        step = registry.get(version)
        if step is None:
            raise ValueError(
                f"UNSUPPORTED_STATE_SCHEMA: no migration step from schema_version={version} "
                f"to {version + 1}"
            )
        current = step(current)
        next_version = current.get("schema_version")
        if next_version != version + 1:
            raise ValueError(
                f"INVALID_MIGRATION: step for v{version} produced schema_version={next_version!r}"
            )
        version = next_version
    return current, True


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
    sp = state_path(session_id)
    if not sp.exists():
        raise FileNotFoundError(f"Roundtable session not found: {session_id}")
    state = read_json(sp)
    validate_state_schema(state, session_id=session_id)
    assert_safe_runtime_location(state.get("repo_root"))
    return state


def _save_state(session_id: str, state: dict[str, Any]) -> None:
    validate_state_schema(state, session_id=session_id)
    state["updated_at"] = utc_now()
    atomic_write_json(state_path(session_id), state)


def work_root(state: dict[str, Any]) -> str:
    """Return the active working tree root (isolated worktree when active, else original repo_root)."""
    if state.get("isolation", "inplace") == "worktree":
        wt = (state.get("implementation") or {}).get("worktree_path")
        if wt:
            return str(wt)
    return state["repo_root"]
