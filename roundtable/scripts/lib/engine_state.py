"""Leaf session-state helpers shared by engine and its read-only submodules (depends only on storage)."""

from __future__ import annotations

from typing import Any

from .storage import atomic_write_json, read_json, state_path, utc_now


def _load_state(session_id: str) -> dict[str, Any]:
    sp = state_path(session_id)
    if not sp.exists():
        raise FileNotFoundError(f"Roundtable session not found: {session_id}")
    return read_json(sp)


def _save_state(session_id: str, state: dict[str, Any]) -> None:
    state["updated_at"] = utc_now()
    atomic_write_json(state_path(session_id), state)


def work_root(state: dict[str, Any]) -> str:
    """Return the active working tree root (isolated worktree when active, else original repo_root)."""
    if state.get("isolation", "inplace") == "worktree":
        wt = (state.get("implementation") or {}).get("worktree_path")
        if wt:
            return str(wt)
    return state["repo_root"]
