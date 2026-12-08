"""Core roundtable meeting state machine, turn scheduler, invocation, and recovery engine."""

from __future__ import annotations

import copy
import hashlib
import json
import os
import shlex
import shutil
import subprocess
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .approval_mode import (
    automatic_limit_ceiling,
    AUTO_LIMIT_CODES,
    approval_mode as effective_approval_mode,
    automatic_limit_plan,
    automatic_metadata,
    pending_auto_input,
    require_approval_host,
)
from .cli_runner import run_sub_cli, sanitize_diagnostic_text
from .config import (
    resolve_effective_config,
    scoped_repo_root,
    validate_config_entry,
    validate_configured_state_root,
    validate_effort_level,
    validate_model_name,
    validate_recipe_name,
)
from .constants import (
    ALL_TRANSCRIPT_TYPES,
    AUTO_AUTHORIZATION_SOURCE,
    DEFAULT_HOST,
    DEFAULT_LIMITS,
    DEFAULT_REVIEW_POLICY,
    HOST_SPEAKER,
    MODERATOR_SPEAKER,
    MODES,
    PHASES,
    PROFILE_PRESETS,
    PROFILES,
    RECIPE_DEFINITIONS,
    REVIEW_VERDICTS,
    ROLES,
    RUNTIME_VERSION,
    SEVERITIES,
    SPEECH_ACT_TYPES,
    STATE_SCHEMA_VERSION,
    SUB_CLIS,
    active_participants,
    is_moderator_speaker,
    redact_secrets,
    redact_secrets_deep,
    require_participant,
    resolve_participants,
    resolve_turn_effort,
    session_host,
    session_participants,
)
from .engine_state import _load_state, _save_state, work_root  # noqa: F401  (re-export)
from .engine_state import (
    aggregate_review_cycle,
    current_cycle_records,
    current_decision_seq,
    cycle_key,
    decision_reviewers,
    has_review_for_current_decision,
    latest_cycle_records_for_decision,
    normalize_reviewer_list,
    refresh_cycle_cache,
    review_cycle_is_current,
    set_state_reviewers,
    state_reviewers,
)
from .engine_step import (  # noqa: F401  (re-export)
    _active_call_is_stale,
    _active_workflow_blocks,
    _available_independent_reviewer,
    _awaiting_implementation_approval,
    _build_closing_recommendation,
    _closing_commands,
    _decision_suggested_command,
    _discussion_convergence,
    _failed_test_seq,
    _halt_action,
    _implementation_scope_required,
    _passing_test_on_snapshot,
    _pending_host_tool_turn,
    _pending_user_directive,
    _read_consistent_view,
    _review_followup,
    _step_sub_cli_turn,
    _suggest_command,
    _unresolved_questions,
    compute_next_turn,
)
from .engine_views import (  # noqa: F401  (re-export)
    _write_export_file,
    display_text,
    export_session_to_repo,
    list_sessions,
    resolve_session_id,
    sessions_for_repo,
    view_session,
)
from .git_ops import (
    capture_git_snapshot,
    check_allowed_paths,
    compute_meeting_diff,
    compute_ref_diff,
    detect_drift,
    is_allowed_paths_subset,
    is_git_repo,
    is_working_tree_dirty,
    require_git_executable,
    resolve_git_ref,
    resolve_repo_root,
    save_pre_impl_file_copies,
    scope_changed_files,
    validate_allowed_paths,
)
from .prompts import build_participant_prompt
from .platform_compat import (
    IS_WINDOWS,
    MAX_WAIT_SECONDS,
    O_BINARY,
    O_NOFOLLOW,
    O_NONBLOCK,
    WAIT_SLICE_SECONDS,
    is_pid_alive,
    kill_process_tree,
    open_regular_nofollow,
    prepare_argv,
    release_process_job,
    spawn_contained,
)
from .platform_compat import lstat_is_link_like  # Junction-aware on Windows
from .security import assert_safe_runtime_location, resolve_safe_executable
from .storage import (
    acquire_worktree_write_lock,
    append_live_event,
    append_transcript_entry,
    atomic_write_json,
    atomic_write_text,
    baseline_path,
    blind_discussion_state,
    blind_round_pending_participants,
    ensure_private_dir,
    get_state_root,
    implementation_decision_approved,
    inspect_worktree_lock,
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
    get_participant_total_tokens,
    init_usage_state,
    mark_pause_boundary,
    record_call_usage,
)


PRE_LAUNCH_REMEDIATION_HINT = (
    "The CLI never started. Check the CLI installation, PATH, and sandbox permissions, "
    "then resume the meeting and retry."
)


def _generate_session_id() -> str:
    ts = datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S")
    return f"RT-{ts}-{uuid.uuid4().hex[:4]}"


def _validate_target(state: dict[str, Any], target: str | None) -> None:
    if target is not None and target not in (MODERATOR_SPEAKER, HOST_SPEAKER, "user"):
        require_participant(target, session_participants(state), "target")


def _validate_sub_cli(state: dict[str, Any], participant: str, action: str, *, active: bool = True) -> None:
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
    *,
    after_seq: int | None = None,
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
        if after_seq is not None:
            rec["after_seq"] = after_seq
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
        f"- **Lead Proposer**: {dec.get('lead_proposer') or 'none'}",
        f"- **Implementer**: {dec.get('implementer') or 'unassigned'}",
        f"- **Reviewer(s)**: {', '.join(decision_reviewers(dec)) or 'unassigned'}",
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


def _eligible_reviewers(pool: list[str], implementer: str | None, degraded: set[str]) -> list[str]:
    return [participant for participant in pool if participant != implementer and participant not in degraded]


def resolve_reviewers(
    reviewer: str | None,
    reviewers: list[str] | str | None,
    *,
    pool: list[str],
    implementer: str | None = None,
    degraded: set[str] | None = None,
) -> list[str]:
    """Resolve and validate a designated reviewer list (default: zero or one reviewer).

    ``reviewers`` may be a list, a comma-separated string, or ``"all"`` (every pool member except
    the implementer). Duplicates, the implementer, degraded, and unknown participants are rejected.
    """
    degraded = degraded or set()
    if reviewer is not None and reviewers is not None:
        raise ValueError("REVIEWER_OPTION_CONFLICT: pass either reviewer or reviewers, not both")
    if isinstance(reviewers, str):
        if reviewers.strip().lower() == "all":
            resolved = _eligible_reviewers(pool, implementer, degraded)
            if not resolved:
                raise ValueError("NO_ELIGIBLE_REVIEWER: 'all' resolved to zero reviewers")
            return resolved
        raw = [part.strip() for part in reviewers.split(",") if part.strip()]
    elif reviewers is not None:
        raw = [str(r).strip() for r in reviewers if str(r).strip()]
    elif reviewer is not None:
        raw = [reviewer]
    else:
        raw = []
    seen: set[str] = set()
    for name in raw:
        if name in seen:
            raise ValueError(f"DUPLICATE_REVIEWER: reviewer {name!r} listed more than once")
        seen.add(name)
        require_participant(name, pool, "reviewer")
        if implementer and name == implementer:
            raise ValueError(
                "INDEPENDENT_REVIEW_VIOLATION: reviewers cannot include the implementer"
            )
        if name in degraded:
            raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {name!r} as reviewer")
    return raw


def _resolve_reviewer_assignment(
    reviewer: str | None,
    reviewers: list[str] | str | None,
    *,
    pool: list[str],
    auto_assign: bool,
    implementer: str | None = None,
    degraded: set[str] | None = None,
) -> tuple[list[str], str]:
    if reviewer is None and reviewers is None:
        if auto_assign:
            return _eligible_reviewers(pool, implementer, degraded or set()), "policy"
        return [], "none"
    return resolve_reviewers(reviewer, reviewers, pool=pool, implementer=implementer, degraded=degraded), "cli"


def _open_review_cycle(state: dict[str, Any], snapshot_id: str | None) -> None:
    """Open a fresh review cycle for the current decision (reviewer list pruned of degraded members)."""
    participants = state.get("participants") or {}
    impl = state.get("implementer")
    reviewers = [
        r for r in state_reviewers(state)
        if not (participants.get(r) or {}).get("degraded") and r != impl
    ]
    set_state_reviewers(state, reviewers)
    rev = state.setdefault("review", {})
    rev.setdefault("history", [])
    rev.setdefault("revision_counted_keys", [])
    rev["review_cycle"] = int(rev.get("review_cycle") or 0) + 1
    rev["decision_recorded_seq"] = current_decision_seq(state)
    rev["decision_id"] = (state.get("decision") or {}).get("decision_id")
    rev["reviewers"] = list(reviewers)
    rev["cycle_snapshot_id"] = snapshot_id
    rev["target_snapshot_id"] = snapshot_id
    rev["cycle_start_seq"] = int(state.get("last_seq") or 0)
    rev["cycle_start_k_seq"] = max((int(k.get("k_seq", 0)) for k in state.get("knowledge_entries") or []), default=0)
    rev["verdict"] = None
    rev["approved_snapshot_id"] = None
    refresh_cycle_cache(state)


def _apply_review_cycle_outcome(state: dict[str, Any]) -> dict[str, Any]:
    """Recompute the current cycle from history and charge revisions at most once per cycle key."""
    rev = state.setdefault("review", {})
    agg = refresh_cycle_cache(state)
    if not agg["current"]:
        return agg
    rev["verdict"] = agg["verdict"]
    if agg["closed"] and agg["verdict"] == "APPROVE":
        rev["approved_snapshot_id"] = agg["snapshot_id"]
        rev["rework_pending"] = False
        return agg
    rev["approved_snapshot_id"] = None
    if state["mode"] == "full" and agg["closed"] and agg["verdict"] == "REQUEST_CHANGES":
        key = cycle_key(agg["decision_recorded_seq"], agg["snapshot_id"], agg["review_cycle"])
        counted = rev.setdefault("revision_counted_keys", [])
        if key not in counted:
            counted.append(key)
            state["usage"]["revisions_used"] += 1
            if state["usage"]["revisions_used"] > state["limits"]["max_revisions"]:
                rev["rework_pending"] = False
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']})"
                )
                mark_pause_boundary(state)
            else:
                rev["rework_pending"] = True
    elif agg["closed"] and agg["verdict"] == "REDESIGN":
        rev["rework_pending"] = False
    return agg


def _check_review_submission_allowed(state: dict[str, Any], speaker: str) -> None:
    """Reject reviewer mismatch, duplicate same-cycle submissions, and submissions into a closed cycle."""
    if review_cycle_is_current(state):
        expected = list((state.get("review") or {}).get("reviewers") or [])
    else:
        expected = state_reviewers(state)
    if expected and speaker not in expected:
        raise RuntimeError(
            f"ASSIGNED_REVIEWER_MISMATCH: designated reviewer(s) are {', '.join(expected)!r}, not {speaker!r}"
        )
    if not review_cycle_is_current(state):
        return
    agg = aggregate_review_cycle(state)
    if speaker in agg["verdicts"]:
        raise RuntimeError(
            f"DUPLICATE_REVIEW_IN_CYCLE: {speaker!r} already submitted a verdict in review cycle {agg['review_cycle']}"
        )
    if agg["closed"]:
        raise RuntimeError(
            f"REVIEW_CYCLE_CLOSED: review cycle {agg['review_cycle']} already closed with {agg['verdict']}"
        )


