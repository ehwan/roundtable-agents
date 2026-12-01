"""Core roundtable meeting state machine, turn scheduler, invocation, and recovery engine."""

from __future__ import annotations

import hashlib
import json
import os
import shlex
import shutil
import signal
import stat
import subprocess
import time
import unicodedata
import uuid
from contextlib import ExitStack
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .cli_runner import _kill_process_group, run_sub_cli
from .config import (
    resolve_effective_config,
    scoped_repo_root,
    validate_configured_state_root,
    validate_effort_level,
    validate_model_name,
    validate_recipe_name,
)
from .constants import (
    AGY_SUBCLI_ERROR,
    ALL_TRANSCRIPT_TYPES,
    CLOSING_WRAP_UP_RATIO,
    DEFAULT_HOST,
    DEFAULT_LIMITS,
    ISOLATION_MODES,
    LANGUAGES,
    MODES,
    PHASES,
    PROFILE_PRESETS,
    PROFILES,
    RECIPE_DEFINITIONS,
    REVIEW_VERDICTS,
    ROLES,
    SEVERITIES,
    SPEECH_ACT_TYPES,
    SUB_CLIS,
    active_participants,
    redact_secrets,
    redact_secrets_deep,
    require_participant,
    resolve_participants,
    session_host,
    session_participants,
)
from .git_ops import (
    apply_worktree_patch,
    capture_git_snapshot,
    check_allowed_paths,
    check_patch_apply_state,
    compute_meeting_diff,
    compute_ref_diff,
    create_isolated_worktree,
    detect_drift,
    export_worktree_patch,
    git_path_is_tracked,
    is_allowed_paths_subset,
    is_git_repo,
    remove_isolated_worktree,
    resolve_git_ref,
    resolve_repo_root,
    save_pre_impl_file_copies,
    validate_allowed_paths,
)
from .prompts import build_participant_prompt
from .storage import (
    acquire_worktree_write_lock,
    append_live_event,
    append_transcript_entry,
    atomic_write_json,
    atomic_write_text,
    baseline_path,
    dual_worktree_write_locks,
    ensure_private_dir,
    get_state_root,
    inspect_worktree_lock,
    is_pid_alive,
    read_json,
    read_transcript,
    release_worktree_write_lock,
    repair_transcript_tail,
    session_dir,
    session_lock,
    state_path,
    transcript_path,
    unix_now,
    update_worktree_lock_pid,
    utc_now,
    write_diagnostic_log,
)
from .usage import (
    build_readonly_status,
    check_80pct_warnings,
    check_preflight_budgets,
    current_active_seconds,
    get_participant_total_tokens,
    init_usage_state,
    pause_clock,
    record_call_usage,
    resume_clock,
)


PRE_LAUNCH_REMEDIATION_HINT = (
    "The CLI never started. Check the CLI installation, PATH, and sandbox permissions, "
    "then resume the meeting and retry."
)


def _generate_session_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"RT-{ts}-{uuid.uuid4().hex[:4]}"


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


def _validate_target(state: dict[str, Any], target: str | None) -> None:
    if target is not None and target not in ("moderator", "user"):
        require_participant(target, session_participants(state), "target")


def _validate_sub_cli(state: dict[str, Any], participant: str, action: str, *, active: bool = True) -> None:
    if participant == session_host(state):
        raise ValueError(f"CANNOT_{action.upper()}_HOST: {participant} is the interactive host")
    if participant == DEFAULT_HOST:
        raise ValueError(AGY_SUBCLI_ERROR)
    participants = active_participants(state) if active else session_participants(state)
    require_participant(participant, participants, "sub-CLI")


def _render_knowledge_md(session_id: str, state: dict[str, Any]) -> None:
    """Render knowledge.md idempotently from state['knowledge_entries']."""
    entries = state.get("knowledge_entries") or []
    if not entries:
        return
    kpath = session_dir(session_id) / "knowledge.md"
    lines = [f"# Session Knowledge ({session_id})", ""]
    for item in entries:
        lines.append(f"- [K#{item['k_seq']} | {item.get('source', 'host')}] {item['text']}")
    atomic_write_text(kpath, "\n".join(lines) + "\n")


def _add_knowledge_entries(
    state: dict[str, Any],
    session_id: str,
    items: list[str],
    source: str,
) -> list[dict[str, Any]]:
    """Idempotently add structured knowledge entries to state and render knowledge.md."""
    clean = [redact_secrets(x.strip()) for x in items if isinstance(x, str) and x.strip()]
    if not clean:
        return []
    entries = state.setdefault("knowledge_entries", [])
    existing_keys = {(e.get("source"), e.get("text")) for e in entries}
    next_k = max((int(e.get("k_seq", 0)) for e in entries), default=0) + 1
    added: list[dict[str, Any]] = []
    for text in clean:
        if (source, text) in existing_keys:
            continue
        rec = {"k_seq": next_k, "source": source, "text": text, "ts": utc_now()}
        entries.append(rec)
        existing_keys.add((source, text))
        added.append(rec)
        next_k += 1
    if added or not (session_dir(session_id) / "knowledge.md").exists():
        _render_knowledge_md(session_id, state)
    return added


def _write_decision_md(session_id: str, dec: dict[str, Any], seq: int) -> None:
    dpath = session_dir(session_id) / "decision.md"
    lines = [
        f"# Decision {dec['decision_id']} (Transcript #{seq})",
        "",
        f"- **Chosen Option**: {dec['chosen_option']}",
        f"- **Scope**: {dec['scope']}",
        f"- **Implementer**: {dec.get('implementer') or 'unassigned'}",
        f"- **Reviewer**: {dec.get('reviewer') or 'unassigned'}",
        f"- **Allowed Paths**: {', '.join(dec.get('allowed_paths') or []) or '(not restricted)'}",
        "",
        "## Rationale",
        dec["rationale"],
        "",
        "## Residual Risks",
        *([f"- {r}" for r in dec.get("residual_risks") or []] or ["- None noted"]),
        "",
        "## Recorded Dissents",
        *([f"- {d}" for d in dec.get("dissents") or []] or ["- None"]),
        "",
        "## Acceptance Criteria",
        *([f"- {c}" for c in dec.get("acceptance_criteria") or []] or ["- Refer to meeting agenda"]),
        "",
    ]
    atomic_write_text(dpath, "\n".join(lines))


def _render_review_md(session_id: str, state: dict[str, Any]) -> None:
    """Render review.md idempotently from state['review']['history']."""
    history = (state.get("review") or {}).get("history") or []
    if not history:
        return
    rpath = session_dir(session_id) / "review.md"
    blocks = [f"# Independent Reviews ({session_id})", ""]
    for rec in history:
        findings = rec.get("findings") or []
        f_lines = [
            f"  - [{f.get('severity')}] `{f.get('location')}`: {f.get('issue')} (suggestion: {f.get('suggestion')})"
            for f in findings
        ] or ["  - None"]
        unv = rec.get("unverified_scope") or []
        blocks.append(
            "\n".join(
                [
                    f"## Review #{rec['seq']} ({rec['ts']})",
                    f"- **Reviewer**: {rec['reviewer']}",
                    f"- **Snapshot ID**: `{rec['snapshot_id']}`",
                    f"- **Verdict**: `{rec['verdict']}` (severity: `{rec['severity']}`)",
                    f"- **Summary**: {rec['summary']}",
                    "- **Findings**:",
                    *f_lines,
                    f"- **Unverified Scope**: {', '.join(unv) if unv else 'None'}",
                    "",
                ]
            )
        )
    atomic_write_text(rpath, "\n".join(blocks) + "\n")


def _approval_attribution(state: dict[str, Any], approval_ref: int | None) -> tuple[str, str, dict[str, Any]]:
    """Attribute an approval entry honestly: speaker='user' only when backed by a verified USER_INPUT ref."""
    if approval_ref is not None:
        return "user", "user", {"attested_by": "user_input_ref", "approval_ref": approval_ref}
    return session_host(state), "host", {"attested_by": "host_flag"}


def _validate_approval_ref(
    session_id: str,
    approval_ref: int | None,
    min_seq: int = 2,
) -> dict[str, Any] | None:
    """When --approval-ref is provided, verify it references a USER_INPUT entry >= min_seq (never seed #1)."""
    if approval_ref is None:
        return None
    eff_min = max(2, int(min_seq))
    transcript = read_transcript(session_id)
    for entry in transcript:
        if int(entry.get("seq", 0)) == int(approval_ref):
            if entry.get("type") != "USER_INPUT":
                raise RuntimeError(
                    f"INVALID_APPROVAL_REF: #{approval_ref} is {entry.get('type')!r}, expected USER_INPUT"
                )
            if int(entry["seq"]) < eff_min:
                raise RuntimeError(
                    f"STALE_APPROVAL_REF: #{approval_ref} predates required sequence #{eff_min}"
                )
            return entry
    raise RuntimeError(f"INVALID_APPROVAL_REF: transcript entry #{approval_ref} not found")


def _write_implementation_report_md(session_id: str, state: dict[str, Any], diff_info: dict[str, Any]) -> None:
    ipath = session_dir(session_id) / "implementation-report.md"
    impl = state.get("implementation") or {}
    last_test = impl.get("last_test") or {}
    lines = [
        f"# Implementation Report ({session_id})",
        "",
        f"- **Decision ID**: {(state.get('decision') or {}).get('decision_id') or '-'}",
        f"- **Implementer**: {state.get('implementer') or '-'}",
        f"- **Baseline Snapshot**: `{diff_info.get('baseline_snapshot_id')}`",
        f"- **Current Snapshot**: `{diff_info.get('current_snapshot_id')}`",
        f"- **Meeting Changed Files**: {', '.join(diff_info.get('meeting_changed_files') or []) or '(none)'}",
        f"- **Overlapping User Baseline Files**: {', '.join(diff_info.get('overlapping_with_user_baseline') or []) or '(none)'}",
        f"- **New Untracked Files**: {', '.join(diff_info.get('new_untracked_files') or []) or '(none)'}",
        f"- **Test Command**: `{last_test.get('command') or '(not run)'}`",
        f"- **Test Status**: `{last_test.get('status') or 'not_run'}` (snapshot `{last_test.get('snapshot_id') or '-'}`)",
        "",
        "## Meeting Diff",
        "```diff",
        diff_info.get("diff_text") or "(no diff)",
        "```",
        "",
    ]
    atomic_write_text(ipath, "\n".join(lines))


def _enqueue_item(state: dict[str, Any], item: dict[str, Any]) -> None:
    queue = state.setdefault("queue", [])
    dedup_key = (item.get("speaker"), item.get("kind"), item.get("ref_seq"))
    for ex in queue:
        if (ex.get("speaker"), ex.get("kind"), ex.get("ref_seq")) == dedup_key:
            return
    queue.append(item)
    queue.sort(key=lambda x: (int(x.get("priority", 99)), int(x.get("ref_seq", 0))))


def _pop_queue_for_speaker(state: dict[str, Any], speaker: str) -> None:
    queue = state.get("queue") or []
    for idx, item in enumerate(queue):
        if item.get("speaker") == speaker:
            queue.pop(idx)
            break