def _cycle_has_submissions(state: dict[str, Any]) -> bool:
    return bool(current_cycle_records(state))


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
            if entry.get("type") != "USER_INPUT" or entry.get("speaker") != "user":
                raise RuntimeError(
                    f"INVALID_APPROVAL_REF: #{approval_ref} is {entry.get('type')!r}, expected USER_INPUT from the user"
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


def _pop_queue_for_speaker(state: dict[str, Any], speaker: str, max_ref_seq: int | None = None) -> None:
    queue = state.get("queue") or []
    for idx, item in enumerate(queue):
        if item.get("speaker") == speaker and (
            max_ref_seq is None or int(item.get("ref_seq") or 0) <= max_ref_seq
        ):
            queue.pop(idx)
            break


def init_session(
    repo: str,
    title: str,
    agenda: str,
    scope: str = "",
    acceptance_criteria: list[str] | None = None,
    mode: str | None = None,
    *,
    blind_rounds: int | None = None,
    excerpt: str | None = None,
    limits_override: dict[str, int] | None = None,
    token_budgets: dict[str, dict[str, Any]] | None = None,
    profile: str | None = None,
    recipe: str | None = None,
    review_policy: str | None = None,
    participant_models: dict[str, str] | None = None,
    participant_efforts: dict[str, str] | None = None,
    reviewer: str | None = None,
    reviewers: list[str] | str | None = None,
    review_base: str | None = None,
    host: str | None = None,
    participants: str | None = None,
    host_conversation_id: str | None = None,
    use_repo_config: bool = True,
    approval_mode: str | None = None,
    knowledge: list[str] | None = None,
) -> dict[str, Any]:
    # Validate seeded knowledge before anything touches disk so a bad fact never leaves a session behind.
    seed_facts: list[str] = []
    for fact in knowledge or []:
        if not isinstance(fact, str) or not fact.strip():
            raise ValueError("--knowledge: each fact must be non-empty text")
        seed_facts.append(fact)
    repo_root = resolve_repo_root(repo)
    # Read-only preflight; a Windows permission problem that init can repair is fixed below.
    validate_configured_state_root(repo_root, preflight=True)

    # Validate explicit CLI overrides up front for clear errors
    cli_overrides: dict[str, Any] = {}
    if approval_mode is not None:
        cli_overrides["approval.mode"] = approval_mode
    if host is not None:
        cli_overrides["defaults.host"] = host
    if participants is not None:
        cli_overrides["defaults.participants"] = [part.strip() for part in participants.split(",")]
    if mode is not None:
        cli_overrides["defaults.mode"] = mode
    if blind_rounds is not None:
        cli_overrides["defaults.blind_rounds"] = blind_rounds
    if profile is not None:
        cli_overrides["defaults.profile"] = profile
    if review_policy is not None:
        cli_overrides["defaults.review_policy"] = review_policy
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
    assert_safe_runtime_location(repo_root)
    resolved_cfg = resolve_effective_config(
        repo_root=repo_root,
        cli_overrides=cli_overrides,
        recipe=validated_recipe,
        use_repo_config=use_repo_config,
    )
    cfg_vals = resolved_cfg["values"]

    eff_host = str(cfg_vals["defaults.host"])
    cfg_parts = cfg_vals["defaults.participants"]
    eff_parts_str = ",".join(cfg_parts) if cfg_parts is not None else None
    configured = resolve_participants(eff_host, eff_parts_str)

    eff_moderator = MODERATOR_SPEAKER

    # Merge token budgets: config defaults for all configured sub-CLI participants + explicit CLI overrides
    merged_token_budgets: dict[str, dict[str, Any]] = {}
    for p_name, tb in resolved_cfg["token_budgets"].items():
        if p_name in configured:
            merged_token_budgets[p_name] = dict(tb)
    for participant_name, tb in (token_budgets or {}).items():
        require_participant(participant_name, configured, "token budget")
        override = dict(tb)
        if override.get("strict") is None:
            override["strict"] = cfg_vals[f"token_budgets.{participant_name}.strict"]
        merged_token_budgets[participant_name] = override

    eff_mode = str(cfg_vals["defaults.mode"])
    eff_review_policy = str(cfg_vals["defaults.review_policy"])
    init_reviewers, reviewers_source = _resolve_reviewer_assignment(
        reviewer,
        reviewers,
        pool=list(configured),
        auto_assign=eff_mode == "review" and eff_review_policy == "all",
    )
    effective_blind_rounds = 0 if eff_mode == "review" else int(cfg_vals["defaults.blind_rounds"])
    limits = dict(resolved_cfg["effective_limits"])
    required_blind_calls = effective_blind_rounds * len(configured)
    if effective_blind_rounds and required_blind_calls >= limits["max_discussion_calls"]:
        raise ValueError(
            f"BLIND_ROUNDS_EXCEED_BUDGET: {required_blind_calls} blind calls must be fewer than "
            f"max_discussion_calls ({limits['max_discussion_calls']})"
        )
    eff_profile = str(cfg_vals["defaults.profile"])

    if eff_mode not in MODES:
        raise ValueError(f"Invalid mode: {eff_mode}. Must be one of {MODES}")
    if eff_profile not in PROFILES:
        raise ValueError(f"Invalid profile: {eff_profile}. Must be one of {PROFILES}")
    if cfg_vals["approval.mode"] == "auto":
        require_approval_host()

    git_available = is_git_repo(repo_root)

    if not git_available and eff_mode in ("full", "review"):
        require_git_executable(repo_root)

    # Standalone review base pinning
    if review_base is not None:
        review_base = review_base.strip()
        if redact_secrets(review_base) != review_base:
            raise ValueError("--base: SECRET_VALUE_FORBIDDEN (value matches a credential pattern)")
    eff_review_base: str | None = review_base
    review_base_commit: str | None = None
    if eff_mode == "review":
        eff_review_base = review_base or ("HEAD" if git_available else "dirty")
        if eff_review_base != "dirty" and git_available:
            review_base_commit = resolve_git_ref(repo_root, eff_review_base)
    elif review_base and review_base != "dirty" and git_available:
        review_base_commit = resolve_git_ref(repo_root, review_base)

    sid = _generate_session_id()
    with scoped_repo_root(repo_root):
        # Initialise (create or repair) repo-local and external roots alike, before session_dir()
        # resolves the session: its access check would otherwise refuse a root this init repairs.
        validate_configured_state_root(repo_root, initialize=True)
        sdir = session_dir(sid)
        if sdir.exists():
            raise FileExistsError(f"Session already exists: {sid}")
        ensure_private_dir(sdir)
        baseline = capture_git_snapshot(repo_root)
        atomic_write_json(baseline_path(sid), baseline)

        preset = PROFILE_PRESETS[eff_profile]
        eff_models = dict(resolved_cfg["participant_models"])
        eff_efforts = dict(resolved_cfg["participant_efforts"])

        initial_phase = "review" if eff_mode == "review" else "discuss"
        now_iso = utc_now()
        usage = init_usage_state(configured)

        config_snapshot = {
            "files": resolved_cfg["files"],
            "sources": resolved_cfg["sources"],
            "limit_sources": resolved_cfg["limit_sources"],
            "repo_applied": resolved_cfg["repo_applied"],
        }

        state: dict[str, Any] = {
            "schema_version": STATE_SCHEMA_VERSION,
            "created_by_runtime": RUNTIME_VERSION,
            "id": sid,
            "title": title,
            "agenda": agenda,
            "scope": scope,
            "acceptance_criteria": list(acceptance_criteria or []),
            "mode": eff_mode,
            "profile": eff_profile,
            "recipe": validated_recipe,
            "recipe_guidance": RECIPE_DEFINITIONS[validated_recipe]["guidance"] if validated_recipe else None,
            "exploration_guidance": preset["exploration_guidance"],
            "review_policy": eff_review_policy,
            "participant_models": eff_models,
            "participant_efforts": eff_efforts,
            "config_snapshot": config_snapshot,
            "review_base": eff_review_base,
            "review_base_commit": review_base_commit,
            "repo_root": repo_root,
            "host": eff_host,
            "configured_participants": list(configured),
            "host_conversation_id": host_conversation_id,
            "phase": initial_phase,
            "status": "active",
            "halt_reason": None,
            "moderator": eff_moderator,
            "implementer": None,
            "reviewers": list(init_reviewers),
            "reviewers_source": reviewers_source,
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
            },
            "review": {
                "target_snapshot_id": baseline["snapshot_id"] if eff_mode == "review" else None,
                "approved_snapshot_id": None,
                "verdict": None,
                "reviewers": list(init_reviewers),
                "decision_id": None,
                "rework_pending": False,
                "history": [],
                "review_cycle": 0,
                "decision_recorded_seq": 0,
                "cycle_snapshot_id": None,
                "cycle_start_seq": 0,
                "cycle_start_k_seq": 0,
                "revision_counted_keys": [],
                "cycle_verdicts": {},
                "pending_reviewers": [],
                "cycle_closed": False,
            },
            "active_call": None,
            "limits": limits,
            "approval": {
                "mode": cfg_vals["approval.mode"],
                "source": resolved_cfg["sources"]["approval.mode"],
                "repo_requires_manual": resolved_cfg["sources"]["approval.mode"] == "repo",
                "initial_limits": {name: limits[name] for name in AUTO_LIMIT_CODES},
            },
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
                    "summary": f"Meeting started: {title}",
                    "content": redact_secrets(seed_content),
                    "target": None,
                    "reply_to": None,
                    "evidence": [],
                    "effects": False,
                },
            )
            state["last_seq"] = committed["seq"]
            state["effects_applied_seq"] = committed["seq"]
            state["blind_rounds"] = {
                "total_rounds": effective_blind_rounds,
                "current_round": 1 if effective_blind_rounds else 0,
                "active": bool(effective_blind_rounds),
                "round_barrier_seq": committed["seq"],
                "round_barrier_k_seq": 0,
                "barrier_locked": False,
                "prev_round_seqs": [],
                "submitted": [],
                "submitted_seqs": {},
                "completed_rounds": 0,
                "ended_reason": None,
            }
            # Seed before the review cycle opens so blind round 1 and the first review both see these facts.
            seeded = _add_knowledge_entries(state, sid, seed_facts, "host", after_seq=int(committed["seq"]))
            if seeded:
                state["blind_rounds"]["round_barrier_k_seq"] = int(seeded[-1]["k_seq"])
            if eff_mode == "review":
                _open_review_cycle(state, baseline["snapshot_id"])
            _save_state(sid, state)

    return {
        "session_id": sid,
        "state_dir": str(sdir),
        "repo_root": repo_root,
        "host": eff_host,
        "configured_participants": list(configured),
        "moderator": eff_moderator,
        "mode": eff_mode,
        "blind_rounds": effective_blind_rounds,
        "profile": eff_profile,
        "recipe": validated_recipe,
        "review_policy": eff_review_policy,
        "participant_models": eff_models,
        "participant_efforts": eff_efforts,
        "reviewers": list(init_reviewers),
        "reviewers_source": reviewers_source,
        "review_base": eff_review_base,
        "review_base_commit": review_base_commit,
        "baseline_snapshot_id": baseline["snapshot_id"],
        "knowledge_seeded": len(seeded),
        "phase": state["phase"],
        "status": state["status"],
        "repo_config_applied": resolved_cfg["repo_applied"],
        "config_warnings": resolved_cfg["warnings"],
        "approval_mode": state["approval"]["mode"],
        "approval_mode_source": state["approval"]["source"],
    }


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
        if not is_moderator_speaker(speaker):
            raise ValueError(
                f"MODERATOR_REQUIRED: only the session moderator ({MODERATOR_SPEAKER!r}) may record a DECISION, not {speaker!r}"
            )
        if isinstance(decision, dict):
            impl = decision.get("implementer")
            if impl and state.get("participants", {}).get(impl, {}).get("degraded"):
                raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {impl!r} as implementer")
            if impl is not None:
                require_participant(impl, active_participants(state), "implementer")
            degraded = {p for p, ps in (state.get("participants") or {}).items() if (ps or {}).get("degraded")}
            raw_revs = decision.get("reviewers")
            if not isinstance(raw_revs, list):
                raw_revs = []
            for name in raw_revs:
                if name in degraded:
                    raise ValueError(
                        f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {name!r} as reviewer"
                    )
            resolve_reviewers(
                None,
                list(raw_revs),
                pool=list(session_participants(state)),
                implementer=impl,
                degraded=degraded,
            )
            for name in raw_revs:
                require_participant(name, active_participants(state), "reviewer")
            lead_proposer = decision.get("lead_proposer")
            if lead_proposer is not None:
                if not isinstance(lead_proposer, str):
                    raise ValueError("INVALID_LEAD_PROPOSER: lead_proposer must be a participant ID or null")
                require_participant(lead_proposer, session_participants(state), "lead_proposer")
            validate_allowed_paths(decision.get("allowed_paths") or [])

    if isinstance(review, dict):
        require_participant(speaker, active_participants(state), "reviewer")
        if state.get("phase") != "review":
            raise RuntimeError(
                f"REVIEW_FORBIDDEN_IN_PHASE: review verdicts may only be recorded in phase='review', not {state.get('phase')!r}"
            )
        if state.get("implementer") and speaker == state.get("implementer"):
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot approve or review their own changes")
        _check_review_submission_allowed(state, speaker)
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


def _require_no_active_write_call(state: dict[str, Any]) -> None:
    """Protect write-turn integrity from host mutations until finalization."""
    call = state.get("active_call") or {}
    if call.get("mode") == "write":
        raise RuntimeError(
            f"CALL_IN_PROGRESS: write invocation {call.get('invocation_id')} is active; "
            "hold any input and retry after the call returns"
        )


def _end_blind_rounds(rounds: dict[str, Any], reason: str) -> None:
    rounds.update(active=False, current_round=0, ended_reason=reason)


def _advance_blind_round(
    state: dict[str, Any], rounds: dict[str, Any], closing_seq: int
) -> None:
    if blind_round_pending_participants(state, rounds):
        return
    rounds["completed_rounds"] += 1
    rounds["prev_round_seqs"] = sorted(rounds["submitted_seqs"].values())
    if rounds["current_round"] >= rounds["total_rounds"]:
        _end_blind_rounds(rounds, "completed")
        return

    knowledge_barrier = 0
    for item in state.get("knowledge_entries") or []:
        if int(item.get("after_seq", -1)) >= closing_seq:
            break
        source = str(item.get("source", ""))
        seq_text, separator, _ = source.removeprefix("#").partition("/")
        if source.startswith("#") and separator and seq_text.isascii() and seq_text.isdecimal():
            if int(seq_text) > closing_seq:
                break
        knowledge_barrier = int(item["k_seq"])
    rounds.update(
        current_round=rounds["current_round"] + 1,
        round_barrier_seq=closing_seq,
        round_barrier_k_seq=knowledge_barrier,
        barrier_locked=True,
        submitted=[],
        submitted_seqs={},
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

    rounds = blind_discussion_state(state)
    meta = entry.get("meta") or {}
    if speaker == "system" and etype == "APPROVAL" and meta.get("approval_mode"):
        mode = meta["approval_mode"]
        setting = state["approval"]
        setting.update(
            mode=mode, source=meta["approval_mode_source"], user_input_ref=entry.get("reply_to"), changed_seq=seq,
        )
        if mode == "manual":
            setting["revoked_through_seq"] = seq
        state["effects_applied_seq"] = seq
        return
    if speaker == "system" and etype == "BUDGET_OVERRIDE" and meta.get("authorization_source") == AUTO_AUTHORIZATION_SOURCE:
        raw_adjustments = meta.get("limits")
        adjustments = [
            adjustment for adjustment in (raw_adjustments if isinstance(raw_adjustments, list) else [])
            if isinstance(adjustment, dict)
            and isinstance(adjustment.get("limit"), str) and adjustment["limit"] in AUTO_LIMIT_CODES
            and type(adjustment.get("new_value")) is int and adjustment["new_value"] > 0
        ]
        provenance = {key: value for key, value in meta.items() if key not in ("limits", "resumed")}
        for adjustment in adjustments:
            state["limits"][adjustment["limit"]] = adjustment["new_value"]
            state["limit_overrides"].append({**provenance, **adjustment, "reason": entry.get("content", ""), "ts": entry.get("ts")})
        if adjustments and meta.get("resumed") and state["status"] == "paused":
            state["status"] = "active"
            state["halt_reason"] = None
        state["effects_applied_seq"] = seq
        return
    if etype == "DEGRADE" and meta.get("degraded_participant") in state["participants"]:
        _apply_degrade(session_id, state, meta["degraded_participant"])
        if rounds is not None:
            _advance_blind_round(state, rounds, seq)
        state["effects_applied_seq"] = seq
        return

    # Validate DECISION/REVIEW invariants BEFORE mutating any state fields!
    dec = entry.get("decision")
    if etype == "DECISION" and isinstance(dec, dict):
        impl = dec.get("implementer")
        dec_revs = decision_reviewers(dec)
        if impl and impl in dec_revs:
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: reviewers cannot include the implementer")
        if impl and state.get("participants", {}).get(impl, {}).get("degraded"):
            raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: {impl}")
        for rev_name in dec_revs:
            if state.get("participants", {}).get(rev_name, {}).get("degraded"):
                raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: {rev_name}")

    rev_obj = entry.get("review")
    configured = session_participants(state)
    review_is_new = False
    if isinstance(rev_obj, dict) and speaker in configured:
        if state.get("implementer") and speaker == state.get("implementer"):
            raise ValueError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot approve or review their own changes")
        hist_now = (state.get("review") or {}).get("history") or []
        review_is_new = not any(int(h.get("seq", 0)) == seq for h in hist_now)
        if review_is_new:
            if not review_cycle_is_current(state):
                _open_review_cycle(state, (state.get("review") or {}).get("target_snapshot_id") or rev_obj.get("snapshot_id"))
            _check_review_submission_allowed(state, speaker)

    # Update consecutive turn counters
    if speaker in configured:
        for p in configured:
            if p == speaker:
                state["participants"][p]["consecutive_turns"] = (
                    int(state["participants"][p].get("consecutive_turns", 0)) + 1
                )
            else:
                state["participants"][p]["consecutive_turns"] = 0
        max_ref_seq = int(rounds["round_barrier_seq"]) if rounds is not None else None
        visible_upper = meta.get("visible_upper_seq")
        if visible_upper is not None:
            max_ref_seq = int(visible_upper) if max_ref_seq is None else min(max_ref_seq, int(visible_upper))
        _pop_queue_for_speaker(state, speaker, max_ref_seq)
    elif speaker in (MODERATOR_SPEAKER, HOST_SPEAKER):
        if rounds is None:
            if etype in ("PROPOSE", "AGREE") and entry.get("reply_to") is not None:
                state["queue"] = [
                    item for item in state["queue"]
                    if not (item.get("kind") == "USER_DIRECTIVE" and item.get("ref_seq") == entry["reply_to"])
                ]
            if state["phase"] in ("implement", "review"):
                reply_to = entry.get("reply_to")
                state["queue"] = [
                    item for item in state["queue"]
                    if not (
                        item.get("kind") == "REQUEST_TOOL"
                        and item.get("speaker") == HOST_SPEAKER
                        and reply_to is not None and item.get("ref_seq") == reply_to
                    )
                ]
            else:
                _pop_queue_for_speaker(state, MODERATOR_SPEAKER)
                _pop_queue_for_speaker(state, HOST_SPEAKER)

    # Structured idempotent knowledge updates + derived knowledge.md rendering
    k_updates = entry.get("knowledge_updates") or []
    if k_updates:
        _add_knowledge_entries(state, session_id, k_updates, f"#{seq}/{speaker}")

    active_p = active_participants(state)
    if target == "moderator":
        target = MODERATOR_SPEAKER

    # Speech-act queue and state transitions
    if etype == "BLOCK":
        existing_blks = state.setdefault("blocks", [])
        if not any(int(b.get("seq", 0)) == seq for b in existing_blks):
            blk = {
                "seq": seq,
                "speaker": speaker,
                "reason": entry.get("block_reason") or entry.get("summary"),
                "unblock_condition": entry.get("unblock_condition") or "Moderator/user confirmation required",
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
                "speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "ref_seq": seq,
                "reason": f"Review BLOCK reason for #{seq}",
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
                    "reason": f"Urgent speaking request from #{seq} ({entry.get('requested_action') or entry.get('summary')})",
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
                "reason": f"Addressed by #{seq} ({etype})",
            },
        )
    elif etype in ("QUESTION", "CHALLENGE") and is_moderator_speaker(target):
        _enqueue_item(
            state,
            {
                "priority": 4,
                "kind": etype,
                "speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "ref_seq": seq,
                "reason": f"Addressed by #{seq} ({etype})",
            },
        )
    elif etype == "REQUEST_TOOL":
        _enqueue_item(
            state,
            {
                "priority": 5,
                "kind": "REQUEST_TOOL",
                "speaker": HOST_SPEAKER,
                "role": "host",
                "ref_seq": seq,
                "reason": f"Decide whether to approve tool/investigation request #{seq} ({entry.get('requested_action') or ''})",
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
                "reason": f"User directive #{seq}",
            },
        )
    elif etype == "USER_INPUT" and is_moderator_speaker(target):
        _enqueue_item(
            state,
            {
                "priority": 1,
                "kind": "USER_DIRECTIVE",
                "speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "ref_seq": seq,
                "reason": f"User directive #{seq}",
            },
        )

    # Embedded decision record
    if etype == "DECISION" and isinstance(dec, dict):
        impl = dec.get("implementer")
        dec_revs = decision_reviewers(dec)
        dec_record = dict(dec, recorded_seq=seq, recorded_by=speaker, recorded_at=utc_now())
        dec_record["reviewers"] = list(dec_revs)
        dec_record.pop("reviewer", None)
        state["decision"] = dec_record
        if impl:
            state["implementer"] = impl
        reviewers_source = dec.get("reviewers_source")
        if dec_revs or reviewers_source in ("cli", "policy"):
            set_state_reviewers(state, dec_revs)
            if reviewers_source is not None:
                state["reviewers_source"] = reviewers_source
        state["implementation"]["allowed_paths"] = list(dec.get("allowed_paths") or [])
        state["implementation"].pop("test_rework_seq", None)
        _write_decision_md(session_id, dec_record, seq)

    # Embedded review record (idempotent against replay!); history is the single source of truth.
    if isinstance(rev_obj, dict) and speaker in configured and review_is_new:
        hist = state["review"].setdefault("history", [])
        rec = {
            "seq": seq,
            "ts": entry.get("ts") or utc_now(),
            "reviewer": speaker,
            "decision_id": (state.get("decision") or {}).get("decision_id"),
            "decision_recorded_seq": int(state["review"].get("decision_recorded_seq") or 0),
            "review_cycle": int(state["review"].get("review_cycle") or 0),
            "verdict": rev_obj["verdict"],
            "snapshot_id": rev_obj["snapshot_id"],
            "severity": rev_obj["severity"],
            "summary": entry.get("summary", ""),
            "unverified_scope": rev_obj.get("unverified_scope") or [],
            "findings": rev_obj.get("findings") or [],
        }
        if not state["review"].get("cycle_snapshot_id"):
            state["review"]["cycle_snapshot_id"] = rec["snapshot_id"]
        if not state["review"].get("target_snapshot_id"):
            state["review"]["target_snapshot_id"] = rec["snapshot_id"]
        hist.append(rec)
        state["review"]["decision_id"] = rec["decision_id"]
        _apply_review_cycle_outcome(state)
        _render_review_md(session_id, state)

    if rounds is not None:
        if etype in ("BLOCK", "DECISION"):
            _end_blind_rounds(rounds, etype.lower())
        elif etype == "USER_INPUT" and seq > rounds["round_barrier_seq"]:
            _end_blind_rounds(rounds, "user_input")
        elif (
            state["phase"] == "discuss"
            and etype in SPEECH_ACT_TYPES
            and entry.get("role") == "participant"
            and speaker in active_p
            and speaker not in rounds["submitted"]
            and meta.get("blind_round", rounds["current_round"]) == rounds["current_round"]
        ):
            rounds["submitted"].append(speaker)
            rounds["submitted_seqs"][speaker] = seq
            _advance_blind_round(state, rounds, seq)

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
) -> dict[str, Any]:
    if entry_type not in ALL_TRANSCRIPT_TYPES:
        raise ValueError(f"Invalid transcript type: {entry_type}")
    if role not in ROLES:
        raise ValueError(f"Invalid role: {role}")
    if (
        speaker in ("user", "system", HOST_SPEAKER, MODERATOR_SPEAKER)
        or role in ("user", "system", "host", "moderator") or entry_type == "USER_INPUT"
    ):
        require_approval_host()

    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        active = active_participants(state)
        if speaker not in ("user", "system", MODERATOR_SPEAKER, HOST_SPEAKER):
            require_participant(speaker, active, "speaker")
        _validate_target(state, target)
        _validate_decision_and_review(state, speaker, entry_type, None, None)

        entry: dict[str, Any] = {
            "invocation_id": invocation_id,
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

        _apply_speech_act_effects(session_id, state, committed)
        _save_state(session_id, state)

        return {"entry": committed, "warnings": []}


def unblock_issue(session_id: str, block_seq: int, by: str = MODERATOR_SPEAKER, reason: str = "") -> dict[str, Any]:
    require_approval_host()
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        if by != "user" and not is_moderator_speaker(by):
            require_participant(by, active_participants(state), "unblock actor")
        actor = MODERATOR_SPEAKER if by == HOST_SPEAKER else by
        found = None
        for blk in state.get("blocks", []):
            if int(blk["seq"]) == int(block_seq) and not blk.get("resolved"):
                blk["resolved"] = True
                blk["resolved_by"] = actor
                blk["resolved_reason"] = reason
                blk["resolved_at"] = utc_now()
                found = blk
                break
        if found is None:
            raise ValueError(f"Unresolved BLOCK with seq={block_seq} not found")

        state["queue"] = [
            q for q in (state.get("queue") or [])
            if not (q.get("kind") == "BLOCK" and int(q.get("ref_seq") or 0) == int(block_seq))
        ]
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": actor,
                "role": "user" if actor == "user" else "moderator",
                "type": "UNBLOCK",
                "summary": f"BLOCK #{block_seq} released ({actor})",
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
    made_progress: bool = True,
    evidence: str = "",
    summary: str = "",
) -> dict[str, Any]:
    """Record a moderator stall-detection checkpoint (Section 7.1 & A13)."""
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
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
                "speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "type": "MODERATOR_CHECK",
                "summary": summary
                or (
                    f"Moderator check #{usage['moderator_checks']}: progress made"
                    if made_progress
                    else f"Moderator check #{usage['moderator_checks']}: no progress ({usage['no_progress_streak']}/{limits['max_no_progress']})"
                ),
                "content": evidence or "(no progress evidence)",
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
    decision_id: str,
    chosen_option: str,
    rationale: str,
    scope: str,
    implementer: str | None = None,
    reviewer: str | None = None,
    allowed_paths: list[str] | None = None,
    residual_risks: list[str] | None = None,
    dissents: list[str] | None = None,
    acceptance_criteria: list[str] | None = None,
    summary: str = "",
    lead_proposer: str | None = None,
    reviewers: list[str] | str | None = None,
    user_approved: bool = False,
) -> dict[str, Any]:
    require_approval_host()
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        # A new DECISION abandons the current review cycle; only allow it once that cycle ended in
        # REDESIGN (or had no submissions), unless the user explicitly approves the override.
        if review_cycle_is_current(state) and _cycle_has_submissions(state) and not user_approved:
            agg = aggregate_review_cycle(state)
            if agg["verdict"] != "REDESIGN":
                raise RuntimeError(
                    f"REVIEW_CYCLE_OPEN: review cycle {agg['review_cycle']} has submitted verdicts "
                    f"(aggregate {agg['verdict']}); a new decision is only allowed after REDESIGN "
                    "or with --user-approved"
                )
        degraded = {p for p, ps in (state.get("participants") or {}).items() if (ps or {}).get("degraded")}
        if isinstance(reviewers, str) and reviewers.strip().lower() == "all" and implementer is None:
            raise ValueError("IMPLEMENTER_REQUIRED: --reviewers all needs --implementer to exclude")
        if reviewer is not None and reviewers is None and isinstance(reviewer, str) and reviewer in degraded:
            raise ValueError(f"DEGRADED_PARTICIPANT_ASSIGNED: cannot assign degraded participant {reviewer!r} as reviewer")
        if reviewer is not None and reviewers is None and reviewer == implementer and implementer is not None:
            raise ValueError(
                "INDEPENDENT_REVIEW_VIOLATION: reviewers cannot include the implementer"
            )
        dec_reviewers, reviewers_source = _resolve_reviewer_assignment(
            reviewer,
            reviewers,
            pool=list(session_participants(state)),
            auto_assign=implementer is not None and state.get("review_policy", DEFAULT_REVIEW_POLICY) == "all",
            implementer=implementer,
            degraded=degraded,
        )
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
                "reviewers": list(dec_reviewers),
                "reviewers_source": reviewers_source,
                "lead_proposer": lead_proposer,
                "made_progress": True,
                "progress_evidence": f"Decision {decision_id} recorded",
            }
        )
        _validate_decision_and_review(state, MODERATOR_SPEAKER, "DECISION", dec, None)
        warnings: list[str] = []
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": MODERATOR_SPEAKER,
                "role": "moderator",
                "type": "DECISION",
                "summary": redact_secrets(summary or f"Decision {decision_id}: {chosen_option}"),
                "content": redact_secrets(rationale),
                "decision": dec,
                "evidence": [f"decision:{decision_id}"],
                "effects": True,
            },
        )
        state["last_seq"] = committed["seq"]
        _apply_speech_act_effects(session_id, state, committed)
        _save_state(session_id, state)
        return {
            "entry": committed,
            "decision": state["decision"],
            "warnings": warnings,
            "awaiting_user_approval": (
                effective_approval_mode(state) == "manual" and _awaiting_implementation_approval(state)
            ),
            "approval_mode": effective_approval_mode(state),
            "suggested_command": _decision_suggested_command(session_id, state),
        }


def _build_sanitized_test_env() -> dict[str, str]:
    """Build a minimal, secret-stripped environment for host-executed tests."""
    keep_exact = {"PATH", "HOME", "LANG", "TERM", "TMPDIR", "TEMP", "TMP", "USER", "LOGNAME", "VIRTUAL_ENV", "PYTHONPATH", "SHELL"}
    if IS_WINDOWS:
        # Windows processes (Python, cmd.exe, Git) fail to start or misbehave without these.
        keep_exact |= {
            "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR", "COMSPEC", "PATHEXT", "USERPROFILE", "USERNAME", "USERDOMAIN",
            "HOMEDRIVE", "HOMEPATH", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "PROGRAMFILES", "PROGRAMFILES(X86)",
            "PROGRAMW6432", "COMMONPROGRAMFILES", "COMMONPROGRAMFILES(X86)", "NUMBER_OF_PROCESSORS",
            "PROCESSOR_ARCHITECTURE", "OS", "PUBLIC", "ALLUSERSPROFILE",
        }
    secret_fragments = ("KEY", "TOKEN", "SECRET", "AUTH", "PASS", "CREDENTIAL", "COOKIE")
    env: dict[str, str] = {}
    for k, v in os.environ.items():
        ku = k.upper()
        if any(frag in ku for frag in secret_fragments):
            continue
        if (ku if IS_WINDOWS else k) in keep_exact or k.startswith("LC_"):
            env[k] = v
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    env["ROUNDTABLE_SUBCLI"] = "1"
    if IS_WINDOWS:
        # cmd.exe/SearchPath otherwise try the repository cwd before PATH for bare commands.
        env["NoDefaultCurrentDirectoryInExePath"] = "1"
    return env