def init_session(
    repo: str,
    title: str,
    agenda: str,
    scope: str = "",
    acceptance_criteria: list[str] | None = None,
    mode: str | None = None,
    moderator: str | None = None,
    agy_conversation_id: str | None = None,
    excerpt: str | None = None,
    custom_id: str | None = None,
    limits_override: dict[str, int] | None = None,
    token_budgets: dict[str, dict[str, Any]] | None = None,
    isolation: str | None = None,
    profile: str | None = None,
    recipe: str | None = None,
    language: str | None = None,
    participant_models: dict[str, str] | None = None,
    participant_efforts: dict[str, str] | None = None,
    reviewer: str | None = None,
    review_base: str | None = None,
    *,
    host: str | None = None,
    participants: str | None = None,
    host_conversation_id: str | None = None,
    trust_repo_config: bool = False,
    use_repo_config: bool = True,
) -> dict[str, Any]:
    repo_root = resolve_repo_root(repo)
    project_storage = validate_configured_state_root(repo_root)

    # Validate explicit CLI overrides up front for clear errors
    cli_overrides: dict[str, Any] = {}
    if host is not None:
        cli_overrides["defaults.host"] = host
    if participants is not None:
        cli_overrides["defaults.participants"] = [part.strip() for part in participants.split(",")]
    if moderator is not None:
        cli_overrides["defaults.moderator"] = moderator
    if mode is not None:
        cli_overrides["defaults.mode"] = mode
    if isolation is not None:
        cli_overrides["defaults.isolation"] = isolation
    if profile is not None:
        cli_overrides["defaults.profile"] = profile
    if language is not None:
        cli_overrides["defaults.language"] = language
    if review_base is not None:
        cli_overrides["defaults.review_base"] = review_base
    for cli_name, model_val in (participant_models or {}).items():
        validate_model_name(cli_name, model_val)
        cli_overrides[f"models.{cli_name}"] = model_val
    for cli_name, effort_val in (participant_efforts or {}).items():
        validate_effort_level(cli_name, effort_val)
        cli_overrides[f"effort.{cli_name}"] = effort_val
    for lim_k, lim_v in (limits_override or {}).items():
        if lim_k not in DEFAULT_LIMITS:
            raise ValueError(f"Unknown limit key: {lim_k}")
        if int(lim_v) < 1:
            raise ValueError(f"Limit {lim_k} must be >= 1")
        cli_overrides[f"limits.{lim_k}"] = int(lim_v)

    validated_recipe = validate_recipe_name(recipe)
    resolved_cfg = resolve_effective_config(
        repo_root=repo_root,
        cli_overrides=cli_overrides,
        recipe=validated_recipe,
        trust_repo_config=trust_repo_config,
        use_repo_config=use_repo_config,
    )
    cfg_vals = resolved_cfg["values"]

    eff_host = str(cfg_vals["defaults.host"])
    cfg_parts = cfg_vals["defaults.participants"]
    eff_parts_str = ",".join(cfg_parts) if cfg_parts is not None else None
    configured = resolve_participants(eff_host, eff_parts_str)

    eff_moderator = cfg_vals["defaults.moderator"]
    eff_moderator = eff_host if eff_moderator is None else str(eff_moderator)
    require_participant(eff_moderator, configured, "moderator")
    if reviewer is not None:
        require_participant(reviewer, configured, "reviewer")

    # Merge token budgets: config defaults for configured sub-CLIs + explicit CLI overrides
    merged_token_budgets: dict[str, dict[str, Any]] = {}
    for p_name, tb in resolved_cfg["token_budgets"].items():
        if p_name in configured and p_name != eff_host:
            merged_token_budgets[p_name] = dict(tb)
    for participant_name, tb in (token_budgets or {}).items():
        if participant_name == eff_host:
            raise ValueError(f"UNMEASURED_HOST_BUDGET: Roundtable cannot measure {eff_host} host tokens")
        require_participant(participant_name, configured, "token budget")
        merged_token_budgets[participant_name] = dict(tb)

    conversation_id = host_conversation_id or agy_conversation_id
    eff_mode = str(cfg_vals["defaults.mode"])
    eff_profile = str(cfg_vals["defaults.profile"])
    eff_language = str(cfg_vals["defaults.language"])
    eff_isolation_cfg = cfg_vals["defaults.isolation"]
    eff_review_base_cfg = cfg_vals["defaults.review_base"]

    if eff_mode not in MODES:
        raise ValueError(f"Invalid mode: {eff_mode}. Must be one of {MODES}")
    if eff_profile not in PROFILES:
        raise ValueError(f"Invalid profile: {eff_profile}. Must be one of {PROFILES}")
    if eff_language not in LANGUAGES:
        raise ValueError(f"Invalid language: {eff_language}. Must be one of {LANGUAGES}")

    git_available = is_git_repo(repo_root)
    if eff_isolation_cfg is None:
        eff_isolation = "worktree" if (eff_mode == "full" and git_available) else "inplace"
    else:
        if eff_isolation_cfg not in ISOLATION_MODES:
            raise ValueError(f"Invalid isolation: {eff_isolation_cfg}. Must be one of {ISOLATION_MODES}")
        if eff_isolation_cfg == "worktree" and not git_available:
            raise ValueError("WORKTREE_REQUIRES_GIT: --isolation worktree requires a Git repository")
        eff_isolation = str(eff_isolation_cfg)

    if project_storage and eff_mode == "full" and eff_isolation == "inplace":
        raise ValueError("PROJECT_STATE_REQUIRES_WORKTREE: use worktree isolation or an external state directory")

    # Standalone review base pinning
    eff_review_base: str | None = eff_review_base_cfg
    review_base_commit: str | None = None
    if eff_mode == "review":
        eff_review_base = eff_review_base_cfg or ("HEAD" if git_available else "dirty")
        if eff_review_base != "dirty" and git_available:
            review_base_commit = resolve_git_ref(repo_root, eff_review_base)
    elif eff_review_base_cfg and eff_review_base_cfg != "dirty" and git_available:
        review_base_commit = resolve_git_ref(repo_root, eff_review_base_cfg)

    sid = custom_id or _generate_session_id()
    with scoped_repo_root(repo_root):
        sdir = session_dir(sid)
        if sdir.exists():
            raise FileExistsError(f"Session already exists: {sid}")

        if project_storage:
            validate_configured_state_root(repo_root, initialize=True)
        ensure_private_dir(sdir)
        baseline = capture_git_snapshot(repo_root)
        atomic_write_json(baseline_path(sid), baseline)

        preset = PROFILE_PRESETS[eff_profile]
        limits = dict(resolved_cfg["effective_limits"])
        eff_models = dict(resolved_cfg["participant_models"])
        eff_efforts = dict(resolved_cfg["participant_efforts"])

        initial_phase = "review" if eff_mode == "review" else "discuss"
        now_iso = utc_now()
        usage = init_usage_state(eff_host, configured)
        usage["clock_running_since"] = unix_now()

        config_snapshot = {
            "files": resolved_cfg["files"],
            "sources": resolved_cfg["sources"],
            "limit_sources": resolved_cfg["limit_sources"],
            "repo_applied": resolved_cfg["repo_applied"],
            "repo_skipped": resolved_cfg["repo_skipped"],
            "auto_export_to_repo": bool(cfg_vals["export.auto_to_repo"]),
            "export_dir": cfg_vals["export.dir"],
            "test_timeout": int(cfg_vals["defaults.test_timeout"]),
        }

        state: dict[str, Any] = {
            "schema_version": 2,
            "id": sid,
            "title": title,
            "agenda": agenda,
            "scope": scope,
            "acceptance_criteria": list(acceptance_criteria or []),
            "mode": eff_mode,
            "isolation": eff_isolation,
            "profile": eff_profile,
            "recipe": validated_recipe,
            "recipe_guidance": RECIPE_DEFINITIONS[validated_recipe]["guidance"] if validated_recipe else None,
            "exploration_guidance": preset["exploration_guidance"],
            "language": eff_language,
            "participant_models": eff_models,
            "participant_efforts": eff_efforts,
            "config_snapshot": config_snapshot,
            "review_base": eff_review_base,
            "review_base_commit": review_base_commit,
            "repo_root": repo_root,
            "host": eff_host,
            "configured_participants": list(configured),
            "host_conversation_id": conversation_id,
            **({"agy_conversation_id": conversation_id} if eff_host == DEFAULT_HOST else {}),
            "phase": initial_phase,
            "status": "active",
            "halt_reason": None,
            "moderator": eff_moderator,
            "implementer": None,
            "reviewer": reviewer,
            "writer": None,
            "last_seq": 0,
            "effects_applied_seq": 0,
            "summary_watermark_seq": 0,
            "knowledge_entries": [],
            "created_at": now_iso,
            "updated_at": now_iso,
            "baseline_snapshot_id": baseline["snapshot_id"],
            "participants": {
                p: {
                    "native_session_id": None,
                    "session_generation": 1,
                    "cursor": 0,
                    "knowledge_cursor": 0,
                    "degraded": False,
                    "needs_recovery": False,
                    "replaced_history": [],
                    "consecutive_turns": 0,
                }
                for p in configured
            },
            "queue": [],
            "blocks": [],
            "decision": None,
            "implementation": {
                "pre_impl_snapshot": None,
                "last_known_snapshot": baseline,
                "last_test": None,
                "allowed_paths": [],
                "pass_active": False,
                "impl_approved_decision_id": None,
                "worktree_path": None,
                "worktree_base_commit": None,
                "worktree_applied": False,
                "apply_intent": None,
            },
            "review": {
                "target_snapshot_id": baseline["snapshot_id"] if eff_mode == "review" else None,
                "approved_snapshot_id": None,
                "verdict": None,
                "reviewer": reviewer,
                "decision_id": None,
                "rework_pending": False,
                "history": [],
            },
            "active_call": None,
            "limits": limits,
            "limit_overrides": [],
            "token_budgets": merged_token_budgets,
            "usage": usage,
        }

        with session_lock(sid):
            transcript_path(sid).touch(mode=0o600, exist_ok=True)
            seed_content = agenda
            if scope:
                seed_content += f"\n\nScope: {scope}"
            if acceptance_criteria:
                seed_content += "\n\nAcceptance Criteria:\n" + "\n".join(f"- {c}" for c in acceptance_criteria)
            if excerpt:
                seed_content += "\n\nExplicit User Excerpt:\n" + excerpt

            committed = append_transcript_entry(
                sid,
                {
                    "speaker": "user",
                    "role": "user",
                    "type": "USER_INPUT",
                    "summary": f"회의 시작: {title}",
                    "content": redact_secrets(seed_content),
                    "target": None,
                    "reply_to": None,
                    "evidence": [],
                    "effects": False,
                },
            )
            state["last_seq"] = committed["seq"]
            state["effects_applied_seq"] = committed["seq"]
            _save_state(sid, state)

    return {
        "session_id": sid,
        "state_dir": str(sdir),
        "repo_root": repo_root,
        "host": eff_host,
        "configured_participants": list(configured),
        "moderator": eff_moderator,
        "mode": eff_mode,
        "isolation": eff_isolation,
        "profile": eff_profile,
        "recipe": validated_recipe,
        "language": eff_language,
        "participant_models": eff_models,
        "participant_efforts": eff_efforts,
        "reviewer": reviewer,
        "review_base": eff_review_base,
        "review_base_commit": review_base_commit,
        "baseline_snapshot_id": baseline["snapshot_id"],
        "phase": state["phase"],
        "status": state["status"],
        "repo_config_applied": resolved_cfg["repo_applied"],
        "repo_config_skipped": resolved_cfg["repo_skipped"],
    }


def list_sessions(repo: str | None = None) -> list[dict[str, Any]]:
    """List saved sessions using metadata ONLY (never reads transcript/knowledge/summary)."""
    scoped_target = resolve_repo_root(os.path.expanduser(repo)) if repo is not None else None
    with scoped_repo_root(scoped_target):
        project_storage = validate_configured_state_root(scoped_target)
        sroot = get_state_root(scoped_target) / "sessions"
        if not sroot.exists():
            return []
        out: list[dict[str, Any]] = []
        for child in sorted(sroot.iterdir()):
            if not child.is_dir() or (project_storage and child.is_symlink()):
                continue
            sp = child / "state.json"
            if not sp.exists():
                continue
            try:
                st = read_json(sp)
                if repo is not None and repo not in (st.get("repo_root"), work_root(st)):
                    continue
                out.append(
                    {
                        "id": st.get("id", child.name),
                        "title": st.get("title", ""),
                        "created_at": st.get("created_at"),
                        "updated_at": st.get("updated_at"),
                        "repo_root": st.get("repo_root"),
                        "mode": st.get("mode"),
                        "recipe": st.get("recipe"),
                        "phase": st.get("phase"),
                        "status": st.get("status"),
                        "halt_reason": st.get("halt_reason"),
                    }
                )
            except Exception:
                if repo is None:
                    out.append({"id": child.name, "corrupted": True})
        return out


def sessions_for_repo(repo: str | None = None) -> list[dict[str, Any]]:
    root = resolve_repo_root(os.path.expanduser(repo) if repo is not None else os.getcwd())
    return sorted(
        list_sessions(root),
        key=lambda row: (row["status"] == "active", row["updated_at"] or "", row["id"]),
        reverse=True,
    )


def resolve_session_id(session_id: str | None = None, repo: str | None = None) -> str:
    if session_id is not None and repo is None:
        return session_id
    for session in sessions_for_repo(repo):
        if session_id is None or session["id"] == session_id:
            return session["id"]
    raise FileNotFoundError(f"No matching roundtable session for {repo or os.getcwd()}")


def display_text(text: str) -> str:
    """Keep line breaks and readable Unicode while stripping terminal controls."""
    clean = "".join(
        char for char in text
        if char in "\n\t" or unicodedata.category(char) not in ("Cc", "Cf", "Cs")
    )
    return redact_secrets(clean)


def view_session(session_id: str, section: str, tail: int | None = None) -> dict[str, Any]:
    state = _load_state(session_id)
    result: dict[str, Any] = {
        "session_id": session_id,
        "title": display_text(state["title"]),
        "recipe": state.get("recipe"),
    }
    sections = ("transcript", "summary", "decision", "review") if section == "all" else (section,)
    formatted = []
    for name in sections:
        if name == "transcript":
            entries = read_transcript(session_id, ignore_corrupt_tail=True)
            if tail is not None:
                entries = entries[-tail:] if tail else []
            rows = [
                {key: entry.get(key) for key in ("seq", "ts", "speaker", "type", "summary", "content", "evidence")}
                for entry in entries
            ]
            result[name] = redact_secrets_deep(rows)
            lines = [f"# Transcript ({session_id}) · {result['title']}"]
            for row in result[name]:
                lines.extend([
                    "",
                    f"## #{row['seq']} [{row['speaker']}/{row['type']}] {row['summary']}",
                    "",
                    row["content"] or "",
                ])
                if row["evidence"]:
                    lines.extend(["", *(f"- {item}" for item in row["evidence"])])
            formatted.append(display_text("\n".join(lines)))
        else:
            path = session_dir(session_id) / f"{name}.md"
            try:
                result[name] = display_text(path.read_text(encoding="utf-8")).rstrip()
            except FileNotFoundError:
                result[name] = None
            formatted.append(result[name] or f"# {name.title()}\n\n아직 기록이 없습니다.")
    result["formatted"] = "\n\n".join(formatted)
    return result


def _write_export_file(directory: int, name: str, text: str) -> None:
    temporary = f".export-{uuid.uuid4().hex}.tmp"
    fd = os.open(temporary, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600, dir_fd=directory)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
        os.replace(temporary, name, src_dir_fd=directory, dst_dir_fd=directory)
    finally:
        try:
            os.unlink(temporary, dir_fd=directory)
        except FileNotFoundError:
            pass


def export_session_to_repo(session_id: str, out: str | None = None) -> dict[str, Any]:
    """Write only redacted Markdown beneath the original repository's ignored directory."""
    state = _load_state(session_id)
    root = Path(state["repo_root"])
    hidden = root / ".roundtable"
    cfg_export_dir = (state.get("config_snapshot") or {}).get("export_dir")
    if out is not None:
        destination = root / Path(out).expanduser()
    elif cfg_export_dir:
        destination = root / Path(str(cfg_export_dir)) / session_id
    else:
        destination = hidden / "sessions" / session_id
    try:
        parts = destination.relative_to(hidden).parts
    except ValueError:
        raise ValueError("--out must be a directory under the repository's .roundtable/") from None
    if not parts or any(part in ("..", ".git") for part in parts):
        raise ValueError("--out must be a subdirectory of .roundtable/ without traversal")

    if resolve_repo_root(str(root)) != str(root):
        raise ValueError("Stored repository root no longer matches the current repository")
    if is_git_repo(str(root)) and git_path_is_tracked(str(root), ".roundtable"):
        raise ValueError("Export refused: .roundtable is tracked or staged in Git")

    transcript = view_session(session_id, "transcript")["formatted"]
    documents = {"transcript.md": transcript}
    for name in ("summary", "decision", "review"):
        documents[f"{name}.md"] = view_session(session_id, name)["formatted"]

    with ExitStack() as stack:
        flags = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW
        directory = os.open(root, flags)
        stack.callback(os.close, directory)
        for depth, part in enumerate((".roundtable", *parts)):
            try:
                os.mkdir(part, mode=0o700, dir_fd=directory)
            except FileExistsError:
                pass
            try:
                directory = os.open(part, flags, dir_fd=directory)
            except OSError as exc:
                raise ValueError(f"Export refused: {part!r} must be a real directory (no symlinks)") from exc
            stack.callback(os.close, directory)
            entries = os.listdir(directory)
            if ".git" in entries:
                raise ValueError("Export refused: destination is inside a nested Git repository")
            if depth == 0:
                if ".gitignore" not in entries:
                    if entries:
                        raise ValueError("Export refused: existing .roundtable has no export ignore file")
                    _write_export_file(directory, ".gitignore", "*\n")
                else:
                    ignore_flags = os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK
                    with os.fdopen(os.open(".gitignore", ignore_flags, dir_fd=directory), "rb") as handle:
                        if not stat.S_ISREG(os.fstat(handle.fileno()).st_mode) or handle.read(16) not in (b"*", b"*\n", b"*\r\n"):
                            raise ValueError("Export refused: existing .roundtable/.gitignore must contain only '*'")
        for name in documents:
            try:
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
            except FileNotFoundError:
                continue
            if not stat.S_ISREG(info.st_mode):
                raise ValueError(f"Export refused: {name} must be a regular file")
        for name, text in documents.items():
            _write_export_file(directory, name, text + "\n")
    return {"session_id": session_id, "out": str(destination), "files": list(documents)}