def _resolve_test_argv(argv: list[str], repo_root: str) -> list[str]:
    """Resolve a host test command's program with the same policy on every platform.

    A bare name resolves only from absolute PATH entries (never the repository or a relative PATH
    entry), an explicit path resolves relative to the work root, and in argv mode the program may
    never live inside the repository (INV-1): a repository ``pytest.bat``, ``./run-tests.sh`` or a
    repository ``.venv`` interpreter is refused with TEST_COMMAND_IN_REPO. ``--shell`` is the
    explicit opt-in for repository commands. Mechanism notes: Windows tokens keep quotes
    (CreateProcess rules) and are unquoted here, drive-relative paths (``C:tool``) are rejected,
    and batch/npm launchers are prepared by ``prepare_argv``.
    """
    if IS_WINDOWS:
        # posix=False keeps quotes in tokens; strip one surrounding pair like CreateProcess would.
        argv = [arg[1:-1] if len(arg) >= 2 and arg[0] == arg[-1] == '"' else arg for arg in argv]
    else:
        argv = list(argv)
    head = argv[0]
    drive, _ = os.path.splitdrive(head)
    if drive and not os.path.isabs(head):
        raise ValueError(f"TEST_COMMAND_INVALID: drive-relative program path {head!r}; use an absolute path")
    is_bare = not any(sep in head for sep in ("/", "\\")) and not drive
    candidate = head if is_bare or os.path.isabs(head) else os.path.join(repo_root, head)
    try:
        resolved = resolve_safe_executable(candidate, repo_root=repo_root)
    except PermissionError as exc:
        raise ValueError(
            f"TEST_COMMAND_IN_REPO: {head!r} resolves inside the repository; argv mode never runs repository "
            "executables. Pass --shell to run the command through the system shell on purpose"
        ) from exc
    if not resolved:
        where = "on PATH (the repository directory is not searched)" if is_bare else "as an executable file"
        raise ValueError(f"TEST_COMMAND_NOT_FOUND: {head!r} was not found {where}")
    argv[0] = resolved
    return prepare_argv(argv, repo_root=repo_root)


def run_test_command(
    session_id: str,
    command: str,
    timeout_seconds: int | None = None,
    use_shell: bool = False,
) -> dict[str, Any]:
    """Execute a host-provided test command directly in active work_root and bind exit_code to snapshot."""
    require_approval_host()
    if not command or not command.strip():
        raise ValueError("Test command must be non-empty")
    cmd_sha256 = hashlib.sha256(command.encode("utf-8")).hexdigest()[:16]

    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        ac = state.get("active_call")
        if ac and (is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid"))):
            raise RuntimeError("CALL_IN_PROGRESS: cannot run tests while an invocation is active")

        if timeout_seconds is not None and (
            type(timeout_seconds) is not int or not 1 <= timeout_seconds <= MAX_WAIT_SECONDS
        ):
            raise ValueError(f"--timeout must be an integer between 1 and {MAX_WAIT_SECONDS} seconds")
        active_root = work_root(state)
        before_snap = capture_git_snapshot(active_root)
        env = _build_sanitized_test_env()
        started = time.monotonic()

        if use_shell:
            popen_args: Any = command
        else:
            # Windows argv follows CreateProcess rules, so backslash paths must not be POSIX-unescaped.
            popen_args = shlex.split(command, posix=not IS_WINDOWS)
            if not popen_args:
                raise ValueError("Test command parsed to empty argv")
            popen_args = _resolve_test_argv(popen_args, str(active_root))

        proc = spawn_contained(
            popen_args,
            cwd=active_root,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            env=env,
            shell=use_shell,
        )
        timed_out = False
        try:
            deadline = time.monotonic() + timeout_seconds if timeout_seconds is not None else None
            while True:
                remaining = max(0.0, deadline - time.monotonic()) if deadline is not None else None
                try:
                    out_b, err_b = proc.communicate(
                        timeout=min(remaining, WAIT_SLICE_SECONDS) if remaining is not None else None,
                    )
                    break
                except subprocess.TimeoutExpired:
                    if remaining is None or remaining <= WAIT_SLICE_SECONDS:
                        raise
            rc = proc.returncode
        except subprocess.TimeoutExpired as exc:
            timed_out = True
            kill_process_tree(proc)
            # On Windows the first exception can lack output while pipe readers are still running.
            try:
                out_b, err_b = proc.communicate(timeout=1)
            except subprocess.TimeoutExpired as drain_exc:
                out_b = drain_exc.output or exc.output or b""
                err_b = drain_exc.stderr or exc.stderr or b""
            rc = -1
        finally:
            release_process_job(proc)

        elapsed = round(time.monotonic() - started, 3)
        usage = state["usage"]
        usage["host_test_seconds"] = round(float(usage.get("host_test_seconds", 0.0)) + elapsed, 3)
        # Commit the elapsed work before snapshot and result processing can fail.
        _save_state(session_id, state)

        after_snap = capture_git_snapshot(active_root)
        mutated_tree = before_snap["snapshot_id"] != after_snap["snapshot_id"]

        stdout = out_b.decode("utf-8", errors="replace")
        stderr = err_b.decode("utf-8", errors="replace")
        if timed_out:
            combined_out = "\n".join(filter(None, (
                f"Test command exceeded timeout ({timeout_seconds}s)",
                sanitize_diagnostic_text(stdout, limit=1900),
                sanitize_diagnostic_text(stderr, limit=1900),
            )))
        else:
            combined_out = (stdout + "\n" + stderr).strip()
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
                "summary": f"Host test run [{status}, rc={rc}]: {command}",
                "content": test_rec["output_excerpt"] or f"status={status} exit_code={rc}",
                "evidence": [
                    f"snapshot:{after_snap['snapshot_id']}",
                    f"cmd_sha256:{cmd_sha256}",
                    f"exit_code:{rc}",
                ],
                "effects": False,
            },
        )
        test_rec["recorded_seq"] = committed["seq"]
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
    require_approval_host()
    if verdict not in REVIEW_VERDICTS:
        raise ValueError(f"Invalid verdict: {verdict}")
    if severity not in SEVERITIES:
        raise ValueError(f"Invalid severity: {severity}")

    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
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
                mark_pause_boundary(state)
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
    allow_dirty: bool = False,
    allow_drift_override: bool = False,
    approval_ref: int | None = None,
) -> dict[str, Any]:
    require_approval_host()
    if new_phase not in PHASES:
        raise ValueError(f"Invalid phase: {new_phase}")
    with session_lock(session_id):
        return _transition_phase_locked(
            session_id, _load_state(session_id), new_phase, reason, user_approved,
            allow_dirty, allow_drift_override, approval_ref,
        )