def compute_next_turn(state: dict[str, Any], transcript: list[dict[str, Any]]) -> dict[str, Any]:
    """Dynamic priority-based turn scheduler (Section 5 & A04)."""
    phase = state["phase"]
    status = state["status"]
    limits = state["limits"]
    usage = state["usage"]

    if status in ("completed", "aborted"):
        return {"next_speaker": None, "role": None, "reason": f"회의 종료 ({status})"}
    if status == "paused":
        return {"next_speaker": "user", "role": "user", "reason": state.get("halt_reason") or "일시 중지됨 — 사용자 확인 필요"}

    # Budget / time exhaustion guard
    elapsed = current_active_seconds(state)
    if usage["total_calls_attempted"] >= limits["max_total_calls"]:
        return {"next_speaker": "user", "role": "user", "reason": "전체 호출 한도 도달 — 사용자 판단 필요"}
    if elapsed >= limits["max_total_seconds"]:
        return {"next_speaker": "user", "role": "user", "reason": "회의 누적 시간 한도 도달 — 사용자 판단 필요"}

    active_blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]

    if phase == "implement":
        if active_blocks:
            return {
                "next_speaker": state["moderator"],
                "role": "moderator",
                "reason": f"미해결 BLOCK #{active_blocks[0]['seq']} 해소 필요",
            }
        impl = state.get("implementer")
        if impl:
            return {"next_speaker": impl, "role": "implementer", "reason": "지정된 단일 구현자 작업 진행"}
        return {"next_speaker": state["moderator"], "role": "moderator", "reason": "구현자 지정 필요"}

    if phase == "review":
        rev = state.get("reviewer")
        if rev:
            return {"next_speaker": rev, "role": "reviewer", "reason": "독립 리뷰어 스냅샷 검토 예정"}
        return {"next_speaker": "user", "role": "user", "reason": "독립 리뷰어 미지정 — 사용자 확인 필요"}

    if phase == "decide":
        return {"next_speaker": state["moderator"], "role": "moderator", "reason": "중재자 결정 작성 및 담당자 지정"}

    # phase == "discuss"
    if usage["no_progress_streak"] >= limits["max_no_progress"]:
        return {
            "next_speaker": state["moderator"],
            "role": "moderator",
            "reason": f"토론 무진전 ({usage['no_progress_streak']}/{limits['max_no_progress']}) — 기존 근거로 중재자 결론 또는 사용자 판단 필요",
        }
    if usage["discussion_calls_attempted"] >= limits["max_discussion_calls"]:
        return {
            "next_speaker": state["moderator"],
            "role": "moderator",
            "reason": f"토론 호출 상한 도달 ({usage['discussion_calls_attempted']}/{limits['max_discussion_calls']}) — 중재자 결론 또는 사용자 판단 필요",
        }

    # Check priority queue: 1=USER_DIRECTIVE, 2=BLOCK, 3=INTERRUPT, 4=QUESTION/CHALLENGE, 5=REQUEST_TOOL
    active_p = active_participants(state)
    queue = state.get("queue") or []
    for item in queue:
        cand = item.get("speaker")
        if cand in active_p:
            consec = int(state["participants"][cand].get("consecutive_turns", 0))
            prio = int(item.get("priority", 99))
            # Anti-monopoly: block >2 consecutive unless priority <= 4 (user/block/interrupt/direct question)
            if consec >= 2 and prio > 4:
                continue
            return {
                "next_speaker": cand,
                "role": item.get("role") or ("moderator" if cand == state["moderator"] and prio == 2 else "participant"),
                "reason": item.get("reason", item.get("kind", "대기열 배정")),
                "priority": prio,
                "ref_seq": item.get("ref_seq"),
            }

    if active_blocks:
        return {
            "next_speaker": state["moderator"],
            "role": "moderator",
            "reason": f"미해결 BLOCK #{active_blocks[0]['seq']} 검토",
        }

    # Pick an active participant who has spoken least recently (or hasn't spoken since last USER_INPUT/PROPOSE)
    last_spoke, passed_since_last_change = _discussion_convergence(active_p, transcript)

    # If all active participants have signaled PASS/CONSENSUS/AGREE since last substantive message, hand to moderator
    if active_p and len(passed_since_last_change) >= len(active_p):
        return {
            "next_speaker": state["moderator"],
            "role": "moderator",
            "reason": "전원 합의/패스 표시 — 중재자 결론 정리 예정",
        }

    # Prefer active participants who haven't passed yet and spoke earliest
    candidates = [p for p in active_p if p not in passed_since_last_change] or list(active_p)
    candidates.sort(key=lambda p: (last_spoke.get(p, 0), p))
    chosen = candidates[0] if candidates else state["moderator"]
    return {
        "next_speaker": chosen,
        "role": "participant",
        "reason": "일반 후속 발언 (최소 최근 발언 기준)",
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


def _validate_decision_and_review(
    state: dict[str, Any],
    speaker: str,
    entry_type: str,
    decision: dict[str, Any] | None,
    review: dict[str, Any] | None,
    current_snap: dict[str, Any] | None = None,
) -> None:
    """Validate decision and review invariants BEFORE committing to transcript.jsonl."""
    if entry_type == "DECISION" or isinstance(decision, dict):
        require_participant(speaker, active_participants(state), "decision maker")
        if speaker != state.get("moderator"):
            raise ValueError(
                f"MODERATOR_REQUIRED: only designated moderator {state.get('moderator')!r} may record a DECISION, not {speaker!r}"
            )
        if isinstance(decision, dict):
            impl = decision.get("implementer")
            rev = decision.get("reviewer")
            if impl and rev and impl == rev:
                raise ValueError(
                    "INDEPENDENT_REVIEW_VIOLATION: decision.reviewer cannot be the same as decision.implementer"
                )
            if impl and state.get("participants", {}).get(impl, {}).get("degraded"):
                raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {impl!r} as implementer")
            if rev and state.get("participants", {}).get(rev, {}).get("degraded"):
                raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {rev!r} as reviewer")
            for field, participant in (("implementer", impl), ("reviewer", rev)):
                if participant is not None:
                    require_participant(participant, active_participants(state), field)
            validate_allowed_paths(decision.get("allowed_paths") or [])

    if isinstance(review, dict):
        require_participant(speaker, active_participants(state), "reviewer")
        if state.get("phase") != "review":
            raise RuntimeError(
                f"REVIEW_FORBIDDEN_IN_PHASE: review verdicts may only be recorded in phase='review', not {state.get('phase')!r}"
            )
        if state.get("implementer") and speaker == state.get("implementer"):
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot approve or review their own changes")
        assigned_rev = state.get("reviewer")
        if assigned_rev and speaker != assigned_rev:
            raise RuntimeError(
                f"ASSIGNED_REVIEWER_MISMATCH: designated reviewer is {assigned_rev!r}, not {speaker!r}"
            )
        snap = current_snap or capture_git_snapshot(work_root(state))
        target_snap = (state.get("review") or {}).get("target_snapshot_id")
        rev_snap_id = review.get("snapshot_id")
        if snap["snapshot_id"] != rev_snap_id:
            raise RuntimeError(
                f"SNAPSHOT_MISMATCH: review targeted {rev_snap_id} but current worktree is {snap['snapshot_id']}"
            )
        if target_snap and target_snap != rev_snap_id:
            raise RuntimeError(
                f"SNAPSHOT_MISMATCH: review targeted {rev_snap_id} but review target snapshot is {target_snap}"
            )


def _apply_speech_act_effects(
    session_id: str,
    state: dict[str, Any],
    entry: dict[str, Any],
) -> None:
    speaker = entry.get("speaker")
    etype = entry.get("type")
    seq = int(entry["seq"])
    target = entry.get("target")

    # Idempotency guard using monotonic effects_applied_seq watermark
    if seq <= int(state.get("effects_applied_seq", 0)):
        return

    # Validate DECISION/REVIEW invariants BEFORE mutating any state fields!
    dec = entry.get("decision")
    if etype == "DECISION" and isinstance(dec, dict):
        impl = dec.get("implementer")
        rev = dec.get("reviewer")
        if impl and rev and impl == rev:
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: decision.reviewer cannot be the same as decision.implementer")
        if impl and state.get("participants", {}).get(impl, {}).get("degraded"):
            raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: {impl}")
        if rev and state.get("participants", {}).get(rev, {}).get("degraded"):
            raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: {rev}")

    rev_obj = entry.get("review")
    configured = session_participants(state)
    if isinstance(rev_obj, dict) and speaker in configured:
        if state.get("implementer") and speaker == state.get("implementer"):
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot approve or review their own changes")
        if state.get("reviewer") and speaker != state.get("reviewer"):
            raise RuntimeError(
                f"ASSIGNED_REVIEWER_MISMATCH: designated reviewer is {state.get('reviewer')!r}, not {speaker!r}"
            )

    # Update consecutive turn counters
    if speaker in configured:
        for p in configured:
            if p == speaker:
                state["participants"][p]["consecutive_turns"] = (
                    int(state["participants"][p].get("consecutive_turns", 0)) + 1
                )
            else:
                state["participants"][p]["consecutive_turns"] = 0
        _pop_queue_for_speaker(state, speaker)

    # Structured idempotent knowledge updates + derived knowledge.md rendering
    k_updates = entry.get("knowledge_updates") or []
    if k_updates:
        _add_knowledge_entries(state, session_id, k_updates, f"#{seq}/{speaker}")

    active_p = active_participants(state)
    if target == "moderator":
        target = state["moderator"]

    # Speech-act queue and state transitions
    if etype == "BLOCK":
        existing_blks = state.setdefault("blocks", [])
        if not any(int(b.get("seq", 0)) == seq for b in existing_blks):
            blk = {
                "seq": seq,
                "speaker": speaker,
                "reason": entry.get("block_reason") or entry.get("summary"),
                "unblock_condition": entry.get("unblock_condition") or "중재자/사용자 확인 필요",
                "resolved": False,
                "resolved_by": None,
                "resolved_reason": None,
                "resolved_at": None,
            }
            existing_blks.append(blk)
        _enqueue_item(
            state,
            {
                "priority": 2,
                "kind": "BLOCK",
                "speaker": state["moderator"],
                "role": "moderator",
                "ref_seq": seq,
                "reason": f"발언 #{seq} 보류(BLOCK) 사유 검토 필요",
            },
        )
    elif etype == "INTERRUPT":
        who = target if target in active_p else (speaker if speaker in active_p else None)
        if who in active_p:
            _enqueue_item(
                state,
                {
                    "priority": 3,
                    "kind": "INTERRUPT",
                    "speaker": who,
                    "role": "participant",
                    "ref_seq": seq,
                    "reason": f"발언 #{seq} 긴급 발언 요청 ({entry.get('requested_action') or entry.get('summary')})",
                },
            )
    elif etype in ("QUESTION", "CHALLENGE") and target in active_p:
        _enqueue_item(
            state,
            {
                "priority": 4,
                "kind": etype,
                "speaker": target,
                "role": "participant",
                "ref_seq": seq,
                "reason": f"발언 #{seq}에 지목됨 ({etype})",
            },
        )
    elif etype == "REQUEST_TOOL":
        _enqueue_item(
            state,
            {
                "priority": 5,
                "kind": "REQUEST_TOOL",
                "speaker": session_host(state),
                "role": "host",
                "ref_seq": seq,
                "reason": f"발언 #{seq} 도구/조사 요청 승인 여부 판단 ({entry.get('requested_action') or ''})",
            },
        )
    elif etype == "USER_INPUT" and target in active_p:
        _enqueue_item(
            state,
            {
                "priority": 1,
                "kind": "USER_DIRECTIVE",
                "speaker": target,
                "role": "participant",
                "ref_seq": seq,
                "reason": f"사용자 지시 #{seq}",
            },
        )

    # Embedded decision record
    if etype == "DECISION" and isinstance(dec, dict):
        impl = dec.get("implementer")
        rev = dec.get("reviewer")
        state["decision"] = dict(dec, recorded_seq=seq, recorded_by=speaker, recorded_at=utc_now())
        if impl:
            state["implementer"] = impl
        if rev:
            state["reviewer"] = rev
        if dec.get("allowed_paths"):
            state["implementation"]["allowed_paths"] = list(dec["allowed_paths"])
        _write_decision_md(session_id, dec, seq)

    # Embedded review record (idempotent against replay!)
    if isinstance(rev_obj, dict) and speaker in configured:
        hist = state["review"].setdefault("history", [])
        if not any(int(h.get("seq", 0)) == seq for h in hist):
            rec = {
                "seq": seq,
                "ts": entry.get("ts") or utc_now(),
                "reviewer": speaker,
                "decision_id": (state.get("decision") or {}).get("decision_id"),
                "verdict": rev_obj["verdict"],
                "snapshot_id": rev_obj["snapshot_id"],
                "severity": rev_obj["severity"],
                "summary": entry.get("summary", ""),
                "unverified_scope": rev_obj.get("unverified_scope") or [],
                "findings": rev_obj.get("findings") or [],
            }
            state["review"]["verdict"] = rec["verdict"]
            state["review"]["reviewer"] = speaker
            state["review"]["decision_id"] = rec["decision_id"]
            state["review"]["target_snapshot_id"] = rec["snapshot_id"]
            if rec["verdict"] == "APPROVE":
                state["review"]["approved_snapshot_id"] = rec["snapshot_id"]
                state["review"]["rework_pending"] = False
            else:
                state["review"]["approved_snapshot_id"] = None
                if rec["verdict"] == "REQUEST_CHANGES":
                    state["usage"]["revisions_used"] += 1
                    if state["usage"]["revisions_used"] > state["limits"]["max_revisions"]:
                        state["review"]["rework_pending"] = False
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']})"
                        )
                        pause_clock(state)
                    else:
                        state["review"]["rework_pending"] = True
                else:
                    state["review"]["rework_pending"] = False
            hist.append(rec)
            _render_review_md(session_id, state)

    state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), seq)


def record_entry(
    session_id: str,
    speaker: str,
    role: str,
    entry_type: str,
    summary: str,
    content: str,
    target: str | None = None,
    reply_to: int | None = None,
    evidence: list[str] | None = None,
    block_reason: str | None = None,
    unblock_condition: str | None = None,
    requested_action: str | None = None,
    knowledge_updates: list[str] | None = None,
    invocation_id: str | None = None,
    count_call: bool = False,
    elapsed_seconds: float = 0.0,
) -> dict[str, Any]:
    if entry_type not in ALL_TRANSCRIPT_TYPES:
        raise ValueError(f"Invalid transcript type: {entry_type}")
    if role not in ROLES:
        raise ValueError(f"Invalid role: {role}")

    with session_lock(session_id):
        state = _load_state(session_id)
        active = active_participants(state)
        if speaker not in ("user", "system"):
            require_participant(speaker, active, "speaker")
        _validate_target(state, target)
        _validate_decision_and_review(state, speaker, entry_type, None, None)
        warnings: list[str] = []

        if count_call and speaker in active:
            preflight = check_preflight_budgets(state, speaker, state["phase"])
            if not preflight["allowed"]:
                state["status"] = "paused"
                state["halt_reason"] = "; ".join(preflight["reasons"])
                pause_clock(state)
                _save_state(session_id, state)
                raise RuntimeError("BUDGET_BLOCKED: " + state["halt_reason"])

            inv_id = invocation_id or f"host-{uuid.uuid4().hex[:12]}"
            state["usage"]["total_calls_attempted"] += 1
            if state["phase"] == "discuss":
                state["usage"]["discussion_calls_attempted"] += 1
            state["usage"]["participants"][speaker]["attempts"] += 1
            record_call_usage(
                state,
                invocation_id=inv_id,
                participant=speaker,
                succeeded=True,
                elapsed_seconds=elapsed_seconds,
                prompt_bytes=len(content.encode("utf-8")),
                token_report=None,
            )
            warnings = check_80pct_warnings(state)
        else:
            inv_id = invocation_id

        entry: dict[str, Any] = {
            "invocation_id": inv_id,
            "speaker": speaker,
            "role": role,
            "type": entry_type,
            "summary": redact_secrets(summary),
            "content": redact_secrets(content),
            "target": target,
            "reply_to": reply_to,
            "evidence": redact_secrets_deep(list(evidence or [])),
            "block_reason": redact_secrets(block_reason) if block_reason else None,
            "unblock_condition": redact_secrets(unblock_condition) if unblock_condition else None,
            "requested_action": redact_secrets(requested_action) if requested_action else None,
            "knowledge_updates": redact_secrets_deep(list(knowledge_updates or [])),
            "effects": True,
        }
        if speaker in active:
            entry["session_generation"] = state["participants"][speaker]["session_generation"]

        committed = append_transcript_entry(session_id, entry)
        state["last_seq"] = committed["seq"]
        if speaker == session_host(state):
            state["participants"][speaker]["cursor"] = committed["seq"]

        _apply_speech_act_effects(session_id, state, committed)
        _save_state(session_id, state)

        return {"entry": committed, "warnings": warnings}


def unblock_issue(session_id: str, block_seq: int, by: str, reason: str) -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        if by != "user":
            require_participant(by, active_participants(state), "unblock actor")
        found = None
        for blk in state.get("blocks", []):
            if int(blk["seq"]) == int(block_seq) and not blk.get("resolved"):
                blk["resolved"] = True
                blk["resolved_by"] = by
                blk["resolved_reason"] = reason
                blk["resolved_at"] = utc_now()
                found = blk
                break
        if found is None:
            raise ValueError(f"Unresolved BLOCK with seq={block_seq} not found")

        committed = append_transcript_entry(
            session_id,
            {
                "speaker": by,
                "role": "user" if by == "user" else "moderator",
                "type": "UNBLOCK",
                "summary": f"BLOCK #{block_seq} 해제 ({by})",
                "content": reason,
                "reply_to": block_seq,
                "evidence": [f"#{block_seq}"],
            },
        )
        state["last_seq"] = committed["seq"]
        _save_state(session_id, state)
        return {"unblocked": found, "entry": committed}


def moderator_check(
    session_id: str,
    by: str,
    made_progress: bool,
    evidence: str,
    summary: str = "",
) -> dict[str, Any]:
    """Record a moderator stall-detection checkpoint (Section 7.1 & A13)."""
    with session_lock(session_id):
        state = _load_state(session_id)
        require_participant(by, active_participants(state), "moderator check actor")
        usage = state["usage"]
        limits = state["limits"]

        usage["moderator_checks"] += 1
        # Only concrete new evidence resets no_progress_streak
        if made_progress and evidence.strip():
            usage["no_progress_streak"] = 0
        else:
            usage["no_progress_streak"] += 1

        stalled = (
            usage["no_progress_streak"] >= limits["max_no_progress"]
            or usage["moderator_checks"] >= limits["max_moderator_checks"]
        )
        warnings = check_80pct_warnings(state)

        committed = append_transcript_entry(
            session_id,
            {
                "speaker": by,
                "role": "moderator",
                "type": "MODERATOR_CHECK",
                "summary": summary
                or (
                    f"중재자 점검 #{usage['moderator_checks']}: 진전 있음"
                    if made_progress
                    else f"중재자 점검 #{usage['moderator_checks']}: 진전 없음 ({usage['no_progress_streak']}/{limits['max_no_progress']})"
                ),
                "content": evidence or "(진전 근거 없음)",
                "evidence": [evidence] if evidence else [],
                "meta": {
                    "made_progress": made_progress,
                    "no_progress_streak": usage["no_progress_streak"],
                    "moderator_checks": usage["moderator_checks"],
                    "stalled": stalled,
                },
            },
        )
        state["last_seq"] = committed["seq"]
        if stalled:
            state["halt_reason"] = (
                f"DISCUSSION_STALLED: no_progress_streak={usage['no_progress_streak']}/{limits['max_no_progress']}, "
                f"moderator_checks={usage['moderator_checks']}/{limits['max_moderator_checks']}"
            )
        _save_state(session_id, state)
        return {
            "entry": committed,
            "moderator_checks": usage["moderator_checks"],
            "no_progress_streak": usage["no_progress_streak"],
            "stalled": stalled,
            "warnings": warnings,
        }