def _transition_phase_locked(
    session_id: str,
    state: dict[str, Any],
    new_phase: str,
    reason: str,
    user_approved: bool = False,
    allow_dirty: bool = False,
    allow_drift_override: bool = False,
    approval_ref: int | None = None,
    *,
    automatic: bool = False,
) -> dict[str, Any]:
    old_phase = state["phase"]
    active_root = work_root(state)
    if effective_approval_mode(state) == "auto" and (allow_dirty or allow_drift_override) and not user_approved:
        raise RuntimeError("USER_APPROVAL_REQUIRED: confirm dirty checkout or drift overrides explicitly")
    if allow_drift_override:
        if not user_approved or approval_ref is None:
            raise RuntimeError("USER_APPROVAL_REQUIRED: drift overrides require --user-approved and a USER_INPUT --approval-ref")
        approval_boundary = max(
            current_decision_seq(state),
            int(state.get("last_pause_seq") or 0),
            int((state.get("implementation") or {}).get("impl_approval_seq") or 0),
        )
        _validate_approval_ref(session_id, approval_ref, min_seq=approval_boundary + 1)

    if state.get("active_call"):
        ac = state["active_call"]
        if is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid")):
            raise RuntimeError(
                f"CALL_IN_PROGRESS: cannot change phase while {ac.get('participant')} (pid={ac.get('pid')}) is running"
            )
        raise RuntimeError("RECOVERY_REQUIRED: stale active_call exists; run recover first")

    active_blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]
    completed_verdict = None
    test_rework_seq = None

    if new_phase == "implement":
        if state["mode"] in ("discuss", "plan", "review"):
            raise RuntimeError(f"MODE_FORBIDS_IMPLEMENTATION: session mode is {state['mode']}")
        dec = state.get("decision")
        if not dec:
            raise RuntimeError("DECISION_REQUIRED: record a moderator DECISION before entering implement phase")
        if active_blocks:
            raise RuntimeError(
                f"UNRESOLVED_BLOCK: resolve BLOCK #{active_blocks[0]['seq']} with roundtable unblock before implementation"
            )
        impl = state.get("implementer")
        if not impl:
            raise RuntimeError("IMPLEMENTER_REQUIRED: assign an implementer in decision first")
        if state.get("participants", {}).get(impl, {}).get("degraded"):
            raise RuntimeError(f"DEGRADED_PARTICIPANT_ASSIGNED: implementer {impl!r} is degraded; reassign first")
        assigned_revs = state_reviewers(state)
        usable_revs = [r for r in assigned_revs if r != impl and r in active_participants(state)]
        if assigned_revs and not usable_revs:
            raise RuntimeError(
                f"DEGRADED_PARTICIPANT_ASSIGNED: reviewer(s) {', '.join(assigned_revs)!r} are degraded; reassign first"
            )

        dec_id = dec.get("decision_id")
        dec_seq = current_decision_seq(state)
        impl_meta = state["implementation"]
        already_approved_for_dec = implementation_decision_approved(state)
        decision_paths = list(dec.get("allowed_paths") or [])
        if _implementation_scope_required(state):
            scope_error = "AUTO_SCOPE_REQUIRED" if automatic else "SCOPE_REQUIRED"
            raise RuntimeError(f"{scope_error}: the decision must name restricted allowed_paths")
        if not _available_independent_reviewer(state):
            raise RuntimeError("INDEPENDENT_REVIEW_MISSING: implementation needs an available independent reviewer")
        if automatic:
            if state["participants"][impl].get("needs_recovery"):
                raise RuntimeError("IMPLEMENTER_NEEDS_RECOVERY: replace or recover the implementer session first")
            previous_scope = impl_meta.get("approved_allowed_paths") or []
            widened = is_allowed_paths_subset(decision_paths, previous_scope)
            if widened:
                raise RuntimeError(f"AUTO_SCOPE_EXPANSION: user approval is required for {', '.join(widened)}")
            budget = check_preflight_budgets(state, impl, "implement")
            if not budget["allowed"]:
                raise RuntimeError("; ".join(budget["reasons"]))
        elif not already_approved_for_dec:
            if not user_approved:
                raise RuntimeError(
                    "IMPLEMENTATION_APPROVAL_REQUIRED: initial transition from decide to implement requires --user-approved"
                )
        if not automatic and user_approved:
            _validate_approval_ref(session_id, approval_ref, min_seq=dec_seq + 1)

        rev_state = state.get("review") or {}
        # Scope the rework gate to the current decision so REDESIGN -> new DECISION is not blocked.
        has_prior_review = has_review_for_current_decision(state)
        pass_active = bool((state.get("implementation") or {}).get("pass_active", False))
        if has_prior_review and not pass_active:
            if state["usage"]["revisions_used"] > state["limits"]["max_revisions"]:
                raise RuntimeError(
                    f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']})"
                )
            if not rev_state.get("rework_pending"):
                cycle = aggregate_review_cycle(state)
                if cycle["closed"] and cycle["verdict"] == "APPROVE":
                    test_rework_seq = _failed_test_seq(state, cycle["snapshot_id"])
                if state["usage"]["revisions_used"] >= state["limits"]["max_revisions"]:
                    raise RuntimeError(
                        f"MAX_REVISIONS_EXCEEDED ({state['usage']['revisions_used']}/{state['limits']['max_revisions']}; final rework pass already consumed)"
                    )
                if test_rework_seq is None:
                    raise RuntimeError(
                        "REWORK_NOT_AUTHORIZED: re-entering implement after review requires an unconsumed REQUEST_CHANGES verdict or a fresh failed host TEST_RESULT"
                    )

        # Enforce cross-session single writer lock on the active checkout (A05)
        acquire_worktree_write_lock(active_root, session_id, impl)
        try:
            snap = capture_git_snapshot(active_root)
            if automatic:
                if not snap.get("is_git"):
                    raise RuntimeError("AUTO_GIT_REQUIRED: automatic implementation needs a Git checkout")
                if impl_meta.get("pre_impl_snapshot") is None and not is_working_tree_dirty(snap):
                    drift = detect_drift(read_json(baseline_path(session_id)), snap)
                    if drift["drifted"]:
                        raise RuntimeError("EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"]))
            if impl_meta.get("pre_impl_snapshot") is not None:
                violations = check_allowed_paths(
                    scope_changed_files(impl_meta["pre_impl_snapshot"], snap), decision_paths,
                )
                if violations:
                    raise RuntimeError(f"ALLOWED_PATHS_VIOLATION: {', '.join(violations)}")
            if state["implementation"].get("pre_impl_snapshot") is None:
                if is_working_tree_dirty(snap) and not allow_dirty:
                    dirty_count = len(snap.get("files") or {})
                    raise RuntimeError(
                        f"DIRTY_WORKING_TREE: checkout {active_root} has {dirty_count} uncommitted or untracked path(s); "
                        "commit/stash, run in an external git worktree or branch, or pass --allow-dirty"
                    )
                state["implementation"]["pre_impl_snapshot"] = snap
                save_pre_impl_file_copies(session_id, active_root, snap)
            else:
                # Re-entering implement after review/pause: check external drift
                # Drift override is intentionally separate from routine --user-approved!
                drift = detect_drift(state["implementation"]["last_known_snapshot"], snap)
                if drift["drifted"] and not allow_drift_override:
                    state["status"] = "paused"
                    state["halt_reason"] = "EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"])
                    mark_pause_boundary(state)
                    _save_state(session_id, state)
                    raise RuntimeError(state["halt_reason"])
        except BaseException:
            try:
                release_worktree_write_lock(active_root, session_id, force=False)
            except Exception:
                pass
            raise

        if not already_approved_for_dec or (user_approved and approval_ref is not None):
            impl_meta["impl_approved_decision_id"] = dec_id
            impl_meta["impl_approved_decision_seq"] = dec_seq
            impl_meta["approved_allowed_paths"] = list(dec.get("allowed_paths") or [])
            if automatic:
                app_sp, app_role = "system", "system"
                app_meta = automatic_metadata(state)
                app_summary = f"Implementation authorized by auto mode (decision {dec_id})"
                app_reply = dec_seq
                impl_meta["impl_approval_source"] = AUTO_AUTHORIZATION_SOURCE
                impl_meta["impl_user_approval_ref"] = None
            else:
                app_sp, app_role, app_meta = _approval_attribution(state, approval_ref)
                app_summary = f"Implementation approved (decision {dec_id})"
                app_reply = approval_ref
                impl_meta["impl_approval_source"] = app_meta["attested_by"]
                impl_meta["impl_user_approval_ref"] = approval_ref
            app_entry = append_transcript_entry(
                session_id,
                {
                    "speaker": app_sp,
                    "role": app_role,
                    "type": "APPROVAL",
                    "summary": app_summary,
                    "content": redact_secrets(reason or f"Approved entering implement for decision {dec_id}"),
                    "reply_to": app_reply,
                    "evidence": [f"decision:{dec_id}"],
                    "meta": app_meta,
                    "effects": False,
                },
            )
            impl_meta["impl_approval_seq"] = app_entry["seq"]
            state["last_seq"] = app_entry["seq"]
            state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), app_entry["seq"])

        if rev_state.get("rework_pending"):
            state["review"]["rework_pending"] = False
        if test_rework_seq is not None:
            state["usage"]["revisions_used"] += 1
            impl_meta["last_test_rework_seq"] = test_rework_seq
            impl_meta["test_rework_seq"] = test_rework_seq
        state["implementation"]["pass_active"] = True
        state["implementation"]["last_known_snapshot"] = snap
        state["writer"] = impl
        state["status"] = "active"
        state["halt_reason"] = None

    elif new_phase == "review":
        snap = capture_git_snapshot(active_root)
        if effective_approval_mode(state) == "auto" and not allow_drift_override:
            last_known = state["implementation"]["last_known_snapshot"]
            if old_phase == "implement":
                drift = detect_drift(last_known, snap)
                if drift["drifted"]:
                    state["status"] = "paused"
                    state["halt_reason"] = "EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"])
                    mark_pause_boundary(state)
                    _save_state(session_id, state)
                    raise RuntimeError(state["halt_reason"])
        # Review cycle boundary: a completed implement pass (or the first entry for this decision)
        # opens a new cycle. Re-entering with submitted verdicts must not reset them.
        pass_was_active = bool((state.get("implementation") or {}).get("pass_active", False))
        cycle_current = review_cycle_is_current(state)
        open_new_cycle = pass_was_active or not cycle_current
        if not open_new_cycle and _cycle_has_submissions(state):
            cur_target = (state.get("review") or {}).get("cycle_snapshot_id") or (state.get("review") or {}).get("target_snapshot_id")
            if cur_target != snap["snapshot_id"]:
                raise RuntimeError(
                    f"REVIEW_CYCLE_OPEN: review cycle {(state.get('review') or {}).get('review_cycle')} already has "
                    f"submitted verdicts on snapshot {cur_target}; rework must go through phase implement"
                )
        pre_impl = state["implementation"].get("pre_impl_snapshot")
        allowed = (state.get("implementation") or {}).get("allowed_paths") or []
        if pre_impl and allowed:
            violations = check_allowed_paths(scope_changed_files(pre_impl, snap), allowed)
            if violations:
                if state.get("writer"):
                    release_worktree_write_lock(active_root, session_id)
                    state["writer"] = None
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"ALLOWED_PATHS_VIOLATION: implementation modified out-of-scope file(s): {', '.join(violations)}"
                )
                mark_pause_boundary(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])

        # Release write lock before independent review (Section 6.2)
        if state.get("writer"):
            release_worktree_write_lock(active_root, session_id)
            state["writer"] = None
        state["implementation"]["pass_active"] = False
        state["implementation"].pop("test_rework_seq", None)
        state["implementation"]["last_known_snapshot"] = snap
        if open_new_cycle:
            _open_review_cycle(state, snap["snapshot_id"])
        elif not _cycle_has_submissions(state):
            state["review"]["target_snapshot_id"] = snap["snapshot_id"]
            state["review"]["cycle_snapshot_id"] = snap["snapshot_id"]
        if pre_impl:
            diff_info = compute_meeting_diff(session_id, active_root, pre_impl, snap)
            _write_implementation_report_md(session_id, state, diff_info)
        state["status"] = "active"

    elif new_phase == "complete":
        if state.get("writer"):
            release_worktree_write_lock(active_root, session_id)
            state["writer"] = None

        # Full mode always gates on review; standalone review mode gates whenever reviewers are designated.
        # Host-observed run-test is required only in full mode (standalone review never edits code).
        if (
            state["mode"] == "review"
            and not state_reviewers(state)
            and (state.get("review") or {}).get("degraded_reviewers")
            and not user_approved
        ):
            # Reviewers were designated but all were degraded before submitting: never complete silently.
            raise RuntimeError(
                "REVIEWERS_DEGRADED: every designated reviewer "
                f"({', '.join((state.get('review') or {}).get('degraded_reviewers') or [])}) was degraded before "
                "submitting; reassign a reviewer or pass --user-approved to complete without review"
            )
        review_gate = state["mode"] == "full" or (state["mode"] == "review" and bool(state_reviewers(state)))
        if review_gate:
            # Verify independent review + reviewer identity + decision binding + scope + snapshot match (+ observed passing test in full mode)
            assigned_revs = state_reviewers(state)
            impl_now = state.get("implementer")
            if not assigned_revs or (impl_now and impl_now in assigned_revs):
                raise RuntimeError("INDEPENDENT_REVIEW_MISSING: cannot mark complete without independent reviewer")
            rev = state.get("review") or {}
            agg = aggregate_review_cycle(state)
            cur_dec_id = (state.get("decision") or {}).get("decision_id")
            bound_ids = {r.get("decision_id") for r in agg["records"] if r.get("decision_id")}
            if cur_dec_id and bound_ids and bound_ids != {cur_dec_id}:
                raise RuntimeError(
                    f"REVIEW_DECISION_MISMATCH: review bound to {sorted(bound_ids)!r}, current decision is {cur_dec_id!r}"
                )
            if not agg["current"] or not agg["verdicts"]:
                raise RuntimeError(
                    f"REVIEW_NOT_APPROVED: current review verdict is {rev.get('verdict')!r}"
                )
            foreign = [r for r in agg["verdicts"] if r not in agg["expected"] and r not in assigned_revs]
            if foreign:
                raise RuntimeError(
                    f"ASSIGNED_REVIEWER_MISMATCH: review was recorded by {', '.join(foreign)!r}, "
                    f"expected designated reviewer(s) {', '.join(assigned_revs)!r}"
                )
            negatives = {r: v["verdict"] for r, v in agg["verdicts"].items() if v["verdict"] != "APPROVE"}
            if state["mode"] == "full" and negatives:
                raise RuntimeError(
                    f"REVIEW_NOT_APPROVED: current review verdict is {agg['verdict']!r} "
                    f"(negative verdicts: {', '.join(f'{k}={v}' for k, v in sorted(negatives.items()))})"
                )
            missing = [r for r in assigned_revs if r not in agg["verdicts"]]
            if state["mode"] == "full" and (agg["pending"] or missing or not agg["closed"]):
                raise RuntimeError(
                    "REVIEW_NOT_APPROVED: unanimous APPROVE required; pending reviewer(s): "
                    f"{', '.join(dict.fromkeys([*agg['pending'], *missing])) or '-'}"
                )
            review_snapshot_id = agg["snapshot_id"]
            if not agg["closed"] or not review_snapshot_id or (
                state["mode"] == "full"
                and (agg["verdict"] != "APPROVE" or rev.get("approved_snapshot_id") != review_snapshot_id)
            ):
                raise RuntimeError(
                    f"REVIEW_NOT_APPROVED: current review verdict is {rev.get('verdict')!r}"
                )
            stale = [r for r, v in agg["verdicts"].items() if v.get("snapshot_id") != review_snapshot_id]
            if stale:
                raise RuntimeError(
                    f"REVIEW_NOT_APPROVED: verdicts from {', '.join(stale)!r} target a different snapshot"
                )
            cur_snap = capture_git_snapshot(active_root)
            pre_impl = (state.get("implementation") or {}).get("pre_impl_snapshot")
            allowed = (state.get("implementation") or {}).get("allowed_paths") or []
            if pre_impl and allowed:
                violations = check_allowed_paths(scope_changed_files(pre_impl, cur_snap), allowed)
                if violations:
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"ALLOWED_PATHS_VIOLATION: out-of-scope file(s) present at completion: {', '.join(violations)}"
                    )
                    mark_pause_boundary(state)
                    _save_state(session_id, state)
                    raise RuntimeError(state["halt_reason"])
            if cur_snap["snapshot_id"] != review_snapshot_id:
                state["status"] = "paused"
                action = "review approval" if state["mode"] == "full" else "review"
                state["halt_reason"] = (
                    f"POST_REVIEW_DRIFT: worktree changed after {action} "
                    f"({review_snapshot_id} -> {cur_snap['snapshot_id']})"
                )
                mark_pause_boundary(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])

            last_test = (state.get("implementation") or {}).get("last_test") or {}
            if state["mode"] == "full" and not _passing_test_on_snapshot(last_test, cur_snap["snapshot_id"]):
                if last_test.get("status") != "pass":
                    raise RuntimeError(
                        f"TESTS_NOT_PASSED: cannot mark complete with test status={last_test.get('status', 'not_run')!r}"
                    )
                if not last_test.get("observed") or last_test.get("exit_code") != 0:
                    raise RuntimeError(
                        "TESTS_NOT_OBSERVED: full-mode completion requires host-executed `roundtable run-test` with exit_code=0"
                    )
                if last_test.get("mutated_tree"):
                    raise RuntimeError("TEST_MUTATED_TREE: completion requires a test that leaves the snapshot unchanged")
                raise RuntimeError(
                    f"TESTS_STALE: passing test was on snapshot {last_test.get('snapshot_id')}, "
                    f"current snapshot is {cur_snap['snapshot_id']}"
                )
            completed_verdict = agg["verdict"]

        state["status"] = "completed"
        state["halt_reason"] = None

    elif new_phase == "paused":
        if state.get("writer"):
            release_worktree_write_lock(active_root, session_id)
            state["writer"] = None
        state["status"] = "paused"
        if reason:
            state["halt_reason"] = reason
        mark_pause_boundary(state)

    elif new_phase == "aborted":
        if state.get("writer"):
            release_worktree_write_lock(active_root, session_id)
            state["writer"] = None
        state["status"] = "aborted"
        state["halt_reason"] = reason or "Aborted by user"

    else:
        # discuss / decide
        if state.get("writer"):
            release_worktree_write_lock(active_root, session_id)
            state["writer"] = None
        state["status"] = "active"

    rounds = blind_discussion_state(state)
    if rounds is not None and new_phase not in ("discuss", "paused"):
        _end_blind_rounds(rounds, "phase_exit")
    state["phase"] = new_phase
    committed = append_transcript_entry(
        session_id,
        {
            "speaker": "system",
            "role": "system",
            "type": "PHASE_CHANGE",
            "summary": f"Phase change: {old_phase} -> {new_phase}",
            "content": reason or f"Phase changed from {old_phase} to {new_phase}",
            "evidence": [f"#{test_rework_seq}"] if test_rework_seq is not None else [],
            **({"meta": automatic_metadata(state)} if automatic else {}),
            "effects": False,
        },
    )
    state["last_seq"] = committed["seq"]
    state["effects_applied_seq"] = max(int(state.get("effects_applied_seq", 0)), committed["seq"])
    _save_state(session_id, state)

    return {
        "old_phase": old_phase,
        "new_phase": new_phase,
        "status": state["status"],
        "writer": state.get("writer"),
        "work_root": work_root(state),
        "entry": committed,
        **({"verdict": completed_verdict} if completed_verdict is not None else {}),
    }


def pause_session(session_id: str, reason: str = "Paused by user") -> dict[str, Any]:
    return transition_phase(session_id, "paused", reason=reason)


def set_approval_mode(session_id: str, mode: str, user_input_ref: int | None = None) -> dict[str, Any]:
    """Change authorization at the safe boundary between write calls."""
    require_approval_host()
    if mode not in ("manual", "auto"):
        raise ValueError("INVALID_APPROVAL_MODE: expected manual or auto")
    while True:
        with session_lock(session_id):
            state = _load_state(session_id)
            call = state.get("active_call") or {}
            if mode != "manual" or effective_approval_mode(state) == "manual" or call.get("mode") != "write":
                return _set_approval_mode_locked(session_id, state, mode, user_input_ref)
            if _active_call_is_stale(call):
                raise RuntimeError("RECOVERY_REQUIRED: recover the interrupted write before disabling auto")
        # Wait without holding the lock so the write can finish its integrity check.
        time.sleep(0.2)