def record_decision(
    session_id: str,
    by: str,
    decision_id: str,
    chosen_option: str,
    rationale: str,
    scope: str,
    implementer: str | None,
    reviewer: str | None,
    allowed_paths: list[str] | None = None,
    residual_risks: list[str] | None = None,
    dissents: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    summary: str = "",
) -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        dec = redact_secrets_deep(
            {
                "decision_id": decision_id,
                "chosen_option": chosen_option,
                "rationale": rationale,
                "residual_risks": list(residual_risks or []),
                "dissents": list(dissents or []),
                "scope": scope,
                "allowed_paths": list(allowed_paths or []),
                "acceptance_criteria": list(acceptance_criteria or state.get("acceptance_criteria") or []),
                "implementer": implementer,
                "reviewer": reviewer,
                "made_progress": True,
                "progress_evidence": f"Decision {decision_id} recorded",
            }
        )
        _validate_decision_and_review(state, by, "DECISION", dec, None)
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": by,
                "role": "moderator",
                "type": "DECISION",
                "summary": redact_secrets(summary or f"결정 {decision_id}: {chosen_option}"),
                "content": redact_secrets(rationale),
                "decision": dec,
                "evidence": [f"decision:{decision_id}"],
                "effects": True,
            },
        )
        state["last_seq"] = committed["seq"]
        _apply_speech_act_effects(session_id, state, committed)
        _save_state(session_id, state)
        return {"entry": committed, "decision": state["decision"]}


def _build_sanitized_test_env() -> dict[str, str]:
    """Build a minimal, secret-stripped environment for host-executed tests."""
    keep_exact = {"PATH", "HOME", "LANG", "TERM", "TMPDIR", "TEMP", "TMP", "USER", "LOGNAME", "VIRTUAL_ENV", "PYTHONPATH", "SHELL"}
    secret_fragments = ("KEY", "TOKEN", "SECRET", "AUTH", "PASS", "CREDENTIAL", "COOKIE")
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(frag in ku for frag in secret_fragments):
            continue
        if k in keep_exact or k.startswith("LC_"):
            env[k] = v
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["ROUNDTABLE_SUBCLI"] = "1"
    return env


def run_test_command(
    session_id: str,
    command: str,
    timeout_seconds: int | None = None,
    use_shell: bool = False,
) -> dict[str, Any]:
    """Execute a host-provided test command directly in active work_root and bind exit_code to snapshot."""
    if not command or not command.strip():
        raise ValueError("Test command must be non-empty")
    cmd_sha256 = hashlib.sha256(command.encode("utf-8")).hexdigest()[:16]

    with session_lock(session_id):
        state = _load_state(session_id)
        ac = state.get("active_call")
        if ac and (is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid"))):
            raise RuntimeError("CALL_IN_PROGRESS: cannot run tests while an invocation is active")

        eff_timeout = (
            int(timeout_seconds)
            if timeout_seconds is not None
            else int((state.get("config_snapshot") or {}).get("test_timeout") or 300)
        )
        active_root = work_root(state)
        before_snap = capture_git_snapshot(active_root)
        env = _build_sanitized_test_env()
        started = time.monotonic()

        if use_shell:
            popen_args: Any = command
        else:
            popen_args = shlex.split(command)
            if not popen_args:
                raise ValueError("Test command parsed to empty argv")

        proc = subprocess.Popen(
            popen_args,
            cwd=active_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            shell=use_shell,
            start_new_session=True,
        )
        timed_out = False
        try:
            out_b, err_b = proc.communicate(timeout=max(1, eff_timeout))
            rc = proc.returncode
        except subprocess.TimeoutExpired:
            timed_out = True
            _kill_process_group(proc)
            out_b, err_b = b"", f"Test command exceeded timeout ({eff_timeout}s)".encode("utf-8")
            rc = -1

        elapsed = round(time.monotonic() - started, 3)
        after_snap = capture_git_snapshot(active_root)
        mutated_tree = before_snap["snapshot_id"] != after_snap["snapshot_id"]

        combined_out = (out_b.decode("utf-8", errors="replace") + "\n" + err_b.decode("utf-8", errors="replace")).strip()
        if mutated_tree:
            status = "fail"
            combined_out = (
                f"TEST_MUTATED_TREE: test modified worktree snapshot "
                f"({before_snap['snapshot_id']} -> {after_snap['snapshot_id']})\n" + combined_out
            )
        elif timed_out or rc != 0:
            status = "fail"
        else:
            status = "pass"

        test_rec = {
            "command": command,
            "command_sha256": cmd_sha256,
            "use_shell": use_shell,
            "observed": True,
            "exit_code": rc,
            "timed_out": timed_out,
            "mutated_tree": mutated_tree,
            "elapsed_seconds": elapsed,
            "status": status,
            "snapshot_id": after_snap["snapshot_id"],
            "before_snapshot_id": before_snap["snapshot_id"],
            "recorded_at": utc_now(),
            "output_excerpt": redact_secrets(combined_out[:4096]),
        }
        state["implementation"]["last_test"] = test_rec
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "TEST_RESULT",
                "summary": f"호스트 테스트 실행 [{status}, rc={rc}]: {command}",
                "content": test_rec["output_excerpt"] or f"status={status} exit_code={rc}",
                "evidence": [
                    f"snapshot:{after_snap['snapshot_id']}",
                    f"cmd_sha256:{cmd_sha256}",
                    f"exit_code:{rc}",
                ],
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)
        return {"test": test_rec, "entry": committed}


def record_test_result(
    session_id: str,
    command: str,
    status: str,
    output: str = "",
) -> dict[str, Any]:
    """Record a manual/unobserved test attestation (observed=False; does not satisfy full-mode observed gate)."""
    if status not in ("pass", "fail", "not_run"):
        raise ValueError("Test status must be one of: pass, fail, not_run")
    with session_lock(session_id):
        state = _load_state(session_id)
        snap = capture_git_snapshot(work_root(state))
        test_rec = {
            "command": command,
            "observed": False,
            "exit_code": None,
            "status": status,
            "snapshot_id": snap["snapshot_id"],
            "recorded_at": utc_now(),
            "output_excerpt": redact_secrets(output[:4096]),
        }
        state["implementation"]["last_test"] = test_rec
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "TEST_RESULT",
                "summary": f"테스트 결과 기록(미관찰) [{status}]: {command}",
                "content": test_rec["output_excerpt"] or f"status={status}",
                "evidence": [f"snapshot:{snap['snapshot_id']}", f"cmd:{command}"],
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)
        return {"test": test_rec, "entry": committed}


def record_review(
    session_id: str,
    reviewer: str,
    verdict: str,
    snapshot_id: str,
    severity: str,
    summary: str,
    content: str,
    unverified_scope: list[str] | None = None,
    findings: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    if verdict not in REVIEW_VERDICTS:
        raise ValueError(f"Invalid verdict: {verdict}")
    if severity not in SEVERITIES:
        raise ValueError(f"Invalid severity: {severity}")

    with session_lock(session_id):
        state = _load_state(session_id)
        require_participant(reviewer, active_participants(state), "reviewer")
        current_snap = capture_git_snapshot(work_root(state))
        review_obj = redact_secrets_deep(
            {
                "verdict": verdict,
                "snapshot_id": snapshot_id,
                "severity": severity,
                "unverified_scope": list(unverified_scope or []),
                "findings": list(findings or []),
            }
        )
        try:
            _validate_decision_and_review(
                state,
                reviewer,
                "REVIEW_VERDICT",
                None,
                review_obj,
                current_snap=current_snap,
            )
        except RuntimeError as exc:
            if "SNAPSHOT_MISMATCH" in str(exc):
                state["status"] = "paused"
                state["halt_reason"] = str(exc)
                pause_clock(state)
                _save_state(session_id, state)
            raise

        committed = append_transcript_entry(
            session_id,
            {
                "speaker": reviewer,
                "role": "reviewer",
                "type": "REVIEW_VERDICT",
                "summary": redact_secrets(summary),
                "content": redact_secrets(content),
                "evidence": [f"snapshot:{snapshot_id}"],
                "review": review_obj,
                "effects": True,
            },
        )
        state["last_seq"] = committed["seq"]
        _apply_speech_act_effects(session_id, state, committed)
        warnings = check_80pct_warnings(state)
        _save_state(session_id, state)
        return {"entry": committed, "review": state["review"], "warnings": warnings}


def transition_phase(
    session_id: str,
    new_phase: str,
    reason: str = "",
    user_approved: bool = False,
    allow_drift_override: bool = False,
    approval_ref: int | None = None,
) -> dict[str, Any]:
    if new_phase not in PHASES:
        raise ValueError(f"Invalid phase: {new_phase}")

    with session_lock(session_id):
        state = _load_state(session_id)
        old_phase = state["phase"]
        orig_repo_root = state["repo_root"]
        active_root = work_root(state)

        if state.get("active_call"):
            ac = state["active_call"]
            if is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid")):
                raise RuntimeError(
                    f"CALL_IN_PROGRESS: cannot change phase while {ac.get('participant')} (pid={ac.get('pid')}) is running"
                )
            raise RuntimeError("RECOVERY_REQUIRED: stale active_call exists; run recover first")

        active_blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]

        if new_phase == "implement":
            if state["mode"] in ("discuss", "plan", "review"):
                raise RuntimeError(f"MODE_FORBIDS_IMPLEMENTATION: session mode is {state['mode']}")
            if state.get("isolation", "inplace") == "inplace" and get_state_root().is_relative_to(orig_repo_root):
                raise RuntimeError("PROJECT_STATE_REQUIRES_WORKTREE: use an external state directory for inplace implementation")
            dec = state.get("decision")
            if not dec:
                raise RuntimeError("DECISION_REQUIRED: record a moderator DECISION before entering implement phase")
            if active_blocks and not user_approved:
                raise RuntimeError(
                    f"UNRESOLVED_BLOCK: resolve BLOCK #{active_blocks[0]['seq']} (or pass --user-approved) before implementation"
                )
            impl = state.get("implementer")
            if not impl:
                raise RuntimeError("IMPLEMENTER_REQUIRED: assign an implementer in decision first")
            if state.get("participants", {}).get(impl, {}).get("degraded"):
                raise RuntimeError(f"DEGRADED_PARTICIPANT_ASSIGNED: implementer {impl!r} is degraded; reassign first")
            if state.get("reviewer") and state.get("participants", {}).get(state["reviewer"], {}).get("degraded"):
                raise RuntimeError(f"DEGRADED_PARTICIPANT_ASSIGNED: reviewer {state['reviewer']!r} is degraded; reassign first")

            # Author Policy A3: initial transition from discuss/decide to implement requires explicit --user-approved!
            dec_id = dec.get("decision_id")
            already_approved_for_dec = state["implementation"].get("impl_approved_decision_id") == dec_id
            if not already_approved_for_dec:
                if not user_approved:
                    raise RuntimeError(
                        "IMPLEMENTATION_APPROVAL_REQUIRED: initial transition from decide to implement requires --user-approved"
                    )
                _validate_approval_ref(session_id, approval_ref, min_seq=int(dec.get("recorded_seq", 0)))

            rev_state = state.get("review") or {}
            has_prior_review = bool(rev_state.get("history"))
            pass_active = bool((state.get("implementation") or {}).get("pass_active", False))
            if has_prior_review and not pass_active:
                if state["usage"]["revisions_used"] > state["limits"]["max_revisions"]:
                    raise RuntimeError(
                        f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']})"
                    )
                if not rev_state.get("rework_pending"):
                    if state["usage"]["revisions_used"] >= state["limits"]["max_revisions"]:
                        raise RuntimeError(
                            f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']}; final rework pass already consumed)"
                        )
                    raise RuntimeError(
                        "REWORK_NOT_AUTHORIZED: re-entering implement after review requires an unconsumed REQUEST_CHANGES verdict"
                    )

            # Author Policy A1: create isolated git worktree on initial implement when isolation == 'worktree'
            created_wt_path: Path | None = None
            if state.get("isolation", "inplace") == "worktree" and not state["implementation"].get("worktree_path"):
                wt_dir = session_dir(session_id) / "worktree"
                wt_info = create_isolated_worktree(orig_repo_root, wt_dir, base_ref="HEAD")
                created_wt_path = Path(wt_info["worktree_path"])
                state["implementation"]["worktree_path"] = wt_info["worktree_path"]
                state["implementation"]["worktree_base_commit"] = wt_info["base_commit"]
                active_root = wt_info["worktree_path"]

            try:
                # Enforce cross-session single writer lock on the active work_root (A05)
                acquire_worktree_write_lock(active_root, session_id, impl)
                snap = capture_git_snapshot(active_root)
                if state["implementation"].get("pre_impl_snapshot") is None:
                    state["implementation"]["pre_impl_snapshot"] = snap
                    save_pre_impl_file_copies(session_id, active_root, snap)
                else:
                    # Re-entering implement after review/pause: check external drift
                    # Drift override is intentionally separate from routine --user-approved!
                    drift = detect_drift(state["implementation"]["last_known_snapshot"], snap)
                    if drift["drifted"] and not allow_drift_override:
                        release_worktree_write_lock(active_root, session_id)
                        state["status"] = "paused"
                        state["halt_reason"] = "EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"])
                        pause_clock(state)
                        _save_state(session_id, state)
                        raise RuntimeError(state["halt_reason"])
            except BaseException:
                if created_wt_path is not None:
                    try:
                        release_worktree_write_lock(str(created_wt_path), session_id, force=False)
                    except Exception:
                        pass
                    remove_isolated_worktree(orig_repo_root, created_wt_path)
                    state["implementation"]["worktree_path"] = None
                    state["implementation"]["worktree_base_commit"] = None
                raise

            if not already_approved_for_dec:
                state["implementation"]["impl_approved_decision_id"] = dec_id
                app_sp, app_role, app_meta = _approval_attribution(state, approval_ref)
                app_entry = append_transcript_entry(
                    session_id,
                    {
                        "speaker": app_sp,
                        "role": app_role,
                        "type": "APPROVAL",
                        "summary": f"구현 진입 승인 (decision {dec_id})",
                        "content": reason or f"Approved entering implement for decision {dec_id}",
                        "reply_to": approval_ref,
                        "evidence": [f"decision:{dec_id}"],
                        "meta": app_meta,
                        "effects": False,
                    },
                )
                state["last_seq"] = app_entry["seq"]
                state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), app_entry["seq"])

            if rev_state.get("rework_pending"):
                state["review"]["rework_pending"] = False
            state["implementation"]["pass_active"] = True
            state["implementation"]["last_known_snapshot"] = snap
            state["writer"] = impl
            state["status"] = "active"
            state["halt_reason"] = None
            resume_clock(state)

        elif new_phase == "review":
            snap = capture_git_snapshot(active_root)
            pre_impl = state["implementation"].get("pre_impl_snapshot")
            allowed = (state.get("implementation") or {}).get("allowed_paths") or []
            if pre_impl and allowed and not allow_drift_override:
                drift_since_pre = detect_drift(pre_impl, snap)
                violations = check_allowed_paths(drift_since_pre["changed_files"], allowed)
                if violations:
                    if state.get("writer"):
                        release_worktree_write_lock(active_root, session_id)
                        state["writer"] = None
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"ALLOWED_PATHS_VIOLATION: implementation modified out-of-scope file(s): {', '.join(violations)}"
                    )
                    pause_clock(state)
                    _save_state(session_id, state)
                    raise RuntimeError(state["halt_reason"])

            # Release write lock before independent review (Section 6.2)
            if state.get("writer"):
                release_worktree_write_lock(active_root, session_id)
                state["writer"] = None
            state["implementation"]["pass_active"] = False
            state["implementation"]["last_known_snapshot"] = snap
            state["review"]["target_snapshot_id"] = snap["snapshot_id"]
            if pre_impl:
                diff_info = compute_meeting_diff(session_id, active_root, pre_impl, snap)
                _write_implementation_report_md(session_id, state, diff_info)
            state["status"] = "active"
            resume_clock(state)

        elif new_phase == "complete":
            if state.get("writer"):
                release_worktree_write_lock(active_root, session_id)
                state["writer"] = None

            if state["mode"] == "full":
                # Verify independent review + reviewer identity + decision binding + scope + snapshot match + observed passing test
                assigned_rev = state.get("reviewer")
                if not assigned_rev or assigned_rev == state.get("implementer"):
                    raise RuntimeError("INDEPENDENT_REVIEW_MISSING: cannot mark complete without independent reviewer")
                rev = state.get("review") or {}
                if rev.get("reviewer") != assigned_rev:
                    raise RuntimeError(
                        f"ASSIGNED_REVIEWER_MISMATCH: review was recorded by {rev.get('reviewer')!r}, expected designated reviewer {assigned_rev!r}"
                    )
                cur_dec_id = (state.get("decision") or {}).get("decision_id")
                if cur_dec_id and rev.get("decision_id") and rev.get("decision_id") != cur_dec_id:
                    raise RuntimeError(
                        f"REVIEW_DECISION_MISMATCH: review bound to {rev.get('decision_id')!r}, current decision is {cur_dec_id!r}"
                    )
                if rev.get("verdict") != "APPROVE" or not rev.get("approved_snapshot_id"):
                    raise RuntimeError(
                        f"REVIEW_NOT_APPROVED: current review verdict is {rev.get('verdict')!r}"
                    )
                cur_snap = capture_git_snapshot(active_root)
                pre_impl = (state.get("implementation") or {}).get("pre_impl_snapshot")
                allowed = (state.get("implementation") or {}).get("allowed_paths") or []
                if pre_impl and allowed and not allow_drift_override:
                    drift_since_pre = detect_drift(pre_impl, cur_snap)
                    violations = check_allowed_paths(drift_since_pre["changed_files"], allowed)
                    if violations:
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"ALLOWED_PATHS_VIOLATION: out-of-scope file(s) present at completion: {', '.join(violations)}"
                        )
                        pause_clock(state)
                        _save_state(session_id, state)
                        raise RuntimeError(state["halt_reason"])
                if cur_snap["snapshot_id"] != rev["approved_snapshot_id"]:
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"POST_REVIEW_DRIFT: worktree changed after review approval "
                        f"({rev['approved_snapshot_id']} -> {cur_snap['snapshot_id']})"
                    )
                    pause_clock(state)
                    _save_state(session_id, state)
                    raise RuntimeError(state["halt_reason"])

                last_test = (state.get("implementation") or {}).get("last_test") or {}
                if last_test.get("status") != "pass":
                    raise RuntimeError(
                        f"TESTS_NOT_PASSED: cannot mark complete with test status={last_test.get('status', 'not_run')!r}"
                    )
                if not last_test.get("observed") or last_test.get("exit_code") != 0:
                    raise RuntimeError(
                        "TESTS_NOT_OBSERVED: full-mode completion requires host-executed `meeting.sh run-test` with exit_code=0"
                    )
                if last_test.get("snapshot_id") != cur_snap["snapshot_id"]:
                    raise RuntimeError(
                        f"TESTS_STALE: passing test was on snapshot {last_test.get('snapshot_id')}, "
                        f"current snapshot is {cur_snap['snapshot_id']}"
                    )

            state["status"] = "completed"
            state["halt_reason"] = None
            pause_clock(state)

        elif new_phase == "paused":
            if state.get("writer"):
                release_worktree_write_lock(active_root, session_id)
                state["writer"] = None
            state["status"] = "paused"
            if reason:
                state["halt_reason"] = reason
            pause_clock(state)

        elif new_phase == "aborted":
            if state.get("writer"):
                release_worktree_write_lock(active_root, session_id)
                state["writer"] = None
            state["status"] = "aborted"
            state["halt_reason"] = reason or "사용자 중단"
            pause_clock(state)

        else:
            # discuss / decide
            if state.get("writer"):
                release_worktree_write_lock(active_root, session_id)
                state["writer"] = None
            state["status"] = "active"
            resume_clock(state)

        state["phase"] = new_phase
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "PHASE_CHANGE",
                "summary": f"단계 전환: {old_phase} -> {new_phase}",
                "content": reason or f"Phase changed from {old_phase} to {new_phase}",
                "evidence": [],
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)

        auto_export_res: dict[str, Any] | None = None
        if new_phase == "complete" and (state.get("config_snapshot") or {}).get("auto_export_to_repo"):
            try:
                auto_export_res = {"ok": True, **export_session_to_repo(session_id)}
            except Exception as exc:
                auto_export_res = {"ok": False, "error": str(exc)}

        out_payload: dict[str, Any] = {
            "old_phase": old_phase,
            "new_phase": new_phase,
            "status": state["status"],
            "writer": state.get("writer"),
            "work_root": work_root(state),
            "entry": committed,
        }
        if auto_export_res is not None:
            out_payload["auto_export"] = auto_export_res
        return out_payload