def _set_approval_mode_locked(
    session_id: str, state: dict[str, Any], mode: str, user_input_ref: int | None,
) -> dict[str, Any]:
    setting = state["approval"]
    old_mode = setting["mode"]
    if mode == old_mode:
        return {"approval_mode": mode, "approval_mode_source": setting["source"], "changed": False}
    _require_no_active_write_call(state)
    if mode == "auto":
        if setting["repo_requires_manual"]:
            raise RuntimeError("APPROVAL_MODE_REPO_MANUAL: this repository requires manual approval")
        if state["status"] in ("completed", "aborted"):
            raise RuntimeError("APPROVAL_MODE_SESSION_ENDED: cannot enable auto on a closed session")
        if user_input_ref is None:
            raise RuntimeError("USER_APPROVAL_REQUIRED: pass --user-input-ref for the user's request to enable auto")
    if user_input_ref is not None:
        _validate_approval_ref(session_id, user_input_ref, min_seq=setting.get("changed_seq", 1) + 1)
    transcript = read_transcript(session_id)
    if transcript and transcript[-1]["seq"] != state["last_seq"]:
        raise RuntimeError("RECOVERY_REQUIRED: reconcile the transcript before changing approval mode")

    source = "user_input" if user_input_ref is not None else "host_disable"
    entry = append_transcript_entry(session_id, {
        "speaker": "system", "role": "system", "type": "APPROVAL",
        "summary": f"Approval mode changed from {old_mode} to {mode}",
        "content": "Changed the session's Roundtable approval mode.",
        "reply_to": user_input_ref, "evidence": [], "effects": True,
        "meta": {"old_approval_mode": old_mode, "approval_mode": mode, "approval_mode_source": source},
    })
    state["last_seq"] = entry["seq"]
    _apply_speech_act_effects(session_id, state, entry)
    _save_state(session_id, state)
    return {"approval_mode": mode, "approval_mode_source": source, "changed": True, "entry": entry}


def _refund_reserved_attempt(state: dict[str, Any], active_call: dict[str, Any]) -> None:
    usage = state["usage"]
    usage["total_calls_attempted"] -= 1
    # Legacy reservations lack the flag. Phase transitions already require clearing active_call.
    if active_call.get("reserved_in_discussion", state["phase"] == "discuss"):
        usage["discussion_calls_attempted"] -= 1
    usage["participants"][active_call["participant"]]["attempts"] -= 1


def _apply_delivered_cursors(participant: dict[str, Any], delivery: dict[str, Any], seq: int) -> None:
    cursor = max(int(participant["cursor"]), int(delivery.get("delivered_up_to_seq", participant["cursor"])))
    knowledge_cursor = max(
        int(participant.get("knowledge_cursor", 0)), int(delivery.get("delivered_knowledge_seq", 0))
    )
    upper_seq = int(delivery.get("upper_seq", 0))
    knowledge_upper_seq = delivery.get("knowledge_upper_seq")
    if knowledge_upper_seq is not None:
        cursor = min(cursor, upper_seq)
        knowledge_cursor = min(knowledge_cursor, int(knowledge_upper_seq))
    elif (
        delivery.get("truncated_remaining", 0) == 0
        and not delivery.get("single_entry_truncated")
        and not delivery.get("blind_filtered")
        and seq == upper_seq + 1
    ):
        cursor = max(cursor, seq)
    participant.update(cursor=cursor, knowledge_cursor=knowledge_cursor)
    # Record the framing this session now holds; a delivery without it clears the hash so the next call is full.
    participant["framing_hash"] = delivery.get("framing_hash")


def recover_session(session_id: str) -> dict[str, Any]:
    """Repair torn JSONL tail, reconcile interrupted active_call without duplicate commit/count, check drift (A07, A14)."""
    with session_lock(session_id):
        state = _load_state(session_id)
        ac = state.get("active_call")
        if ac and ac.get("mode") == "write" and (is_pid_alive(ac.get("pid")) or is_pid_alive(ac.get("host_pid"))):
            return {
                "session_id": session_id,
                "in_progress": True,
                "active_call": ac,
                "actions": [],
                "message": f"Write invocation {ac.get('invocation_id')} is active; wait before recovering",
            }

        repair_info = repair_transcript_tail(session_id)
        transcript = read_transcript(session_id)
        actions: list[str] = []

        if repair_info.get("repaired"):
            actions.append(f"Quarantined {repair_info['quarantined_count']} corrupt JSONL line(s)")

        active_root = work_root(state)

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

            meta = (matched or {}).get("meta") or {}
            elapsed = meta.get("elapsed_seconds")
            if elapsed is None and (matched is not None or pid is not None):
                # With no observed end time, bound the estimate to avoid charging host downtime.
                now = time.time()
                elapsed = min(
                    max(0.0, now - float(ac.get("started_epoch", now))),
                    state["limits"]["max_call_seconds"],
                )

            if matched is not None:
                # Crash happened AFTER transcript append, BEFORE state save!
                p_state = state["participants"][participant]
                if meta.get("native_session_id"):
                    p_state["native_session_id"] = meta["native_session_id"]
                    p_state["needs_recovery"] = False
                _apply_delivered_cursors(p_state, ac, int(matched["seq"]))

                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=True,
                    elapsed_seconds=float(elapsed),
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
                    record_call_usage(
                        state,
                        invocation_id=inv_id,
                        participant=participant,
                        succeeded=False,
                        elapsed_seconds=float(elapsed),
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
                        mark_pause_boundary(state)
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
    *,
    force_rebind: bool = False,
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
        _require_no_active_write_call(state)
        bound_host = session_host(state)
        existing = state.get("host_conversation_id")
        conversation_id = host_conversation_id or existing
        if conversation_id and existing and conversation_id != existing and not force_rebind:
            mismatch = "AGY_CONVERSATION_MISMATCH" if bound_host == DEFAULT_HOST else "HOST_CONVERSATION_MISMATCH"
            raise RuntimeError(
                f"{mismatch}: session {session_id} is bound to {bound_host} conversation {existing}, "
                f"not {conversation_id}. Switch to that conversation or pass --force-rebind if it was lost."
            )
        if conversation_id:
            state["host_conversation_id"] = conversation_id

        halt = state.get("halt_reason") or ""
        availability_halt = halt.startswith(("AUTH_EXPIRED (", "QUOTA_EXCEEDED (", "CLI_UNAVAILABLE ("))
        if state["status"] == "paused" and (not halt or availability_halt):
            state["status"] = "active"
            state["halt_reason"] = None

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
        _require_no_active_write_call(state)
        _validate_sub_cli(state, participant, "replace", active=False)
        p = state["participants"][participant]
        old_sid = p.get("native_session_id")
        old_gen = int(p.get("session_generation", 1))
        blind = blind_discussion_state(state) is not None
        recovery_cursor = 0 if blind else int(state.get("summary_watermark_seq", 0))
        recovery_context = "transcript and knowledge" if blind else "summary + delta"
        p.setdefault("replaced_history", []).append(
            {
                "generation": old_gen,
                "old_session_id": old_sid,
                "reason": reason,
                "replaced_at": utc_now(),
                "recovery_cursor": recovery_cursor,
            }
        )
        p["native_session_id"] = None
        p["session_generation"] = old_gen + 1
        p["needs_recovery"] = True
        p["framing_hash"] = None

        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "system",
                "role": "system",
                "type": "RECOVERY",
                "summary": f"{participant} native session rotated (gen {old_gen} -> {old_gen + 1})",
                "content": f"Reason: {reason}. Roundtable ID {session_id} preserved; next call will rehydrate from {recovery_context}.",
                "evidence": [] if blind else [f"summary_watermark:#{recovery_cursor}"],
            },
        )
        state["last_seq"] = committed["seq"]
        _save_state(session_id, state)
        return {
            "participant": participant,
            "old_session_id": old_sid,
            "new_generation": p["session_generation"],
            "recovery_cursor": recovery_cursor,
            "entry": committed,
        }


def override_limit(
    session_id: str,
    limit_name: str,
    new_value: int,
    reason: str,
    user_approved: bool,
) -> dict[str, Any]:
    require_approval_host()
    if not user_approved:
        raise RuntimeError("USER_APPROVAL_REQUIRED: pass --user-approved to override operational limits")
    if limit_name not in DEFAULT_LIMITS:
        raise ValueError(f"Unknown limit: {limit_name}. Valid: {sorted(DEFAULT_LIMITS)}")
    if new_value < 1:
        raise ValueError("Limit value must be >= 1")
    validate_config_entry(f"limits.{limit_name}", new_value)
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        old_val = state["limits"][limit_name]
        state["limits"][limit_name] = int(new_value)
        rec = {
            "limit": limit_name,
            "old_value": old_val,
            "new_value": int(new_value),
            "reason": reason,
            "ts": utc_now(),
            "authorization_source": "user_approved",
        }
        state.setdefault("limit_overrides", []).append(rec)
        halt = state.get("halt_reason") or ""
        revision_hold = halt.startswith("MAX_REVISIONS_EXCEEDED")
        resume_rework = (
            revision_hold and limit_name == "max_revisions" and new_value >= state["usage"]["revisions_used"]
        )
        if resume_rework and state["mode"] == "full" and state["phase"] == "review":
            cycle = aggregate_review_cycle(state)
            if cycle["closed"] and cycle["verdict"] == "REQUEST_CHANGES":
                state["review"]["rework_pending"] = True
        if (
            state.get("status") == "paused" and halt and not halt.startswith("SESSION_STATE_TAMPERED")
            and (not revision_hold or resume_rework)
        ):
            state["status"] = "active"
            state["halt_reason"] = None
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": "user",
                "role": "user",
                "type": "BUDGET_OVERRIDE",
                "summary": f"Limit adjusted: {limit_name} {old_val} -> {new_value}",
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
        _require_no_active_write_call(state)
        if blind_discussion_state(state) is not None:
            raise RuntimeError("SUMMARY_FORBIDDEN_DURING_BLIND_ROUND: wait until blind discussion ends")
        wm = int(watermark_seq) if watermark_seq is not None else int(state["last_seq"])
        spath = session_dir(session_id) / "summary.md"
        header = f"# Roundtable Summary ({session_id})\n\n- **Watermark**: #{wm}\n- **Updated**: {utc_now()}\n\n"
        atomic_write_text(spath, header + redact_secrets(content.strip()) + "\n")
        state["summary_watermark_seq"] = wm
        _save_state(session_id, state)
        return {"summary_path": str(spath), "watermark_seq": wm}


def add_knowledge(session_id: str, fact: str | list[str], source: str = "host") -> dict[str, Any]:
    """Add one fact or a batch of facts under a single lock; the return shape is the same for both."""
    facts = [fact] if isinstance(fact, str) else list(fact)
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        rounds = blind_discussion_state(state)
        after_seq = None
        if rounds is not None:
            # The committed transcript can be ahead of state following a crash.
            transcript = read_transcript(session_id, ignore_corrupt_tail=True)
            after_seq = int(transcript[-1]["seq"]) if transcript else 0
        added = _add_knowledge_entries(state, session_id, facts, source, after_seq=after_seq)
        if (
            added and rounds is not None and rounds["current_round"] == 1
            and not rounds["submitted"] and not rounds.get("barrier_locked") and not state.get("active_call")
        ):
            rounds["round_barrier_k_seq"] = added[-1]["k_seq"]
        _save_state(session_id, state)
        return {
            "knowledge_path": str(session_dir(session_id) / "knowledge.md"),
            "added": added,
            "total_entries": len(state.get("knowledge_entries") or []),
        }


def snapshot_action(session_id: str, kind: str = "check") -> dict[str, Any]:
    with session_lock(session_id):
        state = _load_state(session_id)
        if kind in ("baseline", "pre_impl", "post_impl", "review_target"):
            _require_no_active_write_call(state)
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
                violations = check_allowed_paths(scope_changed_files(pre_impl, snap), allowed)
            if violations:
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"ALLOWED_PATHS_VIOLATION: host implementation modified out-of-scope file(s): {', '.join(violations)}"
                )
                mark_pause_boundary(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])
            state["implementation"]["last_known_snapshot"] = snap
            if pre_impl and diff_info:
                _write_implementation_report_md(session_id, state, diff_info)
            _save_state(session_id, state)
        elif kind == "review_target":
            # Never let a republished target silently reset a cycle that already holds verdicts.
            open_standalone_cycle = False
            pass_active_now = bool((state.get("implementation") or {}).get("pass_active", False))
            if review_cycle_is_current(state) and _cycle_has_submissions(state) and not pass_active_now:
                rev_now = state.get("review") or {}
                cur_target = rev_now.get("cycle_snapshot_id") or rev_now.get("target_snapshot_id")
                if snap["snapshot_id"] != cur_target:
                    agg_now = aggregate_review_cycle(state)
                    if state.get("mode") == "review" and agg_now["closed"] and state.get("phase") == "review":
                        open_standalone_cycle = True
                    else:
                        raise RuntimeError(
                            f"REVIEW_CYCLE_OPEN: review cycle {rev_now.get('review_cycle')} already has submitted "
                            f"verdicts on snapshot {cur_target}; "
                            + (
                                "wait until every designated reviewer has submitted"
                                if state.get("mode") == "review"
                                else "rework must go through phase implement"
                            )
                        )
            allowed = (state.get("implementation") or {}).get("allowed_paths") or []
            violations = []
            if pre_impl and allowed:
                violations = check_allowed_paths(scope_changed_files(pre_impl, snap), allowed)
            if violations:
                state["status"] = "paused"
                state["halt_reason"] = (
                    f"ALLOWED_PATHS_VIOLATION: cannot publish review target with out-of-scope file(s): {', '.join(violations)}"
                )
                mark_pause_boundary(state)
                _save_state(session_id, state)
                raise RuntimeError(state["halt_reason"])
            state["implementation"]["last_known_snapshot"] = snap
            if open_standalone_cycle:
                _open_review_cycle(state, snap["snapshot_id"])
            else:
                state["review"]["target_snapshot_id"] = snap["snapshot_id"]
                if review_cycle_is_current(state) and not _cycle_has_submissions(state):
                    state["review"]["cycle_snapshot_id"] = snap["snapshot_id"]
            if pre_impl and diff_info:
                _write_implementation_report_md(session_id, state, diff_info)
            _save_state(session_id, state)

        return {"kind": kind, "work_root": active_root, "snapshot": snap, "drift": drift, "meeting_diff": diff_info}


def delete_session(session_id: str, user_approved: bool) -> dict[str, Any]:
    require_approval_host()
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
        # Hand over every reviewer's findings from the latest cycle of this decision, not just the last record.
        last_cycle, last_cycle_records = latest_cycle_records_for_decision(state)
        # The decision and cycle are carried once at the top level, so per-record copies drop them;
        # verdict, severity, findings, and unverified_scope stay on every record.
        envelope = ("ts", "decision_id", "decision_recorded_seq", "review_cycle")
        handoff: dict[str, Any] = {
            "decision": state["decision"],
            "work_root": work_root(state),
            "allowed_paths": (state.get("implementation") or {}).get("allowed_paths") or [],
            "last_review": [{k: v for k, v in r.items() if k not in envelope} for r in last_cycle_records],
        }
        if last_cycle_records:
            handoff["last_review_cycle"] = {"review_cycle": last_cycle}
        return redact_secrets_deep(handoff)
    return None