def pause_session(session_id: str, reason: str = "사용자 일시 중지") -> dict[str, Any]:
    return transition_phase(session_id, "paused", reason=reason)


def _refund_reserved_attempt(state: dict[str, Any], active_call: dict[str, Any]) -> None:
    usage = state["usage"]
    usage["total_calls_attempted"] -= 1
    # Legacy reservations lack the flag. Phase transitions already require clearing active_call.
    if active_call.get("reserved_in_discussion", state["phase"] == "discuss"):
        usage["discussion_calls_attempted"] -= 1
    usage["participants"][active_call["participant"]]["attempts"] -= 1


def recover_session(session_id: str) -> dict[str, Any]:
    """Repair torn JSONL tail, reconcile interrupted active_call without duplicate commit/count, check drift (A07, A14)."""
    with session_lock(session_id):
        repair_info = repair_transcript_tail(session_id)
        state = _load_state(session_id)
        transcript = read_transcript(session_id)
        actions: list[str] = []

        if repair_info.get("repaired"):
            actions.append(f"Quarantined {repair_info['quarantined_count']} corrupt JSONL line(s)")

        # Check isolated worktree presence & reconcile any interrupted apply_intent!
        active_root = work_root(state)
        if state.get("isolation", "inplace") == "worktree":
            impl_st = state.get("implementation") or {}
            wt_p = impl_st.get("worktree_path")
            if wt_p and not Path(wt_p).is_dir():
                state["status"] = "paused"
                state["halt_reason"] = f"WORKTREE_MISSING: registered session worktree not found at {wt_p}"
                pause_clock(state)
                actions.append("Detected missing session worktree; paused session")
            elif impl_st.get("apply_intent") and wt_p and Path(wt_p).is_dir():
                intent = impl_st["apply_intent"]
                base_commit = impl_st.get("worktree_base_commit")
                if base_commit:
                    exported = export_worktree_patch(wt_p, base_commit)
                    pstate = check_patch_apply_state(state["repo_root"], exported["patch_bytes"])
                    if pstate == "already_applied":
                        impl_st["worktree_applied"] = True
                        impl_st["apply_intent"] = None
                        rec_app = append_transcript_entry(
                            session_id,
                            {
                                "speaker": "system",
                                "role": "system",
                                "type": "WORKTREE_APPLIED",
                                "summary": "복구: 중단된 apply-worktree 반영 완료 확인",
                                "content": f"Verified patch {exported['patch_sha256'][:12]} was already applied to {state['repo_root']}; marked worktree_applied=True.",
                                "evidence": [f"patch:{exported['patch_sha256'][:12]}"],
                                "effects": False,
                            },
                        )
                        state["last_seq"] = rec_app["seq"]
                        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), rec_app["seq"])
                        actions.append("Reconciled interrupted apply_intent: patch already applied -> worktree_applied=True")
                    elif pstate == "not_applied":
                        impl_st["apply_intent"] = None
                        actions.append("Reconciled interrupted apply_intent: patch not applied yet -> cleared for retry")
                    else:
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"APPLY_INTENT_UNRESOLVED: interrupted apply (patch {intent.get('patch_sha256', '')[:12]}) "
                            f"neither cleanly reversed nor cleanly applies; inspect repository manually"
                        )
                        pause_clock(state)
                        actions.append("Interrupted apply_intent unresolved; paused for manual inspection")

        # Reconcile transcript ahead of state.last_seq AND replay unapplied speech-act effects idempotently!
        if transcript and int(transcript[-1]["seq"]) > int(state.get("last_seq", 0)):
            state["last_seq"] = int(transcript[-1]["seq"])
            actions.append(f"Synced state.last_seq to {state['last_seq']}")

        effects_wm = int(state.get("effects_applied_seq", 0))
        replayed_seqs: list[int] = []
        for entry in transcript:
            e_seq = int(entry.get("seq", 0))
            if e_seq <= effects_wm:
                continue
            should_replay = entry.get("effects")
            if should_replay is None:
                # Backward compatibility for pre-v0.2 transcripts: replay only speech acts & reviews
                should_replay = entry.get("type") in SPEECH_ACT_TYPES or entry.get("type") == "REVIEW_VERDICT"
            if should_replay:
                _apply_speech_act_effects(session_id, state, entry)
                replayed_seqs.append(e_seq)
            else:
                state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), e_seq)
        if replayed_seqs:
            actions.append(f"Replayed unapplied speech-act effects idempotently for seq(s): {replayed_seqs}")

        ac = state.get("active_call")
        if ac:
            pid = ac.get("pid")
            host_pid = ac.get("host_pid")
            if is_pid_alive(pid):
                return {
                    "session_id": session_id,
                    "in_progress": True,
                    "active_call": ac,
                    "actions": actions,
                    "message": f"Active call pid={pid} is still running; wait or terminate before resuming",
                }
            if host_pid and host_pid != os.getpid() and is_pid_alive(host_pid):
                return {
                    "session_id": session_id,
                    "in_progress": True,
                    "active_call": ac,
                    "actions": actions,
                    "message": f"Invocation {ac.get('invocation_id')} is still owned by live host pid={host_pid}; wait before recovering",
                }

            inv_id = ac.get("invocation_id")
            participant = ac.get("participant")
            matched = None
            for entry in reversed(transcript):
                if entry.get("invocation_id") == inv_id:
                    matched = entry
                    break

            if matched is not None:
                # Crash happened AFTER transcript append, BEFORE state save!
                p_state = state["participants"][participant]
                meta = matched.get("meta") or {}
                if meta.get("native_session_id"):
                    p_state["native_session_id"] = meta["native_session_id"]
                    p_state["needs_recovery"] = False
                deliv = int(ac.get("delivered_up_to_seq", p_state["cursor"]))
                if ac.get("truncated_remaining", 0) == 0 and int(matched["seq"]) == int(ac.get("upper_seq", 0)) + 1:
                    p_state["cursor"] = max(int(p_state["cursor"]), int(matched["seq"]))
                else:
                    p_state["cursor"] = max(int(p_state["cursor"]), deliv)
                deliv_k = int(ac.get("delivered_knowledge_seq", p_state.get("knowledge_cursor", 0)))
                p_state["knowledge_cursor"] = max(int(p_state.get("knowledge_cursor", 0)), deliv_k)

                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=True,
                    elapsed_seconds=float(meta.get("elapsed_seconds", 0.0)),
                    prompt_bytes=int(ac.get("prompt_bytes", 0)),
                    token_report=meta.get("token_report"),
                    native_session_id=p_state.get("native_session_id"),
                )
                actions.append(
                    f"Reconciled already-committed invocation {inv_id} (#{matched['seq']}) without duplicate commit or usage"
                )
            else:
                if pid is None:
                    _refund_reserved_attempt(state, ac)
                    note = "Spawn was unconfirmed. Refunded the reservation and preserved the cursor."
                else:
                    elapsed = max(0.0, time.time() - float(ac.get("started_epoch", time.time())))
                    record_call_usage(
                        state,
                        invocation_id=inv_id,
                        participant=participant,
                        succeeded=False,
                        elapsed_seconds=elapsed,
                        prompt_bytes=int(ac.get("prompt_bytes", 0)),
                        token_report=None,
                    )
                    note = "Process terminated before committing transcript entry. Preserved the cursor."
                write_diagnostic_log(
                    session_id,
                    "interrupted-call",
                    {
                        "invocation_id": inv_id,
                        "participant": participant,
                        "mode": ac.get("mode"),
                        "pid": pid,
                        "spawn_unconfirmed": pid is None,
                        "note": note,
                    },
                )
                actions.append(f"Interrupted invocation {inv_id} ({participant}). {note}")

                # If interrupted write call modified working tree, hold writes for user inspection!
                if ac.get("mode") == "write" and Path(active_root).is_dir():
                    cur_snap = capture_git_snapshot(active_root)
                    pre_snap_id = ac.get("pre_turn_snapshot_id")
                    if pre_snap_id and cur_snap["snapshot_id"] != pre_snap_id:
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"PARTIAL_WRITE_RECOVERY_REQUIRED: interrupted write call {inv_id} altered worktree "
                            f"({pre_snap_id} -> {cur_snap['snapshot_id']}); inspect diff before resuming writes"
                        )
                        pause_clock(state)
                        actions.append("Detected partial write after crash; paused writes for user inspection")

            state["active_call"] = None
            update_worktree_lock_pid(active_root, session_id, None, None, expected_invocation_id=inv_id)

        # Check stale worktree lock
        if Path(active_root).is_dir():
            wt_lock = inspect_worktree_lock(active_root)
            if wt_lock and wt_lock.get("session_id") == session_id and wt_lock.get("owner_pid") and not wt_lock.get("owner_pid_alive"):
                update_worktree_lock_pid(active_root, session_id, None, None)
                actions.append("Cleared stale writer PID on worktree lock")

            # Check external drift against last_known_snapshot
            cur_snap = capture_git_snapshot(active_root)
            last_known = (state.get("implementation") or {}).get("last_known_snapshot")
            drift = detect_drift(last_known, cur_snap) if last_known else {"drifted": False, "reasons": []}
        else:
            drift = {"drifted": True, "reasons": [f"Active worktree missing: {active_root}"]}

        _save_state(session_id, state)
        return {
            "session_id": session_id,
            "in_progress": False,
            "repaired_transcript": repair_info,
            "actions": actions,
            "drift": drift,
            "status": state["status"],
            "halt_reason": state.get("halt_reason"),
            "last_seq": state["last_seq"],
        }


def resume_session(
    session_id: str,
    agy_conversation_id: str | None = None,
    force_rebind: bool = False,
    *,
    host: str | None = None,
    host_conversation_id: str | None = None,
) -> dict[str, Any]:
    """Verify the host binding and recovery state before resuming an existing session."""
    if host is not None and host != session_host(_load_state(session_id)):
        raise ValueError("HOST_IMMUTABLE: resume cannot change the interactive host")
    rec = recover_session(session_id)
    if rec.get("in_progress"):
        return rec

    with session_lock(session_id):
        state = _load_state(session_id)
        bound_host = session_host(state)
        conversation_id = host_conversation_id or agy_conversation_id
        existing = state.get("host_conversation_id", state.get("agy_conversation_id"))
        if conversation_id and existing and conversation_id != existing and not force_rebind:
            mismatch = "AGY_CONVERSATION_MISMATCH" if bound_host == DEFAULT_HOST else "HOST_CONVERSATION_MISMATCH"
            raise RuntimeError(
                f"{mismatch}: session {session_id} is bound to {bound_host} conversation {existing}, "
                f"not {conversation_id}. Switch to that conversation or pass --force-rebind if it was lost."
            )
        if conversation_id and (not existing or force_rebind):
            state["host_conversation_id"] = conversation_id
            if bound_host == DEFAULT_HOST:
                state["agy_conversation_id"] = conversation_id

        halt = state.get("halt_reason") or ""
        availability_halt = halt.startswith(("AUTH_EXPIRED (", "QUOTA_EXCEEDED (", "CLI_UNAVAILABLE ("))
        if state["status"] == "paused" and (not halt or availability_halt):
            state["status"] = "active"
            state["halt_reason"] = None
            resume_clock(state)
        elif state["status"] == "active":
            resume_clock(state)

        _save_state(session_id, state)
        transcript = read_transcript(session_id)
        nxt = compute_next_turn(state, transcript)
        return {
            "session_id": session_id,
            "title": state["title"],
            "repo_root": state["repo_root"],
            "host": bound_host,
            "configured_participants": list(session_participants(state)),
            "phase": state["phase"],
            "status": state["status"],
            "halt_reason": state.get("halt_reason"),
            "last_seq": state["last_seq"],
            "participants": state["participants"],
            "recovery": rec,
            "next_turn": nxt,
        }


def replace_participant_session(session_id: str, participant: str, reason: str) -> dict[str, Any]:
    """Mark a participant's native CLI session for clean replacement using session summary + delta (A08)."""
    with session_lock(session_id):
        state = _load_state(session_id)
        _validate_sub_cli(state, participant, "replace", active=False)
        p = state["participants"][participant]
        old_sid = p.get("native_session_id")
        old_gen = int(p.get("session_generation", 1))
        p.setdefault("replaced_history", []).append(
            {
                "generation": old_gen,
                "old_session_id": old_sid,
                "reason": reason,
                "replaced_at": utc_now(),
                "recovery_cursor": int(state.get("summary_watermark_seq", 0)),
            }
        )
        p["native_session_id"] = None
        p["session_generation"] = old_gen + 1
        p["needs_recovery"] = True

        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "RECOVERY",
                "summary": f"{participant} 네이티브 세션 교체 (gen {old_gen} -> {old_gen + 1})",
                "content": f"Reason: {reason}. Roundtable ID {session_id} preserved; next call will rehydrate from summary + delta.",
                "evidence": [f"summary_watermark:#{state.get('summary_watermark_seq', 0)}"],
            },
        )
        state["last_seq"] = committed["seq"]
        _save_state(session_id, state)
        return {
            "participant": participant,
            "old_session_id": old_sid,
            "new_generation": p["session_generation"],
            "recovery_cursor": int(state.get("summary_watermark_seq", 0)),
            "entry": committed,
        }


def override_limit(
    session_id: str,
    limit_name: str,
    new_value: int,
    reason: str,
    user_approved: bool,
) -> dict[str, Any]:
    if not user_approved:
        raise RuntimeError("USER_APPROVAL_REQUIRED: pass --user-approved to override operational limits")
    if limit_name not in DEFAULT_LIMITS:
        raise ValueError(f"Unknown limit: {limit_name}. Valid: {sorted(DEFAULT_LIMITS)}")
    if new_value < 1:
        raise ValueError("Limit value must be >= 1")
    with session_lock(session_id):
        state = _load_state(session_id)
        old_val = state["limits"][limit_name]
        state["limits"][limit_name] = int(new_value)
        rec = {
            "limit": limit_name,
            "old_value": old_val,
            "new_value": int(new_value),
            "reason": reason,
            "ts": utc_now(),
        }
        state.setdefault("limit_overrides", []).append(rec)
        # Clear halt_reason if user just raised a limit and wants to resume
        if state.get("status") == "paused" and state.get("halt_reason"):
            state["status"] = "active"
            state["halt_reason"] = None
            resume_clock(state)
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "user",
                "role": "user",
                "type": "BUDGET_OVERRIDE",
                "summary": f"한도 조정: {limit_name} {old_val} -> {new_value}",
                "content": reason,
                "evidence": [],
            },
        )
        state["last_seq"] = committed["seq"]
        _save_state(session_id, state)
        return {"override": rec, "entry": committed, "limits": state["limits"]}


def update_summary(session_id: str, content: str, watermark_seq: int | None = None) -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        wm = int(watermark_seq) if watermark_seq is not None else int(state["last_seq"])
        spath = session_dir(session_id) / "summary.md"
        header = f"# Roundtable Summary ({session_id})\n\n- **Watermark**: #{wm}\n- **Updated**: {utc_now()}\n\n"
        atomic_write_text(spath, header + redact_secrets(content.strip()) + "\n")
        state["summary_watermark_seq"] = wm
        _save_state(session_id, state)
        return {"summary_path": str(spath), "watermark_seq": wm}


def add_knowledge(session_id: str, fact: str, source: str = "host") -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        added = _add_knowledge_entries(state, session_id, [fact], source)
        _save_state(session_id, state)
        return {
            "knowledge_path": str(session_dir(session_id) / "knowledge.md"),
            "added": added,
            "total_entries": len(state.get("knowledge_entries") or []),
        }


def snapshot_action(session_id: str, kind: str = "check") -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        active_root = work_root(state)
        snap = capture_git_snapshot(active_root)
        last_known = (state.get("implementation") or {}).get("last_known_snapshot")
        drift = detect_drift(last_known, snap) if last_known else {"drifted": False, "reasons": []}
        diff_info = None
        pre_impl = (state.get("implementation") or {}).get("pre_impl_snapshot")
        if pre_impl:
            diff_info = compute_meeting_diff(session_id, active_root, pre_impl, snap)
        elif state.get("mode") == "review" and state.get("review_base_commit"):
            diff_info = compute_ref_diff(active_root, state["review_base_commit"], snap)

        if kind == "baseline":
            atomic_write_json(baseline_path(session_id), snap)
            state["baseline_snapshot_id"] = snap["snapshot_id"]
            state["implementation"]["last_known_snapshot"] = snap
            _save_state(session_id, state)
        elif kind == "pre_impl":
            if pre_impl is not None:
                raise RuntimeError(
                    "PRE_IMPL_IMMUTABLE: pre_impl_snapshot is already fixed for this implementation cycle"
                )
            state["implementation"]["pre_impl_snapshot"] = snap
            state["implementation"]["last_known_snapshot"] = snap
            save_pre_impl_file_copies(session_id, active_root, snap)
            _save_state(session_id, state)
        elif kind == "post_impl":
            allowed = (state.get("implementation") or {}).get("allowed_paths") or []
            violations: list[str] = []
            if pre_impl and allowed:
                drift_from_pre = detect_drift(pre_impl, snap)
                violations = check_allowed_paths(drift_from_pre["changed_files"], allowed)
            if violations:
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"ALLOWED_PATHS_VIOLATION: host implementation modified out-of-scope file(s): {', '.join(violations)}"
                )
                pause_clock(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])
            state["implementation"]["last_known_snapshot"] = snap
            if pre_impl and diff_info:
                _write_implementation_report_md(session_id, state, diff_info)
            _save_state(session_id, state)
        elif kind == "review_target":
            allowed = (state.get("implementation") or {}).get("allowed_paths") or []
            violations = []
            if pre_impl and allowed:
                drift_from_pre = detect_drift(pre_impl, snap)
                violations = check_allowed_paths(drift_from_pre["changed_files"], allowed)
            if violations:
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"ALLOWED_PATHS_VIOLATION: cannot publish review target with out-of-scope file(s): {', '.join(violations)}"
                )
                pause_clock(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])
            state["implementation"]["last_known_snapshot"] = snap
            state["review"]["target_snapshot_id"] = snap["snapshot_id"]
            if pre_impl and diff_info:
                _write_implementation_report_md(session_id, state, diff_info)
            _save_state(session_id, state)

        return {"kind": kind, "work_root": active_root, "snapshot": snap, "drift": drift, "meeting_diff": diff_info}


def delete_session(session_id: str, user_approved: bool) -> dict[str, Any]:
    if not user_approved:
        raise RuntimeError("USER_APPROVAL_REQUIRED: pass --user-approved to delete a roundtable session")
    with session_lock(session_id):
        sdir = session_dir(session_id)
        if not sdir.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        st = _load_state(session_id)
        ac = st.get("active_call")
        if ac is not None:
            pid = ac.get("pid")
            host_pid = ac.get("host_pid")
            if pid is None:
                raise RuntimeError(
                    f"CALL_IN_PROGRESS: invocation {ac.get('invocation_id')} is pending spawn; wait or run recover before deleting"
                )
            if is_pid_alive(pid) or (host_pid and host_pid != os.getpid() and is_pid_alive(host_pid)):
                raise RuntimeError(
                    f"CALL_IN_PROGRESS: cannot delete session while {ac.get('participant')} (pid={pid}) is running"
                )
            raise RuntimeError(
                f"RECOVERY_REQUIRED: stale active_call ({ac.get('invocation_id')}) exists; run recover before deleting"
            )
        active_root = work_root(st)
        for root_cand in {st["repo_root"], active_root}:
            if not root_cand or not Path(root_cand).exists():
                continue
            wt_lock = inspect_worktree_lock(root_cand)
            if wt_lock and wt_lock.get("session_id") == session_id:
                if wt_lock.get("owner_pid") and wt_lock.get("owner_pid_alive"):
                    raise RuntimeError(
                        f"WRITER_PROCESS_ACTIVE: cannot delete session while writer pid={wt_lock.get('owner_pid')} is alive"
                    )
                locker_pid = wt_lock.get("locker_pid")
                if locker_pid and locker_pid != os.getpid() and is_pid_alive(locker_pid):
                    raise RuntimeError(
                        f"WRITER_PROCESS_ACTIVE: cannot delete session while lock holder pid={locker_pid} is alive"
                    )
                release_worktree_write_lock(root_cand, session_id, force=False)
        # Cleanly unlink registered git worktree before removing session directory!
        wt_path = (st.get("implementation") or {}).get("worktree_path")
        if wt_path:
            remove_isolated_worktree(st["repo_root"], Path(wt_path))
        shutil.rmtree(sdir)
        return {"deleted": session_id, "note": "Local roundtable session deleted; CLI-native histories untouched."}


def _build_handoff_for_invocation(
    session_id: str,
    state: dict[str, Any],
    role: str,
    snapshot_id: str | None,
) -> dict[str, Any] | None:
    if role == "reviewer":
        active_root = work_root(state)
        cur_snap = capture_git_snapshot(active_root)
        if snapshot_id and snapshot_id != cur_snap["snapshot_id"]:
            raise RuntimeError(
                f"SNAPSHOT_MISMATCH: requested review snapshot {snapshot_id} does not match current worktree {cur_snap['snapshot_id']}"
            )
        target_snap = (state.get("review") or {}).get("target_snapshot_id")
        if target_snap and target_snap != cur_snap["snapshot_id"]:
            raise RuntimeError(
                f"SNAPSHOT_MISMATCH: review target snapshot {target_snap} does not match current worktree {cur_snap['snapshot_id']}"
            )
        pre_impl = (state.get("implementation") or {}).get("pre_impl_snapshot")
        if pre_impl is not None:
            diff_info = compute_meeting_diff(session_id, active_root, pre_impl, cur_snap)
        elif state.get("mode") == "review" and state.get("review_base_commit"):
            diff_info = compute_ref_diff(active_root, state["review_base_commit"], cur_snap)
        else:
            diff_info = compute_meeting_diff(session_id, active_root, read_json(baseline_path(session_id)), cur_snap)
        return redact_secrets_deep(
            {
                "decision_id": (state.get("decision") or {}).get("decision_id"),
                "work_root": active_root,
                "baseline_snapshot_id": diff_info["baseline_snapshot_id"],
                "target_snapshot_id": cur_snap["snapshot_id"],
                "meeting_changed_files": diff_info["meeting_changed_files"],
                "overlapping_with_user_baseline": diff_info["overlapping_with_user_baseline"],
                "new_untracked_files": diff_info["new_untracked_files"],
                "binary_files": diff_info["binary_files"],
                "symlink_files": diff_info.get("symlink_files") or [],
                "last_test": (state.get("implementation") or {}).get("last_test"),
                "meeting_diff": diff_info["diff_text"],
                "diff_truncated": diff_info["diff_truncated"],
            }
        )
    if role == "implementer" and state.get("decision"):
        return redact_secrets_deep(
            {
                "decision": state["decision"],
                "work_root": work_root(state),
                "allowed_paths": (state.get("implementation") or {}).get("allowed_paths") or [],
                "last_review": (state.get("review") or {}).get("history", [])[-1:] or [],
            }
        )
    return None