_IMMUTABLE_WRITE_TURN_FILES: tuple[str, ...] = (
    "transcript.jsonl",
    "baseline.json",
    "decision.md",
    "knowledge.md",
    "summary.md",
    "pre_impl_files/manifest.json",
)


def _hash_session_file(path: Path) -> str | None:
    if lstat_is_link_like(path):
        return "__SYMLINK__"
    if not path.exists():
        return None
    if not path.is_file():
        return "__NONFILE__"
    try:
        fd = open_regular_nofollow(str(path))
    except OSError:
        return "__UNREADABLE__"
    try:
        with os.fdopen(fd, "rb") as fh:
            return hashlib.sha256(fh.read()).hexdigest()
    except OSError:
        return "__UNREADABLE__"


def _state_integrity_digest(state: dict[str, Any]) -> str:
    """Digest all state.json fields that must stay immutable during a sub-CLI write turn."""
    norm = copy.deepcopy(state)
    norm.pop("updated_at", None)
    ac = norm.get("active_call")
    if isinstance(ac, dict):
        ac.pop("pid", None)
        ac.pop("last_activity", None)
    raw = json.dumps(norm, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode("utf-8")
    return hashlib.sha256(raw).hexdigest()


def _capture_session_integrity(session_id: str, state: dict[str, Any]) -> dict[str, Any]:
    sdir = session_dir(session_id)
    return {
        "state_digest": _state_integrity_digest(state),
        "trusted_state": copy.deepcopy(state),
        "files": {rel: _hash_session_file(sdir / rel) for rel in _IMMUTABLE_WRITE_TURN_FILES},
    }


def _check_session_integrity(
    session_id: str,
    loaded_state: dict[str, Any] | None,
    pre: dict[str, Any],
) -> list[str]:
    reasons: list[str] = []
    if loaded_state is None:
        reasons.append("state.json corrupted or unreadable")
    elif _state_integrity_digest(loaded_state) != pre["state_digest"]:
        reasons.append("state.json modified unexpectedly during write turn")
    sdir = session_dir(session_id)
    for rel, expected in pre["files"].items():
        actual = _hash_session_file(sdir / rel)
        if actual != expected:
            reasons.append(f"{rel} modified unexpectedly during write turn")
    return reasons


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
    """Host-only invocation of a configured sub-CLI with full safety, budget, and idempotency guarantees."""
    if os.environ.get("ROUNDTABLE_SUBCLI") == "1":
        raise RuntimeError("RECURSIVE_INVOCATION_FORBIDDEN: sub-CLIs may never invoke roundtable sub-CLIs")
    if role == "moderator":
        raise ValueError(
            "MODERATOR_NOT_SUBCLI: moderator is the interactive host and cannot be invoked as a sub-CLI"
        )
    if role not in ("participant", "implementer", "reviewer"):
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
                raise RuntimeError("RECOVERY_REQUIRED: run `roundtable recover` before starting a new call")

            if state["status"] != "active":
                raise RuntimeError(
                    f"SESSION_NOT_ACTIVE: status={state['status']}, halt_reason={state.get('halt_reason')}"
                )

            if role == "reviewer":
                if state["phase"] != "review":
                    raise RuntimeError(f"REVIEW_FORBIDDEN_IN_PHASE: phase is {state['phase']}, expected review")
                if state.get("implementer") == participant:
                    raise RuntimeError("INDEPENDENT_REVIEW_VIOLATION: implementer cannot be invoked as reviewer")
                _check_review_submission_allowed(state, participant)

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
                if not implementation_decision_approved(state):
                    raise RuntimeError("IMPLEMENTATION_APPROVAL_REQUIRED: approve the current DECISION before writing")
                if effective_approval_mode(state) == "auto":
                    if pending_auto_input(state, transcript) is not None or _pending_user_directive(state, active_participants(state)):
                        raise RuntimeError("PENDING_USER_INPUT: address the user directive before writing")
                    questions = _unresolved_questions(state, transcript)
                    if questions:
                        raise RuntimeError(f"UNRESOLVED_QUESTION: address question(s) {questions} before writing")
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
                        mark_pause_boundary(state)
                        _save_state(session_id, state)
                        raise RuntimeError(state["halt_reason"])

                acquire_worktree_write_lock(active_root, session_id, participant)

            preflight = check_preflight_budgets(state, participant, state["phase"])
            if not preflight["allowed"]:
                reason = "; ".join(preflight["reasons"])
                state["status"] = "paused"
                state["halt_reason"] = reason
                mark_pause_boundary(state)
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
            eff_effort = effort or (state.get("participant_efforts") or {}).get(participant) or resolve_turn_effort(
                participant, state.get("profile"), role, prompt_pkg["call_kind"]
            )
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
            timeout_sec = state["limits"]["max_call_seconds"]
            rounds = blind_discussion_state(state)
            reserved_blind_round = rounds["current_round"] if rounds is not None else None
            if rounds is not None:
                rounds["barrier_locked"] = True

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
                "knowledge_upper_seq": prompt_pkg["knowledge_upper_seq"],
                "truncated_remaining": prompt_pkg["truncated_remaining"],
                "single_entry_truncated": prompt_pkg["single_entry_truncated"],
                "blind_filtered": bool(prompt_pkg.get("blind_filtered")),
                "framing_hash": prompt_pkg.get("framing_hash"),
                "pre_turn_snapshot_id": pre_turn_snapshot["snapshot_id"] if pre_turn_snapshot else None,
            }
            _save_state(session_id, state)
            pre_integrity = _capture_session_integrity(session_id, state) if mode == "write" else None

        # Phase 2: spawn sub-CLI outside session lock so read-only `roundtable status` works mid-call.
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

        call_started = time.monotonic()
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
                role=role,
            )
        except BaseException:
            elapsed = time.monotonic() - call_started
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
                            elapsed_seconds=elapsed,
                            prompt_bytes=prompt_pkg["prompt_bytes"],
                            token_report=None,
                            native_session_id=native_sid,
                            is_retry=(retry_count > 0),                        )
                    else:
                        _refund_reserved_attempt(st_cleanup, ac_cleanup)
                    _save_state(session_id, st_cleanup)
                    if mode == "write":
                        update_worktree_lock_pid(active_root, session_id, None, None, expected_invocation_id=inv_id)
            raise

        # Runner diagnostics (for example WINDOWS_SANDBOX_UNSET); retries must not repeat them.
        for runner_warning in result.get("warnings") or []:
            if runner_warning not in warnings:
                warnings.append(runner_warning)

        # Phase 3: validate ownership & post-conditions, commit transcript FIRST, then update state atomically
        with session_lock(session_id):
            if mode == "write" and pre_integrity is not None:
                try:
                    loaded_state: dict[str, Any] | None = _load_state(session_id)
                except Exception:
                    loaded_state = None
                tamper_reasons = _check_session_integrity(session_id, loaded_state, pre_integrity)
                if tamper_reasons:
                    update_worktree_lock_pid(active_root, session_id, None, None, expected_invocation_id=inv_id)
                    trusted = copy.deepcopy(pre_integrity["trusted_state"])
                    if result.get("spawned") is not False:
                        record_call_usage(
                            trusted,
                            invocation_id=inv_id,
                            participant=participant,
                            succeeded=False,
                            elapsed_seconds=result.get("elapsed_seconds", 0.0),
                            prompt_bytes=prompt_pkg["prompt_bytes"],
                            token_report=result.get("usage"),
                            native_session_id=native_sid,
                            is_retry=(retry_count > 0),                        )
                    else:
                        _refund_reserved_attempt(trusted, trusted.get("active_call") or {})
                    trusted["active_call"] = None
                    trusted["status"] = "paused"
                    trusted["halt_reason"] = "SESSION_STATE_TAMPERED: " + "; ".join(tamper_reasons)
                    mark_pause_boundary(trusted)
                    write_diagnostic_log(
                        session_id,
                        f"session-tampered-{participant}",
                        {
                            "invocation_id": inv_id,
                            "participant": participant,
                            "reasons": tamper_reasons,
                        },
                    )
                    warnings.extend(check_80pct_warnings(trusted))
                    _save_state(session_id, trusted)
                    return {
                        "ok": False,
                        "invocation_id": inv_id,
                        "participant": participant,
                        "error_type": "SESSION_STATE_TAMPERED",
                        "error_message": trusted["halt_reason"],
                        "task_truncated": prompt_pkg["task_truncated"],
                        "path_violations": [],
                        "cursor": trusted["participants"][participant]["cursor"],
                        "status": trusted["status"],
                        "halt_reason": trusted["halt_reason"],
                        "warnings": warnings,
                    }
                state = loaded_state
                assert state is not None
            else:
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
                    if eff_allowed_paths:
                        changed = scope_changed_files(pre_turn_snapshot, post_snap)
                        path_violations = check_allowed_paths(changed, eff_allowed_paths)
                    # Only advance last_known_snapshot if write stayed within allowed_paths!
                    if not path_violations:
                        state["implementation"]["last_known_snapshot"] = post_snap

                # Validate review invariants BEFORE committing to transcript.jsonl!
                try:
                    _validate_target(state, speech_act.get("target"))
                    if isinstance(speech_act.get("review"), dict) and role != "reviewer":
                        raise RuntimeError(
                            f"REVIEW_ROLE_REQUIRED: review verdicts are accepted only from role=reviewer invocations, not role={role}"
                        )
                    _validate_decision_and_review(
                        state,
                        participant,
                        speech_act["type"],
                        None,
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
                        is_retry=(retry_count > 0),                    )
                    if extracted_sid:
                        state["participants"][participant]["native_session_id"] = extracted_sid
                    state["active_call"] = None
                    if path_violations:
                        state["status"] = "paused"
                        state["halt_reason"] = (
                            f"ALLOWED_PATHS_VIOLATION: {participant} modified out-of-scope file(s): {', '.join(path_violations)} "
                            f"(and policy error: {exc})"
                        )
                        mark_pause_boundary(state)
                    elif "SNAPSHOT_MISMATCH" in str(exc):
                        state["status"] = "paused"
                        state["halt_reason"] = str(exc)
                        mark_pause_boundary(state)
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
                    "effects": True,
                    "meta": {
                        "native_session_id": extracted_sid,
                        "elapsed_seconds": result["elapsed_seconds"],
                        "prompt_bytes": prompt_pkg["prompt_bytes"],
                        "call_kind": prompt_pkg["call_kind"],
                        "effort": eff_effort,
                        "blind_round": reserved_blind_round,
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

                _apply_delivered_cursors(p_state, prompt_pkg, int(committed["seq"]))

                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=True,
                    elapsed_seconds=result["elapsed_seconds"],
                    prompt_bytes=prompt_pkg["prompt_bytes"],
                    token_report=token_report,
                    native_session_id=extracted_sid,
                    is_retry=(retry_count > 0),                )

                _apply_speech_act_effects(session_id, state, committed)
                state["active_call"] = None

                warnings.extend(check_80pct_warnings(state))

                if path_violations:
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"ALLOWED_PATHS_VIOLATION: {participant} modified out-of-scope file(s): {', '.join(path_violations)}"
                    )
                    mark_pause_boundary(state)

                tb = (state.get("token_budgets") or {}).get(participant)
                if tb:
                    spent = get_participant_total_tokens(state["usage"]["participants"][participant])
                    if spent >= int(tb["max_tokens"]):
                        warnings.append(
                            f"{participant} token budget reached ({spent:,}/{int(tb['max_tokens']):,}) — next call will be halted"
                        )
                    elif tb.get("strict") and state["usage"]["participants"][participant]["tokens"]["unmeasured_calls"] > 0:
                        warnings.append(
                            f"{participant} made an unmeasured call while a required token budget is set — next automatic call will be held"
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
                failed_sid = result.get("native_session_id") or native_sid
                record_call_usage(
                    state,
                    invocation_id=inv_id,
                    participant=participant,
                    succeeded=False,
                    elapsed_seconds=result.get("elapsed_seconds", 0.0),
                    prompt_bytes=prompt_pkg["prompt_bytes"],
                    token_report=result.get("usage"),
                    native_session_id=failed_sid,
                    is_retry=(retry_count > 0),                )
                if failed_sid and err_type != "SESSION_NOT_FOUND":
                    p_state = state["participants"][participant]
                    p_state["native_session_id"] = failed_sid
                    p_state["needs_recovery"] = False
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
                    "timeout_hint": result.get("timeout_hint"),
                    "cursor_preserved": state["participants"][participant]["cursor"],
                },
            )
            state["active_call"] = None
            if spawned:
                warnings.extend(check_80pct_warnings(state))

            if err_type == "SESSION_NOT_FOUND":
                state["participants"][participant]["needs_recovery"] = True
                state["participants"][participant]["framing_hash"] = None
            elif err_type in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE"):
                state["status"] = "paused"
                state["halt_reason"] = f"{err_type} ({participant}): {err_msg}"
                mark_pause_boundary(state)

            if mode == "write" and pre_turn_snapshot is not None:
                cur_snap = capture_git_snapshot(active_root)
                if cur_snap["snapshot_id"] != pre_turn_snapshot["snapshot_id"]:
                    fail_violations = []
                    if eff_allowed_paths:
                        changed = scope_changed_files(pre_turn_snapshot, cur_snap)
                        fail_violations = check_allowed_paths(changed, eff_allowed_paths)
                    viol_suffix = f"; ALLOWED_PATHS_VIOLATION: {', '.join(fail_violations)}" if fail_violations else ""
                    state["status"] = "paused"
                    state["halt_reason"] = (
                        f"PARTIAL_WRITE_AFTER_FAILURE: {participant} failed ({err_type}) after modifying worktree "
                        f"({pre_turn_snapshot['snapshot_id']} -> {cur_snap['snapshot_id']}){viol_suffix}; inspect diff before resuming"
                    )
                    mark_pause_boundary(state)

            _save_state(session_id, state)
            can_degrade = (
                participant in SUB_CLIS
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
                    f"roundtable degrade {session_id} --drop {participant} --reason \"{err_type}\" --user-approved"
                    if can_degrade
                    else None
                ),
                "log_file": str(log_path),
                "status": state["status"],
                "halt_reason": state.get("halt_reason"),
                "warnings": warnings,
            }

            # Retry transient read-only failures once.
            if (
                mode == "read-only"
                and err_type == "TRANSIENT_ERROR"
                and retry_count == 0
                and state["status"] == "active"
            ):
                retry_count += 1
                continue

            return last_error