def invoke_participant(
    session_id: str,
    participant: str,
    role: str,
    mode: str = "read-only",
    task: str = "",
    allowed_paths: list[str] | None = None,
    snapshot_id: str | None = None,
    model: str | None = None,
    effort: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """Host-only invocation of Codex or Claude Code with full safety, budget, and idempotency guarantees."""
    if os.environ.get("ROUNDTABLE_SUBCLI") == "1":
        raise RuntimeError("RECURSIVE_INVOCATION_FORBIDDEN: sub-CLIs may never invoke roundtable sub-CLIs")
    if role not in ("participant", "moderator", "implementer", "reviewer"):
        raise ValueError(f"Invalid sub-CLI role: {role}")
    if mode not in ("read-only", "write"):
        raise ValueError(f"Invalid mode: {mode}")

    # Enforce read-only unless explicitly in implement phase as assigned implementer
    if role != "implementer" and mode != "read-only":
        raise RuntimeError(f"PERMISSION_DENIED: role={role} must run in read-only mode")

    retry_count = 0
    warnings: list[str] = []

    while True:
        # Phase 1: pre-flight validation, prompt assembly, and pre-call attempt registration
        with session_lock(session_id):
            state = _load_state(session_id)
            _validate_sub_cli(state, participant, "invoke")
            validate_configured_state_root(state["repo_root"], require_initialized=True)
            transcript = read_transcript(session_id)
            active_root = work_root(state)

            if state.get("active_call"):
                ac = state["active_call"]
                if is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid")):
                    raise RuntimeError(f"CALL_IN_PROGRESS: {ac.get('participant')} pid={ac.get('pid')} is running")
                raise RuntimeError("RECOVERY_REQUIRED: run `meeting.sh recover` before starting a new call")

            if state["status"] != "active":
                raise RuntimeError(
                    f"SESSION_NOT_ACTIVE: status={state['status']}, halt_reason={state.get('halt_reason')}"
                )

            if role == "reviewer":
                if state["phase"] != "review":
                    raise RuntimeError(f"REVIEW_FORBIDDEN_IN_PHASE: phase is {state['phase']}, expected review")
                if state.get("implementer") == participant:
                    raise RuntimeError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot be invoked as reviewer")
                if state.get("reviewer") and state.get("reviewer") != participant:
                    raise RuntimeError(
                        f"ASSIGNED_REVIEWER_MISMATCH: designated reviewer is {state.get('reviewer')!r}, not {participant!r}"
                    )

            decision_allowed = list((state.get("implementation") or {}).get("allowed_paths") or [])
            # Always validate configured and requested scope rules BEFORE reserving/spawning!
            validate_allowed_paths(decision_allowed)
            if allowed_paths:
                validate_allowed_paths(list(allowed_paths))
            if allowed_paths and decision_allowed:
                widened = is_allowed_paths_subset(list(allowed_paths), decision_allowed)
                if widened:
                    raise RuntimeError(
                        f"ALLOWED_PATHS_WIDENING_FORBIDDEN: requested allowed_paths widen beyond decision scope: {', '.join(widened)}"
                    )
                eff_allowed_paths = list(allowed_paths)
            else:
                eff_allowed_paths = list(allowed_paths or decision_allowed)
            pre_turn_snapshot: dict[str, Any] | None = None

            if mode == "write":
                if state["phase"] != "implement":
                    raise RuntimeError(f"WRITE_FORBIDDEN_IN_PHASE: phase is {state['phase']}, expected implement")
                if state.get("implementer") != participant or state.get("writer") != participant:
                    raise RuntimeError(
                        f"SINGLE_WRITER_VIOLATION: writer is {state.get('writer')!r}, not {participant!r}"
                    )
                active_blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]
                if active_blocks:
                    raise RuntimeError(f"UNRESOLVED_BLOCK: BLOCK #{active_blocks[0]['seq']} must be resolved first")

                # Verify no external/user drift before writing (A06)
                pre_turn_snapshot = capture_git_snapshot(active_root)
                last_known = (state.get("implementation") or {}).get("last_known_snapshot")
                if last_known:
                    drift = detect_drift(last_known, pre_turn_snapshot)
                    if drift["drifted"]:
                        state["status"] = "paused"
                        state["halt_reason"] = "EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"])
                        pause_clock(state)
                        _save_state(session_id, state)
                        raise RuntimeError(state["halt_reason"])

                acquire_worktree_write_lock(active_root, session_id, participant)

            preflight = check_preflight_budgets(state, participant, state["phase"])
            if not preflight["allowed"]:
                reason = "; ".join(preflight["reasons"])
                state["status"] = "paused"
                state["halt_reason"] = reason
                pause_clock(state)
                _save_state(session_id, state)
                return {
                    "ok": False,
                    "blocked_by_budget": True,
                    "error_type": "BUDGET_EXHAUSTED",
                    "error_message": reason,
                    "preflight": preflight,
                    "warnings": warnings,
                }

            handoff = _build_handoff_for_invocation(session_id, state, role, snapshot_id)
            prompt_pkg = build_participant_prompt(
                state=state,
                transcript=transcript,
                participant=participant,
                role=role,
                mode=mode,
                task=task,
                allowed_paths=eff_allowed_paths if mode == "write" else None,
                handoff_context=handoff,
                active_repo_root=active_root,
            )

            eff_model = model or (state.get("participant_models") or {}).get(participant)
            eff_effort = effort or (state.get("participant_efforts") or {}).get(participant)
            if eff_model is not None:
                eff_model = validate_model_name(participant, eff_model)
            if eff_effort is not None:
                eff_effort = validate_effort_level(participant, eff_effort)

            if dry_run:
                return {
                    "ok": True,
                    "dry_run": True,
                    "participant": participant,
                    "role": role,
                    "mode": mode,
                    "model": eff_model,
                    "effort": eff_effort,
                    "work_root": active_root,
                    "native_session_id": state["participants"][participant].get("native_session_id"),
                    "preflight": preflight,
                    "prompt_package": prompt_pkg,
                }

            inv_id = f"inv-{uuid.uuid4().hex[:12]}"
            reserved_in_discussion = state["phase"] == "discuss"
            state["usage"]["total_calls_attempted"] += 1
            if reserved_in_discussion:
                state["usage"]["discussion_calls_attempted"] += 1
            state["usage"]["participants"][participant]["attempts"] += 1

            native_sid = (
                None
                if state["participants"][participant].get("needs_recovery")
                else state["participants"][participant].get("native_session_id")
            )
            generation = int(state["participants"][participant].get("session_generation", 1))
            timeout_sec = max(1, int(preflight["effective_call_timeout_seconds"]))

            state["active_call"] = {
                "invocation_id": inv_id,
                "participant": participant,
                "role": role,
                "mode": mode,
                "task": prompt_pkg["task"] or role,
                "work_root": active_root,
                "started_at": utc_now(),
                "started_epoch": unix_now(),
                "host_pid": os.getpid(),
                "pid": None,
                "reserved_in_discussion": reserved_in_discussion,
                "prompt_bytes": prompt_pkg["prompt_bytes"],
                "upper_seq": prompt_pkg["upper_seq"],
                "delivered_up_to_seq": prompt_pkg["delivered_up_to_seq"],
                "delivered_knowledge_seq": prompt_pkg["delivered_knowledge_seq"],
                "truncated_remaining": prompt_pkg["truncated_remaining"],
                "pre_turn_snapshot_id": pre_turn_snapshot["snapshot_id"] if pre_turn_snapshot else None,
            }
            _save_state(session_id, state)

        # Phase 2: spawn sub-CLI outside session lock so read-only status.sh works mid-call!
        spawn_confirmed = False

        def _record_pid(pid: int) -> None:
            nonlocal spawn_confirmed
            spawn_confirmed = True
            with session_lock(session_id):
                st = _load_state(session_id)
                ac_now = st.get("active_call")
                if not ac_now or ac_now.get("invocation_id") != inv_id:
                    raise RuntimeError(
                        f"INVOCATION_OWNERSHIP_LOST: reservation {inv_id} was cleared or replaced before PID {pid} registered"
                    )
                ac_now["pid"] = pid
                _save_state(session_id, st)
            if mode == "write":
                update_worktree_lock_pid(active_root, session_id, pid, inv_id)

        def _record_activity(activity: dict[str, Any]) -> None:
            try:
                with session_lock(session_id, timeout_sec=0.05):
                    st = _load_state(session_id)
                    call = st.get("active_call") or {}
                    if call.get("invocation_id") != inv_id:
                        return
                    event = {**activity, "ts": utc_now(), "participant": participant, "invocation_id": inv_id}
                    append_live_event(session_id, event)
                    call["last_activity"] = event
                    atomic_write_json(state_path(session_id), st)
            except (OSError, TimeoutError):
                # Optional activity must not fail or prolong the underlying turn.
                return

        try:
            result = run_sub_cli(
                participant=participant,
                repo_root=active_root,
                mode=mode,
                prompt_text=prompt_pkg["prompt"],
                timeout_seconds=timeout_sec,
                native_session_id=native_sid,
                model=eff_model,
                effort=eff_effort,
                on_spawn=_record_pid,
                on_event=_record_activity,
            )
        except BaseException:
            # Clean up active_call and lock PID ONLY if we still own inv_id!
            with session_lock(session_id):
                st_cleanup = _load_state(session_id)
                ac_cleanup = st_cleanup.get("active_call")
                if ac_cleanup and ac_cleanup.get("invocation_id") == inv_id:
                    st_cleanup["active_call"] = None
                    if spawn_confirmed:
                        record_call_usage(
                            st_cleanup,
                            invocation_id=inv_id,
                            participant=participant,
                            succeeded=False,
                            elapsed_seconds=0.0,
                            prompt_bytes=prompt_pkg["prompt_bytes"],
                            token_report=None,
                            native_session_id=native_sid,
                            is_retry=(retry_count > 0),
                        )
                    else:
                        _refund_reserved_attempt(st_cleanup, ac_cleanup)
                    _save_state(session_id, st_cleanup)
                    if mode == "write":
                        update_worktree_lock_pid(active_root, session_id, None, None, expected_invocation_id=inv_id)
            raise

        # Phase 3: validate ownership & post-conditions, commit transcript FIRST, then update state atomically
        with session_lock(session_id):
            state = _load_state(session_id)
            ac_now = state.get("active_call")
            if not ac_now or ac_now.get("invocation_id") != inv_id:
                raise RuntimeError(
                    f"INVOCATION_OWNERSHIP_LOST: reservation {inv_id} was cleared or replaced before finalization"
                )
            if mode == "write":
                update_worktree_lock_pid(active_root, session_id, None, None, expected_invocation_id=inv_id)

            if result["ok"]:
                speech_act = result["speech_act"]
                extracted_sid = result.get("native_session_id") or native_sid
                token_report = result.get("usage")
                path_violations: list[str] = []
                post_snap: dict[str, Any] | None = None

                if mode == "write" and pre_turn_snapshot is not None:
                    post_snap = capture_git_snapshot(active_root)
                    drift_after = detect_drift(pre_turn_snapshot, post_snap)
                    if eff_allowed_paths:
                        path_violations = check_allowed_paths(drift_after["changed_files"], eff_allowed_paths)
                    # Only advance last_known_snapshot if write stayed within allowed_paths!
                    if not path_violations:
                        state["implementation"]["last_known_snapshot"] = post_snap

                # Validate decision/review invariants BEFORE committing to transcript.jsonl!
                try:
                    _validate_target(state, speech_act.get("target"))
                    _validate_decision_and_review(
                        state,
                        participant,
                        speech_act["type"],
                        speech_act.get("decision"),
                        speech_act.get("review"),
                    )
                except (ValueError, RuntimeError) as exc:
                    record_call_usage(
                        state,
                        invocation_id=inv_id,
                        participant=participant,
                        succeeded=False,
                        elapsed_seconds=result["elapsed_seconds"],
                        prompt_bytes=prompt_pkg["prompt_bytes"],
                        token_report=token_report,
                        native_session_id=extracted_sid,
                        is_retry=(retry_count > 0),
                    )
                    if extracted_sid:
                        state["participants"][participant]["native_session_id"] = extracted_sid
                    state["active_call"] = None
                    if path_violations:
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"ALLOWED_PATHS_VIOLATION: {participant} modified out-of-scope file(s): {', '.join(path_violations)} "
                            f"(and policy error: {exc})"
                        )
                        pause_clock(state)
                    elif "SNAPSHOT_MISMATCH" in str(exc):
                        state["status"] = "paused"
                        state["halt_reason"] = str(exc)
                        pause_clock(state)
                    warnings.extend(check_80pct_warnings(state))
                    _save_state(session_id, state)
                    return {
                        "ok": False,
                        "invocation_id": inv_id,
                        "participant": participant,
                        "error_type": "POLICY_VALIDATION_FAILED",
                        "error_message": str(exc),
                        "task_truncated": prompt_pkg["task_truncated"],
                        "path_violations": path_violations,
                        "cursor": state["participants"][participant]["cursor"],
                        "status": state["status"],
                        "halt_reason": state.get("halt_reason"),
                        "warnings": warnings,
                    }

                entry_payload: dict[str, Any] = {
                    "invocation_id": inv_id,
                    "speaker": participant,
                    "role": role,
                    "session_generation": generation,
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
                    "review": redact_secrets_deep(speech_act.get("review")),
                    "decision": redact_secrets_deep(speech_act.get("decision")),
                    "effects": True,
                    "meta": {
                        "native_session_id": extracted_sid,
                        "elapsed_seconds": result["elapsed_seconds"],
                        "prompt_bytes": prompt_pkg["prompt_bytes"],
                        "call_kind": prompt_pkg["call_kind"],
                        "token_report": token_report,
                        "path_violations": path_violations,
                    },
                }

                # Commit to transcript.jsonl FIRST (source of truth for crash recovery!)
                committed = append_transcript_entry(session_id, entry_payload)
                state["last_seq"] = committed["seq"]

                # Confirm native session ID and advance cursors ONLY after successful invocation!
                p_state = state["participants"][participant]
                if extracted_sid:
                    p_state["native_session_id"] = extracted_sid
                    p_state["needs_recovery"] = False

                if (
                    prompt_pkg["truncated_remaining"] == 0
                    and not prompt_pkg.get("single_entry_truncated")
                    and int(committed["seq"]) == int(prompt_pkg["upper_seq"]) + 1
                ):
                    p_state["cursor"] = int(committed["seq"])
                else:
                    p_state["cursor"] = max(int(p_state["cursor"]), int(prompt_pkg["delivered_up_to_seq"]))
                p_state["knowledge_cursor"] = max(
                    int(p_state.get("knowledge_cursor", 0)),
                    int(prompt_pkg.get("delivered_knowledge_seq", 0)),
                )

                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=True,
                    elapsed_seconds=result["elapsed_seconds"],
                    prompt_bytes=prompt_pkg["prompt_bytes"],
                    token_report=token_report,
                    native_session_id=extracted_sid,
                    is_retry=(retry_count > 0),
                )

                _apply_speech_act_effects(session_id, state, committed)
                state["active_call"] = None

                warnings.extend(check_80pct_warnings(state))

                if path_violations:
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"ALLOWED_PATHS_VIOLATION: {participant} modified out-of-scope file(s): {', '.join(path_violations)}"
                    )
                    pause_clock(state)

                tb = (state.get("token_budgets") or {}).get(participant)
                if tb:
                    spent = get_participant_total_tokens(state["usage"]["participants"][participant])
                    if spent >= int(tb["max_tokens"]):
                        warnings.append(
                            f"{participant} 토큰 예산 도달 ({spent:,}/{int(tb['max_tokens']):,}) — 다음 호출 중단 예정"
                        )
                    elif tb.get("strict") and state["usage"]["participants"][participant]["tokens"]["unmeasured_calls"] > 0:
                        warnings.append(
                            f"{participant} 필수 토큰 예산 설정 상태에서 미측정 호출 발생 — 다음 자동 호출 보류 예정"
                        )

                _save_state(session_id, state)
                return {
                    "ok": True,
                    "invocation_id": inv_id,
                    "participant": participant,
                    "native_session_id": extracted_sid,
                    "cursor": p_state["cursor"],
                    "knowledge_cursor": p_state["knowledge_cursor"],
                    "delivered_up_to_seq": prompt_pkg["delivered_up_to_seq"],
                    "truncated_remaining": prompt_pkg["truncated_remaining"],
                    "task_truncated": prompt_pkg["task_truncated"],
                    "entry": committed,
                    "path_violations": path_violations,
                    "warnings": warnings,
                    "usage": state["usage"]["participants"][participant],
                }

            # Failure path: never advance cursor, never commit normal speech act!
            err_type = result.get("error_type") or "CLI_ERROR"
            err_msg = result.get("error_message") or "Unknown CLI error"
            spawned = result.get("spawned") is not False
            remediation_hint = None if spawned else PRE_LAUNCH_REMEDIATION_HINT
            if spawned:
                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=False,
                    elapsed_seconds=result.get("elapsed_seconds", 0.0),
                    prompt_bytes=prompt_pkg["prompt_bytes"],
                    token_report=result.get("usage"),
                    native_session_id=native_sid,
                    is_retry=(retry_count > 0),
                )
            else:
                _refund_reserved_attempt(state, ac_now)
            log_path = write_diagnostic_log(
                session_id,
                f"invoke-error-{participant}",
                {
                    "invocation_id": inv_id,
                    "participant": participant,
                    "mode": mode,
                    "error_type": err_type,
                    "error_message": err_msg,
                    "spawned": spawned,
                    "remediation_hint": remediation_hint,
                    "returncode": result.get("returncode"),
                    "stderr": result.get("stderr_redacted", ""),
                    "cursor_preserved": state["participants"][participant]["cursor"],
                },
            )
            state["active_call"] = None
            if spawned:
                warnings.extend(check_80pct_warnings(state))

            if err_type == "SESSION_NOT_FOUND":
                state["participants"][participant]["needs_recovery"] = True
            elif err_type in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE"):
                state["status"] = "paused"
                state["halt_reason"] = f"{err_type} ({participant}): {err_msg}"
                pause_clock(state)

            if mode == "write" and pre_turn_snapshot is not None:
                cur_snap = capture_git_snapshot(active_root)
                if cur_snap["snapshot_id"] != pre_turn_snapshot["snapshot_id"]:
                    drift_fail = detect_drift(pre_turn_snapshot, cur_snap)
                    fail_violations = check_allowed_paths(drift_fail["changed_files"], eff_allowed_paths) if eff_allowed_paths else []
                    viol_suffix = f"; ALLOWED_PATHS_VIOLATION: {', '.join(fail_violations)}" if fail_violations else ""
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"PARTIAL_WRITE_AFTER_FAILURE: {participant} failed ({err_type}) after modifying worktree "
                        f"({pre_turn_snapshot['snapshot_id']} -> {cur_snap['snapshot_id']}){viol_suffix}; inspect diff before resuming"
                    )
                    pause_clock(state)

            _save_state(session_id, state)
            can_degrade = (
                participant in SUB_CLIS
                and participant != state.get("moderator")
                and len(active_participants(state)) > 2
                and err_type in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE", "CLI_ERROR", "SCHEMA_VALIDATION_FAILED")
            )
            last_error = {
                "ok": False,
                "invocation_id": inv_id,
                "participant": participant,
                "error_type": err_type,
                "error_message": err_msg,
                "remediation_hint": remediation_hint,
                "task_truncated": prompt_pkg["task_truncated"],
                "cursor": state["participants"][participant]["cursor"],
                "needs_recovery": state["participants"][participant].get("needs_recovery", False),
                "can_degrade": can_degrade,
                "degrade_hint": (
                    f"Report this error to the user first; only if the user approves 2-way continuation, run: "
                    f"meeting.sh degrade {session_id} --drop {participant} --reason \"{err_type}\" --user-approved"
                    if can_degrade
                    else None
                ),
                "log_file": str(log_path),
                "status": state["status"],
                "halt_reason": state.get("halt_reason"),
                "warnings": warnings,
            }

            # Transient read-only retry (at most max_readonly_retries, default 1)
            max_retries = int(state["limits"].get("max_readonly_retries", 1))
            if (
                mode == "read-only"
                and err_type == "TRANSIENT_ERROR"
                and retry_count < max_retries
                and state["status"] == "active"
            ):
                retry_count += 1
                continue

            return last_error


def degrade_participant(
    session_id: str,
    participant: str,
    reason: str,
    user_approved: bool,
    approval_ref: int | None = None,
) -> dict[str, Any]:
    """Drop a failed sub-CLI into 2-way mode ONLY after reporting to the user and obtaining approval."""
    if not user_approved:
        raise RuntimeError(
            "USER_APPROVAL_REQUIRED: report the failure to the user and confirm before passing --user-approved to degrade"
        )
    with session_lock(session_id):
        state = _load_state(session_id)
        _validate_sub_cli(state, participant, "degrade", active=False)
        if state["participants"][participant].get("degraded"):
            raise RuntimeError(f"ALREADY_DEGRADED: {participant} is already degraded")
        if len(active_participants(state)) <= 2:
            raise RuntimeError("MIN_PARTICIPANTS_REQUIRED: cannot degrade below 2 active participants")
        if participant == state.get("moderator"):
            raise RuntimeError(f"CANNOT_DEGRADE_MODERATOR: {participant} is the active moderator")
        # Require approval_ref (when supplied) to postdate session seed #1 and any prior failure
        _validate_approval_ref(session_id, approval_ref, min_seq=2)

        state["participants"][participant]["degraded"] = True
        # Remove queued items addressed to the degraded participant
        state["queue"] = [q for q in (state.get("queue") or []) if q.get("speaker") != participant]

        cleared_roles: list[str] = []
        if state.get("implementer") == participant:
            state["implementer"] = None
            cleared_roles.append("implementer")
        if state.get("reviewer") == participant:
            state["reviewer"] = None
            cleared_roles.append("reviewer")

        # ONLY auto-resume if paused specifically for a CLI-availability error on this participant!
        # NEVER clear safety halts like PARTIAL_WRITE_AFTER_FAILURE, ALLOWED_PATHS_VIOLATION, or EXTERNAL_DRIFT_DETECTED!
        halt_str = str(state.get("halt_reason") or "")
        safe_degrade_prefixes = tuple(
            f"{code} ({participant}):"
            for code in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE", "CLI_ERROR", "SCHEMA_VALIDATION_FAILED")
        )
        if state.get("status") == "paused" and halt_str.startswith(safe_degrade_prefixes):
            state["status"] = "active"
            state["halt_reason"] = None
            resume_clock(state)

        deg_sp, deg_role, deg_meta = _approval_attribution(state, approval_ref)
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": deg_sp,
                "role": deg_role,
                "type": "DEGRADE",
                "summary": f"2자 축소 승인: {participant} 제외 ({reason})",
                "content": f"Approved degrading {participant}. Active participants: {', '.join(active_participants(state))}. Cleared roles: {', '.join(cleared_roles) or 'none'}.",
                "reply_to": approval_ref,
                "evidence": [],
                "meta": deg_meta,
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)
        return {
            "degraded": participant,
            "active_participants": active_participants(state),
            "cleared_roles": cleared_roles,
            "status": state["status"],
            "entry": committed,
        }


def restore_participant(
    session_id: str,
    participant: str,
    reason: str = "CLI 복구",
) -> dict[str, Any]:
    """Re-enable a previously degraded sub-CLI participant."""
    with session_lock(session_id):
        state = _load_state(session_id)
        _validate_sub_cli(state, participant, "restore", active=False)
        if not state["participants"][participant].get("degraded"):
            raise RuntimeError(f"NOT_DEGRADED: {participant} is not degraded")
        state["participants"][participant]["degraded"] = False
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "user",
                "role": "user",
                "type": "RESTORE",
                "summary": f"참가자 복구: {participant} ({reason})",
                "content": f"Restored {participant}. Active participants: {', '.join(active_participants(state))}.",
                "evidence": [],
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)
        return {
            "restored": participant,
            "active_participants": active_participants(state),
            "entry": committed,
        }


def apply_worktree(
    session_id: str,
    user_approved: bool,
    approval_ref: int | None = None,
    cleanup: bool = False,
) -> dict[str, Any]:
    """Export lossless patch from approved isolated worktree and apply cleanly onto original repo_root."""
    if not user_approved:
        raise RuntimeError("USER_APPROVAL_REQUIRED: pass --user-approved to apply isolated worktree changes to repository")

    with session_lock(session_id):
        state = _load_state(session_id)
        if state.get("isolation", "inplace") != "worktree":
            raise RuntimeError("NOT_WORKTREE_ISOLATED: session was not run in isolated worktree mode")
        impl = state.get("implementation") or {}
        wt_path = impl.get("worktree_path")
        base_commit = impl.get("worktree_base_commit")
        if not wt_path or not Path(wt_path).is_dir():
            raise RuntimeError(f"WORKTREE_MISSING: isolated worktree directory not found ({wt_path})")
        if impl.get("worktree_applied"):
            raise RuntimeError("WORKTREE_ALREADY_APPLIED: approved worktree changes were already applied")
        if state.get("phase") != "complete":
            raise RuntimeError(f"NOT_COMPLETED: complete independent review and phase complete before applying (phase={state.get('phase')})")
        if impl.get("apply_intent"):
            raise RuntimeError(
                "APPLY_RECOVERY_REQUIRED: an interrupted apply_intent exists; run `meeting.sh recover` first to reconcile"
            )

        rev_hist = (state.get("review") or {}).get("history") or []
        approve_seq = max((int(h.get("seq", 0)) for h in rev_hist if h.get("verdict") == "APPROVE"), default=1)
        _validate_approval_ref(session_id, approval_ref, min_seq=approve_seq + 1)
        orig_root = state["repo_root"]

        # Hold locks on BOTH roots in sorted canonical order through validation and apply!
        with dual_worktree_write_locks([wt_path, orig_root], session_id, "apply"):
            cur_wt_snap = capture_git_snapshot(wt_path)
            rev = state.get("review") or {}
            if rev.get("verdict") != "APPROVE" or cur_wt_snap["snapshot_id"] != rev.get("approved_snapshot_id"):
                raise RuntimeError(
                    f"POST_REVIEW_DRIFT: worktree snapshot {cur_wt_snap['snapshot_id']} does not match approved {rev.get('approved_snapshot_id')}"
                )
            last_test = impl.get("last_test") or {}
            if not last_test.get("observed") or last_test.get("exit_code") != 0 or last_test.get("snapshot_id") != cur_wt_snap["snapshot_id"]:
                raise RuntimeError("TESTS_NOT_OBSERVED: worktree snapshot lacks observed passing test")

            exported = export_worktree_patch(wt_path, base_commit)
            impl["apply_intent"] = {
                "patch_sha256": exported["patch_sha256"],
                "touched_paths": exported["touched_paths"],
                "approved_snapshot_id": cur_wt_snap["snapshot_id"],
                "started_at": utc_now(),
            }
            _save_state(session_id, state)

            try:
                apply_res = apply_worktree_patch(
                    orig_root,
                    exported["patch_bytes"],
                    exported["touched_paths"],
                    expected_base_head=base_commit,
                )
            except Exception:
                impl["apply_intent"] = None
                _save_state(session_id, state)
                raise

            impl["worktree_applied"] = True
            impl["apply_intent"] = None

            app_sp, app_role, app_meta = _approval_attribution(state, approval_ref)
            committed = append_transcript_entry(
                session_id,
                {
                    "speaker": app_sp,
                    "role": app_role,
                    "type": "WORKTREE_APPLIED",
                    "summary": f"격리 worktree 변경사항 원본 저장소 반영 완료 ({len(exported['touched_paths'])}개 파일)",
                    "content": f"Applied approved snapshot {cur_wt_snap['snapshot_id']} (patch sha256={exported['patch_sha256'][:12]}) to {orig_root}.",
                    "reply_to": approval_ref,
                    "evidence": [f"snapshot:{cur_wt_snap['snapshot_id']}", f"patch:{exported['patch_sha256'][:12]}"],
                    "meta": app_meta,
                    "effects": False,
                },
            )
            state["last_seq"] = committed["seq"]
            state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])

            cleanup_res = None
            if cleanup:
                cleanup_res = remove_isolated_worktree(orig_root, Path(wt_path))
                impl["worktree_path"] = None

            _save_state(session_id, state)
            return {
                "applied": True,
                "repo_root": orig_root,
                "approved_snapshot_id": cur_wt_snap["snapshot_id"],
                "touched_paths": exported["touched_paths"],
                "patch_sha256": exported["patch_sha256"],
                "empty_patch": apply_res.get("empty", False),
                "cleanup": cleanup_res,
                "entry": committed,
            }


def cleanup_worktree(
    session_id: str,
    user_approved: bool = False,
    force_discard: bool = False,
) -> dict[str, Any]:
    """Remove ONLY the registered isolated worktree for this session."""
    with session_lock(session_id):
        state = _load_state(session_id)
        impl = state.get("implementation") or {}
        wt_path = impl.get("worktree_path")
        if not wt_path:
            return {"removed": False, "note": "No active isolated worktree registered"}
        if state.get("writer"):
            raise RuntimeError("WRITER_ACTIVE: leave implement phase before cleaning up worktree")
        if not impl.get("worktree_applied") and Path(wt_path).is_dir():
            snap = capture_git_snapshot(wt_path)
            if snap.get("files") and not (user_approved and force_discard):
                raise RuntimeError(
                    "UNAPPLIED_WORKTREE_CHANGES: isolated worktree has unapplied changes; pass --user-approved --force-discard to discard"
                )
        res = remove_isolated_worktree(state["repo_root"], Path(wt_path))
        impl["worktree_path"] = None
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "WORKTREE_CLEANED",
                "summary": "격리 worktree 정리 완료",
                "content": f"Removed session worktree {wt_path}",
                "evidence": [],
                "effects": False,
            },
        )
        state["last_seq"] = committed["seq"]
        state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
        _save_state(session_id, state)
        return {"cleanup": res, "entry": committed}


def _step_sub_cli_turn(status: dict[str, Any]) -> dict[str, str] | None:
    if status["status"] != "active" or status.get("active_call"):
        return None
    turn = status["next_turn"] or {}
    speaker = turn.get("next_speaker")
    if speaker == status["host"] or speaker not in SUB_CLIS or speaker not in status["active_participants"]:
        return None
    role = turn.get("role") or "participant"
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


def _suggest_command(session_id: str, status: dict[str, Any]) -> str | None:
    status_command = f"./scripts/status.sh {session_id}"
    if status.get("active_call"):
        if _active_call_is_stale(status["active_call"]):
            return f"./scripts/meeting.sh recover {session_id}"
        return status_command
    if status["status"] == "paused":
        return status_command
    if status["status"] != "active":
        return None

    turn = status["next_turn"] or {}
    speaker = turn.get("next_speaker")
    role = turn.get("role") or "participant"
    phase = status["phase"]
    host = status["host"]
    if speaker == host:
        if phase == "implement" and role == "implementer":
            return f"./scripts/meeting.sh snapshot {session_id} --kind post_impl"
        if phase == "review" and role == "reviewer":
            target_snap = (
                (read_json(state_path(session_id)).get("review") or {}).get("target_snapshot_id")
                or "<SNAPSHOT_ID>"
            )
            return (
                f"./scripts/meeting.sh record-review {session_id} --reviewer {host} "
                f"--verdict <VERDICT> --snapshot-id {target_snap} --summary '...' --content '...'"
            )
        return (
            f"./scripts/meeting.sh record {session_id} --speaker {host} --role {role} "
            "--type PROPOSE --summary '...' --content '...' --count-call"
        )

    sub_cli_turn = _step_sub_cli_turn(status)
    if sub_cli_turn:
        return (
            f"./scripts/invoke.sh {session_id} --participant {speaker} --role {role} "
            f"--mode {sub_cli_turn['mode']}"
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
    moderator = state.get("moderator")
    # Transcript is append-only in seq order, so a question is registered before any valid answer is seen;
    # replies recorded earlier than the question (forward references) never resolve it.
    open_questions: dict[int, str] = {}
    for entry in transcript:
        seq = int(entry.get("seq", 0))
        speaker = entry.get("speaker")
        reply_to = entry.get("reply_to")
        if isinstance(reply_to, int) and not isinstance(reply_to, bool) and reply_to in open_questions:
            addressee = open_questions[reply_to]
            if seq > reply_to and speaker == addressee and (
                addressee != "user" or entry.get("type") == "USER_INPUT"
            ):
                del open_questions[reply_to]
        if entry.get("type") != "QUESTION":
            continue
        target = entry.get("target")
        if target == "moderator":
            target = moderator
        if target == "user" or target in active_p:
            open_questions[seq] = target
    return sorted(open_questions)


def _closing_commands(session_id: str, state: dict[str, Any], recipe: str) -> list[str]:
    moderator = state.get("moderator") or "<MODERATOR>"
    summary_cmd = f"./scripts/meeting.sh summary {session_id} --content '<SUMMARY>'"
    complete_cmd = f"./scripts/meeting.sh phase {session_id} complete --reason '<REASON>'"
    decide_base = (
        f"./scripts/meeting.sh decide {session_id} --by {moderator} --decision-id <DECISION_ID> "
        "--chosen '<CHOSEN_OPTION>' --rationale '<RATIONALE>' --scope '<SCOPE>'"
    )
    decide_tail = " --allowed-path <PATH> --criteria '<ACCEPTANCE_CRITERION>'"
    decide_cmd = decide_base + decide_tail
    if state.get("mode") == "full":
        # Full mode keeps the decide -> implement -> review gates instead of a direct completion.
        return [
            decide_base + " --implementer <IMPLEMENTER> --reviewer <REVIEWER>" + decide_tail,
            f"./scripts/meeting.sh phase {session_id} implement --user-approved --approval-ref <USER_INPUT_SEQ>",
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
        transcript = read_transcript(session_id, ignore_corrupt_tail=True)
        after = sp.read_bytes()
        state = json.loads(after.decode("utf-8"))
        last_tr_seq = int(transcript[-1].get("seq", 0)) if transcript else 0
        if before == after and last_tr_seq <= int(state.get("last_seq", 0)):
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
        or closing.get("recommend_in_discuss") is False
        or state.get("status") != "active"
        or state.get("phase") != "discuss"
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
    if active_p and len(passed) >= len(active_p):
        ready_reasons.append("all_participants_converged")

    if not ready_reasons and not wrap_reasons:
        return None

    open_questions = _unresolved_questions(state, transcript)
    open_blocks = [int(b["seq"]) for b in state.get("blocks") or [] if not b.get("resolved")]
    deferred: list[str] = []
    if not consistent:
        deferred.append(
            "the session changed while it was being read; step again (run meeting.sh recover if this persists)"
        )
    if state.get("active_call"):
        deferred.append("a participant call is in flight; wait for it or recover before closing")
    if open_blocks:
        deferred.append("unresolved BLOCK " + ", ".join(f"#{s}" for s in open_blocks) + " (use meeting.sh unblock)")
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


def step_session(
    session_id: str,
    execute: bool = False,
    task: str = "",
) -> dict[str, Any]:
    """Inspect the next turn or run it and suggest what to do with the resulting state."""
    st = get_status(session_id)
    executed_turn = _step_sub_cli_turn(st) if execute else None
    invocation_res = None
    if executed_turn:
        invocation_res = invoke_participant(
            session_id=session_id,
            participant=executed_turn["speaker"],
            role=executed_turn["role"],
            mode=executed_turn["mode"],
            task=task,
        )
        st = get_status(session_id)

    closing = None
    if st.get("recipe"):
        closing = _build_closing_recommendation(session_id, *_read_consistent_view(session_id))
    return {
        "session_id": session_id,
        "phase": st["phase"],
        "status": st["status"],
        "next_turn": st["next_turn"] or {},
        "suggested_command": _suggest_command(session_id, st),
        "executed": executed_turn is not None,
        "executed_turn": executed_turn,
        "invocation": invocation_res,
        "closing_recommendation": closing,
        "status_summary": st["formatted"],
    }


def get_status(session_id: str) -> dict[str, Any]:
    """Pure read-only status query (safe mid-call, zero writes, zero locks)."""
    sp = state_path(session_id)
    if not sp.exists():
        raise FileNotFoundError(f"Roundtable session not found: {session_id}")
    state = read_json(sp)
    transcript = read_transcript(session_id, ignore_corrupt_tail=True)
    nxt = compute_next_turn(state, transcript)
    return build_readonly_status(session_id, next_turn_info=nxt)