def _degrade_role_changes(
    state: dict[str, Any], participant: str
) -> tuple[list[str], list[dict[str, Any]]]:
    cleared_roles = []
    submitted = []
    if state.get("implementer") == participant:
        cleared_roles.append("implementer")
    if participant in state_reviewers(state) or participant in ((state.get("review") or {}).get("reviewers") or []):
        submitted = [r for r in current_cycle_records(state) if r.get("reviewer") == participant]
        if not submitted:
            cleared_roles.append("reviewer")
    return cleared_roles, submitted


def _apply_degrade(session_id: str, state: dict[str, Any], participant: str) -> None:
    cleared_roles, submitted = _degrade_role_changes(state, participant)
    state["participants"][participant]["degraded"] = True
    state["queue"] = [q for q in (state.get("queue") or []) if q.get("speaker") != participant]

    if "implementer" in cleared_roles:
        state["implementer"] = None
    if "reviewer" in cleared_roles:
        set_state_reviewers(state, [r for r in state_reviewers(state) if r != participant])
        review = state.setdefault("review", {})
        review["reviewers"] = [r for r in (review.get("reviewers") or []) if r != participant]
        removed = review.setdefault("degraded_reviewers", [])
        if participant not in removed:
            removed.append(participant)
    for verdict in submitted:
        verdict["degraded_after_submit"] = True
    if (submitted or "reviewer" in cleared_roles) and review_cycle_is_current(state):
        _apply_review_cycle_outcome(state)
        _render_review_md(session_id, state)

    # Only a matching CLI-availability failure can be cleared by degrade.
    halt_str = str(state.get("halt_reason") or "")
    safe_degrade_prefixes = tuple(
        f"{code} ({participant}):"
        for code in ("AUTH_EXPIRED", "QUOTA_EXCEEDED", "CLI_UNAVAILABLE", "CLI_ERROR", "SCHEMA_VALIDATION_FAILED")
    )
    if state.get("status") == "paused" and halt_str.startswith(safe_degrade_prefixes):
        state["status"] = "active"
        state["halt_reason"] = None


def degrade_participant(
    session_id: str,
    participant: str,
    reason: str,
    user_approved: bool,
    approval_ref: int | None = None,
) -> dict[str, Any]:
    """Drop a failed sub-CLI into 2-way mode ONLY after reporting to the user and obtaining approval."""
    require_approval_host()
    if not user_approved:
        raise RuntimeError(
            "USER_APPROVAL_REQUIRED: report the failure to the user and confirm before passing --user-approved to degrade"
        )
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
        _validate_sub_cli(state, participant, "degrade", active=False)
        if state["participants"][participant].get("degraded"):
            raise RuntimeError(f"ALREADY_DEGRADED: {participant} is already degraded")
        if len(active_participants(state)) <= 2:
            raise RuntimeError("MIN_PARTICIPANTS_REQUIRED: cannot degrade below 2 active participants")
        # Require approval_ref (when supplied) to postdate session seed #1 and any prior failure
        _validate_approval_ref(session_id, approval_ref, min_seq=2)

        cleared_roles, submitted = _degrade_role_changes(state, participant)
        remaining = [p for p in active_participants(state) if p != participant]
        review_cycle_note = ""
        if submitted:
            review_cycle_note = f" Submitted verdict(s) in the current review cycle are preserved for {participant}."
        elif "reviewer" in cleared_roles and review_cycle_is_current(state):
            agg = aggregate_review_cycle(state)
            if not any(p != participant for p in agg["expected"]) and not agg["verdicts"]:
                review_cycle_note = " No designated reviewer remains; user confirmation is required."

        deg_sp, deg_role, deg_meta = _approval_attribution(state, approval_ref)
        committed = append_transcript_entry(
            session_id,
            {
                "speaker": deg_sp,
                "role": deg_role,
                "type": "DEGRADE",
                "summary": f"Two-party degrade approved: {participant} excluded ({reason})",
                "content": (
                    f"Approved degrading {participant}. Active participants: {', '.join(remaining)}. "
                    f"Cleared roles: {', '.join(cleared_roles) or 'none'}.{review_cycle_note}"
                ),
                "reply_to": approval_ref,
                "evidence": [],
                "meta": {**deg_meta, "degraded_participant": participant},
                "effects": True,
            },
        )
        state["last_seq"] = committed["seq"]
        _apply_speech_act_effects(session_id, state, committed)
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
    reason: str = "CLI recovered",
) -> dict[str, Any]:
    """Re-enable a previously degraded sub-CLI participant."""
    with session_lock(session_id):
        state = _load_state(session_id)
        _require_no_active_write_call(state)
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
                "summary": f"Participant restored: {participant} ({reason})",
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


def _apply_automatic_limits(
    session_id: str, state: dict[str, Any], increases: dict[str, int],
) -> dict[str, Any]:
    metadata = automatic_metadata(state)
    reason = "Extend exhausted budgets within the automatic ceiling"
    adjustments = [
        {
            "limit": name, "old_value": state["limits"][name], "new_value": value,
            "cap": automatic_limit_ceiling(state["approval"]["initial_limits"][name]),
        }
        for name, value in increases.items()
    ]
    entry = append_transcript_entry(session_id, {
        "speaker": "system", "role": "system", "type": "BUDGET_OVERRIDE",
        "summary": "Automatically extended " + ", ".join(
            f"{item['limit']} {item['old_value']} -> {item['new_value']}" for item in adjustments
        ),
        "content": reason, "evidence": [], "effects": True,
        "meta": {**metadata, "limits": adjustments, "resumed": state["status"] == "paused"},
    })
    state["last_seq"] = entry["seq"]
    _apply_speech_act_effects(session_id, state, entry)
    _save_state(session_id, state)
    return {"action": "extend_limits", "limits": adjustments, "entry": entry}


def _automatic_review_transition(state: dict[str, Any]) -> tuple[str, str] | None:
    followup = _review_followup(state, aggregate_review_cycle(state))
    if followup and followup[0] in ("complete", "implement", "discuss"):
        return followup
    return None


def _advance_automatic_gate(session_id: str) -> dict[str, Any] | None:
    """Recompute and apply at most one automatic action under the session lock."""
    require_approval_host()
    with session_lock(session_id):
        state = _load_state(session_id)
        if (
            effective_approval_mode(state) != "auto" or state.get("active_call")
            or state["status"] not in ("active", "paused")
            or _active_workflow_blocks(state)
        ):
            return None
        transcript = read_transcript(session_id)
        if transcript and transcript[-1]["seq"] != state["last_seq"]:
            raise RuntimeError("RECOVERY_REQUIRED: reconcile the transcript before automatic actions")
        if pending_auto_input(state, transcript) is not None or _pending_user_directive(state, active_participants(state)):
            return None
        if state["phase"] in ("implement", "review") and _pending_host_tool_turn(state):
            return None
        if state["status"] == "active" and state["mode"] == "review" and state["phase"] == "review":
            transition = _automatic_review_transition(state)
            if transition and not _unresolved_questions(state, transcript):
                result = _transition_phase_locked(session_id, state, *transition, automatic=True)
                return {"action": "phase", **result}

        increases, ceiling_reason = automatic_limit_plan(state)
        if ceiling_reason:
            return {"action": "blocked", "reason": ceiling_reason}
        if increases:
            if state["phase"] in ("implement", "review"):
                drift = detect_drift(state["implementation"]["last_known_snapshot"], capture_git_snapshot(work_root(state)))
                if drift["drifted"]:
                    return {"action": "blocked", "reason": "EXTERNAL_DRIFT_DETECTED: " + "; ".join(drift["reasons"])}
            # A budget increase must not resume a call that still cannot proceed.
            projected = {
                **state, "status": "active", "limits": {**state["limits"], **increases},
            }
            turn = compute_next_turn(projected, transcript)
            speaker = turn.get("next_speaker")
            if turn.get("automatic_phase") == "implement":
                speaker = state["implementer"]
            if speaker in active_participants(state):
                preflight = check_preflight_budgets(projected, speaker, state["phase"])
                if not preflight["allowed"]:
                    return {"action": "blocked", "reason": "; ".join(preflight["reasons"])}
            return _apply_automatic_limits(session_id, state, increases)
        if state["status"] != "active" or _unresolved_questions(state, transcript):
            return None

        phase = state["phase"]
        meeting_mode = state["mode"]
        next_phase = None
        reason = ""
        # Validate scope and reviewers in the transition so explicit auto steps still return the gate error.
        if _awaiting_implementation_approval(state, check_scope_and_reviewer=False):
            next_phase = "implement"
            reason = "Enter implementation for the current decision"
        elif phase == "review" and meeting_mode == "full":
            transition = _automatic_review_transition(state)
            if transition:
                next_phase, reason = transition
        elif meeting_mode == "plan" and state.get("decision") and phase in ("discuss", "decide"):
            next_phase = "complete"
            reason = "Complete the recorded plan"

        if next_phase is None:
            return None
        result = _transition_phase_locked(session_id, state, next_phase, reason, automatic=True)
        return {"action": "phase", **result}


def step_session(
    session_id: str,
    execute: bool = False,
    task: str = "",
) -> dict[str, Any]:
    """Inspect the next turn or run it and suggest what to do with the resulting state."""
    st = get_status(session_id, compact_summary=True)
    automatic_action = None
    if execute and st["approval_mode"] == "auto":
        automatic_action = _advance_automatic_gate(session_id)
        if automatic_action is not None:
            st = get_status(session_id, compact_summary=True)
    executed_turn = _step_sub_cli_turn(st) if execute and automatic_action is None else None
    invocation_res = None
    if executed_turn:
        scheduled_task = st["next_turn"].get("task")
        invocation_res = invoke_participant(
            session_id=session_id,
            participant=executed_turn["speaker"],
            role=executed_turn["role"],
            mode=executed_turn["mode"],
            task="\n".join(text for text in (scheduled_task, task) if text),
        )
        st = get_status(session_id, compact_summary=True)
        invocation_res = {key: value for key, value in invocation_res.items() if key != "usage"}
        if isinstance(entry := invocation_res.get("entry"), dict):
            invocation_res["entry"] = {
                key: value for key, value in entry.items() if key not in ("meta", "effects", "session_generation")
            }
    if automatic_action is not None and isinstance(auto_entry := automatic_action.get("entry"), dict):
        # meta is kept: callers read entry.meta.authorization_source for automatic approvals.
        automatic_action = dict(automatic_action, entry={k: v for k, v in auto_entry.items() if k != "effects"})

    closing = None
    if st.get("recipe"):
        closing = _build_closing_recommendation(session_id, *_read_consistent_view(session_id))
    return {
        "session_id": session_id,
        "phase": st["phase"],
        "status": st["status"],
        "next_turn": st["next_turn"] or {},
        "awaiting_user_approval": bool(st.get("awaiting_user_approval", False)),
        "approval_mode": st["approval_mode"],
        "suggested_command": _suggest_command(session_id, st),
        "executed": executed_turn is not None or bool(automatic_action and automatic_action["action"] != "blocked"),
        "automatic_action": automatic_action,
        "executed_turn": executed_turn,
        "invocation": invocation_res,
        **({"closing_recommendation": closing} if closing else {}),
        "status_summary": st["formatted"],
        **({"halt_action": st["halt_action"]} if "halt_action" in st else {}),
    }


def get_status(session_id: str, *, compact_summary: bool = False) -> dict[str, Any]:
    """Pure read-only status query (safe mid-call, zero writes, zero locks)."""
    state = _load_state(session_id)
    transcript = read_transcript(session_id, ignore_corrupt_tail=True)
    nxt = compute_next_turn(state, transcript)
    status = build_readonly_status(
        session_id, next_turn_info=nxt, state=state, transcript=transcript, compact_summary=compact_summary,
    )
    if (
        state["mode"] == "discuss" and not state.get("recipe") and nxt.get("role") == "moderator"
        and 0 < int(state.get("summary_watermark_seq", 0)) >= state["last_seq"]
        and (not transcript or transcript[-1]["seq"] == state["last_seq"])
        and not status["active_blocks"] and not _unresolved_questions(state, transcript)
    ):
        nxt["discussion_summary_current"] = True
    status["target_snapshot_id"] = (state.get("review") or {}).get("target_snapshot_id")
    status["reviewers"] = state_reviewers(state)
    if review_cycle_is_current(state):
        agg = aggregate_review_cycle(state)
        status["review_cycle"] = {
            "review_cycle": agg["review_cycle"],
            "decision_recorded_seq": agg["decision_recorded_seq"],
            "snapshot_id": agg["snapshot_id"],
            "expected": agg["expected"],
            "pending": agg["pending"],
            "verdict": agg["verdict"],
            "closed": agg["closed"],
        }
    status["approval_mode"] = effective_approval_mode(state)
    status["approval_mode_source"] = (state.get("approval") or {}).get("source", "default")
    if (
        status["approval_mode"] == "auto" and state["status"] in ("active", "paused")
        and not state.get("active_call") and not _active_workflow_blocks(state)
        and pending_auto_input(state, transcript) is None
        and _pending_user_directive(state, active_participants(state)) is None
        and not (state["phase"] in ("implement", "review") and _pending_host_tool_turn(state))
    ):
        increases, _ = automatic_limit_plan(state)
        status["automatic_budget"] = bool(increases)
        if state["phase"] == "review" and nxt.get("role") == "moderator" and not _unresolved_questions(state, transcript):
            transition = _automatic_review_transition(state)
            if transition:
                nxt["automatic_phase"] = transition[0]
    if state["status"] == "paused":
        status["halt_action"] = _halt_action(
            session_id, state.get("halt_reason"), phase=state["phase"],
            automatic_budget=status.get("automatic_budget", False),
        )
    status["awaiting_user_approval"] = bool(nxt.get("awaiting_user_approval")) or (
        status["approval_mode"] == "manual"
        and not (state["phase"] == "implement" and _pending_host_tool_turn(state))
        and (
            _awaiting_implementation_approval(state)
            or (nxt.get("review_action") == "implement" and not implementation_decision_approved(state))
        )
    )
    return status
