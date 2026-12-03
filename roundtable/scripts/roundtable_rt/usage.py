"""Operational limits, runtime clock, provider token accounting, and read-only status rendering."""

from __future__ import annotations

import json
import time
from typing import Any

from .adapters import AGY_ADAPTER, CLAUDE_ADAPTER, CODEX_ADAPTER, get_adapter
from .constants import (
    DEFAULT_HOST,
    HOST_SPEAKER,
    MODERATOR_SPEAKER,
    PARTICIPANTS,
    PARTICIPANT_LABELS,
    active_participants,
    session_host,
    session_participants,
)
from .security import assert_safe_runtime_location
from .storage import (
    blind_discussion_state,
    load_and_migrate_state_dict,
    read_json,
    read_recent_live_events,
    read_transcript,
    state_path,
    state_reviewers,
    validate_state_schema,
    utc_now,
)


def init_usage_state(participants: tuple[str, ...] = PARTICIPANTS) -> dict[str, Any]:
    per_p: dict[str, Any] = {}
    for p in participants:
        per_p[p] = {
            "attempts": 0,
            "succeeded": 0,
            "failed": 0,
            "retries": 0,
            "elapsed_seconds": 0.0,
            "prompt_bytes_sent": 0,
            "tokens": {
                "measurement_status": "unmeasured",  # unmeasured | partial | measured
                "measured_calls": 0,
                "unmeasured_calls": 0,
                "input_tokens": 0,
                "cached_input_tokens": 0,
                "cache_creation_input_tokens": 0,
                "output_tokens": 0,
                "reasoning_tokens": 0,
                # Provider semantics: e.g. OpenAI/Codex input_tokens already includes cached_input_tokens;
                # Anthropic/Claude input_tokens excludes cache_read and cache_creation.
                "input_includes_cache": get_adapter(p).input_includes_cache,
                "last_session_cumulative": {},  # native_session_id -> cumulative snapshot for delta dedup
                "scope_note": "CLI-reported values",
            },
            "last_updated": None,
        }
    return {
        "total_calls_attempted": 0,
        "discussion_calls_attempted": 0,
        "moderator_checks": 0,
        "no_progress_streak": 0,
        "revisions_used": 0,
        "active_seconds_accumulated": 0.0,
        "clock_running_since": None,
        "warnings_emitted": [],
        "recorded_invocation_ids": [],
        "participants": per_p,
    }


def current_active_seconds(state: dict[str, Any], now_ts: float | None = None) -> float:
    now = time.time() if now_ts is None else now_ts
    usage = state["usage"]
    total = float(usage.get("active_seconds_accumulated", 0.0))
    running_since = usage.get("clock_running_since")
    if running_since is not None and state.get("status") == "active":
        total += max(0.0, now - float(running_since))
    return total


def pause_clock(state: dict[str, Any], now_ts: float | None = None) -> None:
    now = time.time() if now_ts is None else now_ts
    usage = state["usage"]
    running_since = usage.get("clock_running_since")
    if running_since is not None:
        usage["active_seconds_accumulated"] = round(
            float(usage.get("active_seconds_accumulated", 0.0)) + max(0.0, now - float(running_since)),
            3,
        )
        usage["clock_running_since"] = None


def resume_clock(state: dict[str, Any], now_ts: float | None = None) -> None:
    now = time.time() if now_ts is None else now_ts
    usage = state["usage"]
    if usage.get("clock_running_since") is None:
        usage["clock_running_since"] = now


def get_participant_total_tokens(p_usage: dict[str, Any]) -> int:
    """Compute provider-consistent total tokens for optional budget checks without double counting cache."""
    tok = p_usage["tokens"]
    if tok.get("input_includes_cache"):
        # OpenAI/Codex: input_tokens already includes cached_input_tokens
        total_in = int(tok.get("input_tokens", 0))
    else:
        # Anthropic/Claude: input_tokens excludes cache_read & cache_creation
        total_in = (
            int(tok.get("input_tokens", 0))
            + int(tok.get("cached_input_tokens", 0))
            + int(tok.get("cache_creation_input_tokens", 0))
        )
    return total_in + int(tok.get("output_tokens", 0))


def check_preflight_budgets(
    state: dict[str, Any],
    participant: str,
    phase: str,
    now_ts: float | None = None,
) -> dict[str, Any]:
    """Check all operational limits and optional token budgets before starting a call."""
    limits = state["limits"]
    usage = state["usage"]
    reasons: list[str] = []

    if usage["total_calls_attempted"] >= limits["max_total_calls"]:
        reasons.append(
            f"MAX_TOTAL_CALLS_REACHED ({usage['total_calls_attempted']}/{limits['max_total_calls']})"
        )

    if phase == "discuss" and usage["discussion_calls_attempted"] >= limits["max_discussion_calls"]:
        reasons.append(
            f"MAX_DISCUSSION_CALLS_REACHED ({usage['discussion_calls_attempted']}/{limits['max_discussion_calls']})"
        )

    if phase == "discuss" and usage["no_progress_streak"] >= limits["max_no_progress"]:
        reasons.append(
            f"DISCUSSION_STALLED ({usage['no_progress_streak']}/{limits['max_no_progress']} checks without progress)"
        )

    elapsed = current_active_seconds(state, now_ts)
    remaining_session_sec = float(limits["max_total_seconds"]) - elapsed
    if remaining_session_sec <= 0:
        reasons.append(
            f"MAX_TOTAL_TIME_REACHED ({int(elapsed)}s/{limits['max_total_seconds']}s)"
        )

    # Optional per-CLI token budget (Section 7.2 & A16)
    token_budgets = state.get("token_budgets", {})
    if participant in token_budgets:
        tb = token_budgets[participant]
        p_usage = usage["participants"][participant]
        tok = p_usage["tokens"]
        if tb.get("strict") and tok.get("unmeasured_calls", 0) > 0:
            reasons.append(
                f"TOKEN_BUDGET_UNMEASURED ({participant} has {tok['unmeasured_calls']} unmeasured call(s) under strict token budget)"
            )
        spent = get_participant_total_tokens(p_usage)
        if spent >= int(tb["max_tokens"]):
            reasons.append(
                f"TOKEN_BUDGET_REACHED ({participant}: {spent:,}/{int(tb['max_tokens']):,} tokens)"
            )

    effective_timeout = max(
        0,
        int(min(float(limits["max_call_seconds"]), max(0.0, remaining_session_sec))),
    )

    return {
        "allowed": len(reasons) == 0,
        "reasons": reasons,
        "remaining_session_seconds": max(0.0, remaining_session_sec),
        "effective_call_timeout_seconds": effective_timeout,
    }


def check_80pct_warnings(state: dict[str, Any], now_ts: float | None = None) -> list[str]:
    """Emit each 80% threshold warning at most once (Section 7.1)."""
    limits = state["limits"]
    usage = state["usage"]
    warned = set(usage.get("warnings_emitted", []))
    new_warnings: list[str] = []

    # A pending reservation protects the call limit but may still be refunded.
    active_call = state.get("active_call") or {}
    reserved_in_discussion = active_call.get("reserved_in_discussion")
    pending = active_call.get("pid") is None and reserved_in_discussion is not None
    total_calls = usage["total_calls_attempted"] - int(pending)
    discussion_calls = usage["discussion_calls_attempted"] - int(pending and reserved_in_discussion)

    checks = [
        (
            "total_calls",
            total_calls,
            limits["max_total_calls"],
            f"Total calls at 80% ({total_calls}/{limits['max_total_calls']})",
        ),
        (
            "discussion_calls",
            discussion_calls,
            limits["max_discussion_calls"],
            f"Discussion calls at 80% ({discussion_calls}/{limits['max_discussion_calls']})",
        ),
        (
            "moderator_checks",
            usage["moderator_checks"],
            limits["max_moderator_checks"],
            f"Moderator checks at 80% ({usage['moderator_checks']}/{limits['max_moderator_checks']})",
        ),
        (
            "revisions",
            usage["revisions_used"],
            limits["max_revisions"],
            f"Revisions/re-reviews at 80% ({usage['revisions_used']}/{limits['max_revisions']})",
        ),
        (
            "total_time",
            current_active_seconds(state, now_ts),
            limits["max_total_seconds"],
            f"Meeting time at 80% ({int(current_active_seconds(state, now_ts) // 60)}/{int(limits['max_total_seconds'] // 60)} min)",
        ),
    ]

    for key, val, lim, msg in checks:
        if lim > 0 and (float(val) / float(lim)) >= 0.8 and key not in warned:
            warned.add(key)
            new_warnings.append(msg)

    usage["warnings_emitted"] = sorted(warned)
    return new_warnings


def parse_codex_usage(
    events: list[dict[str, Any]],
    default_scope: str = "per_call",
) -> dict[str, Any] | None:
    """Extract Codex usage from JSONL events without double-counting cached or cumulative values."""
    return CODEX_ADAPTER.parse_usage(events, default_scope=default_scope)


def parse_claude_usage(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract Claude usage from `--output-format json` payload without double-counting."""
    return CLAUDE_ADAPTER.parse_usage(payload)


def parse_agy_usage(payload: dict[str, Any]) -> dict[str, Any] | None:
    """Extract AGY usage from stream-json/json result payload without double-counting."""
    return AGY_ADAPTER.parse_usage(payload)


def record_call_usage(
    state: dict[str, Any],
    invocation_id: str,
    participant: str,
    succeeded: bool,
    elapsed_seconds: float,
    prompt_bytes: int,
    token_report: dict[str, Any] | None,
    native_session_id: str | None = None,
    is_retry: bool = False,
) -> bool:
    """Idempotently record call completion metrics and token counts keyed by invocation_id."""
    usage = state["usage"]
    recorded = usage.setdefault("recorded_invocation_ids", [])
    if invocation_id in recorded:
        return False
    recorded.append(invocation_id)

    p = usage["participants"][participant]
    if succeeded:
        p["succeeded"] += 1
    else:
        p["failed"] += 1
    if is_retry:
        p["retries"] += 1

    p["elapsed_seconds"] = round(float(p["elapsed_seconds"]) + max(0.0, elapsed_seconds), 3)
    p["prompt_bytes_sent"] += max(0, int(prompt_bytes))
    p["last_updated"] = utc_now()

    tok = p["tokens"]
    if token_report is None:
        tok["unmeasured_calls"] += 1
    else:
        tok["measured_calls"] += 1
        tok["input_includes_cache"] = bool(token_report.get("input_includes_cache", tok["input_includes_cache"]))
        scope = token_report.get("scope", "per_call")
        cur_vals = {
            "input_tokens": int(token_report.get("input_tokens", 0)),
            "cached_input_tokens": int(token_report.get("cached_input_tokens", 0)),
            "cache_creation_input_tokens": int(token_report.get("cache_creation_input_tokens", 0)),
            "output_tokens": int(token_report.get("output_tokens", 0)),
            "reasoning_tokens": int(token_report.get("reasoning_tokens", 0)),
        }
        if scope == "session_cumulative" and native_session_id:
            prev_map = tok.setdefault("last_session_cumulative", {})
            prev = prev_map.get(native_session_id, {})
            d_in = max(0, cur_vals["input_tokens"] - int(prev.get("input_tokens", 0)))
            d_cached = max(0, cur_vals["cached_input_tokens"] - int(prev.get("cached_input_tokens", 0)))
            d_cc = max(0, cur_vals["cache_creation_input_tokens"] - int(prev.get("cache_creation_input_tokens", 0)))
            d_out = max(0, cur_vals["output_tokens"] - int(prev.get("output_tokens", 0)))
            d_reas = max(0, cur_vals["reasoning_tokens"] - int(prev.get("reasoning_tokens", 0)))
            prev_map[native_session_id] = dict(cur_vals, mode="cumulative")
            tok["input_tokens"] += d_in
            tok["cached_input_tokens"] += d_cached
            tok["cache_creation_input_tokens"] += d_cc
            tok["output_tokens"] += d_out
            tok["reasoning_tokens"] += d_reas
        else:
            for k, v in cur_vals.items():
                tok[k] += v

    if tok["measured_calls"] == 0:
        tok["measurement_status"] = "unmeasured"
    elif tok["unmeasured_calls"] == 0:
        tok["measurement_status"] = "measured"
    else:
        tok["measurement_status"] = "partial"

    return True


def _format_participant_usage_line(name: str, p_usage: dict[str, Any], is_inflight: bool) -> str:
    label = PARTICIPANT_LABELS[name]
    tok = p_usage["tokens"]
    measured = tok["measured_calls"]
    unmeasured = tok["unmeasured_calls"]
    completed = p_usage["succeeded"] + p_usage["failed"]
    inflight_suffix = " · call in progress" if is_inflight else ""

    if measured == 0:
        return f"{label} tokens unmeasured · {completed} completed ({unmeasured} unmeasured){inflight_suffix}"

    if tok.get("input_includes_cache"):
        uncached = max(0, int(tok["input_tokens"]) - int(tok["cached_input_tokens"]))
        in_part = f"in {tok['input_tokens']:,} (incl. {tok['cached_input_tokens']:,} cached)"
        extra_in = f" · uncached {uncached:,}"
    else:
        total_in = tok["input_tokens"] + tok["cached_input_tokens"] + tok["cache_creation_input_tokens"]
        in_part = (
            f"in total {total_in:,} (new {tok['input_tokens']:,} + cache read {tok['cached_input_tokens']:,} "
            f"+ cache write {tok['cache_creation_input_tokens']:,})"
        )
        extra_in = ""
    out_part = f"out {tok['output_tokens']:,}"
    if tok.get("reasoning_tokens", 0) > 0:
        out_part += f" (reasoning {tok['reasoning_tokens']:,})"

    if tok["measurement_status"] == "partial":
        scope = f"partial · {measured} of {completed} completed calls measured"
    else:
        scope = f"{measured} completed calls counted"

    return f"{label} {in_part} / {out_part}{extra_in} · {scope}{inflight_suffix}"


def build_readonly_status(
    session_id: str,
    next_turn_info: dict[str, Any] | None = None,
    *,
    state: dict[str, Any] | None = None,
    transcript: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Pure read-only status snapshot (never acquires exclusive lock, never mutates files)."""
    if state is None:
        spath = state_path(session_id)
        if not spath.exists():
            raise FileNotFoundError(f"Session not found: {session_id}")
        state = load_and_migrate_state_dict(read_json(spath), session_id=session_id)
    validate_state_schema(state, session_id=session_id)
    assert_safe_runtime_location(state.get("repo_root"))
    if transcript is None:
        transcript = read_transcript(session_id, ignore_corrupt_tail=True)

    now = time.time()
    elapsed_sec = current_active_seconds(state, now)
    limits = state["limits"]
    usage = state["usage"]
    active_call = state.get("active_call")
    recent_activity = read_recent_live_events(session_id)

    inflight_sec = None
    if active_call and active_call.get("started_epoch"):
        inflight_sec = max(0, int(now - float(active_call["started_epoch"])))

    last_entry = transcript[-1] if transcript else None
    active_blocks = [b for b in state.get("blocks", []) if not b.get("resolved")]

    phase_label = {
        "discuss": "discussing",
        "decide": "deciding",
        "implement": "implementing",
        "review": "independent review",
        "complete": "complete",
        "paused": "paused",
        "aborted": "aborted",
    }.get(state.get("phase", ""), state.get("phase", ""))

    lines: list[str] = []
    prof = state.get("profile", "balanced")
    recipe = state.get("recipe")
    host = session_host(state)
    configured = session_participants(state)
    active = active_participants(state)
    degraded = [p for p in configured if p not in active]
    recipe_suffix = f" · recipe {recipe}" if recipe else ""
    deg_suffix = f" · degraded out: {','.join(degraded)}" if degraded else ""
    lines.append(
        f"Meeting {state['id']} · {phase_label} ({state['status']}) · host {PARTICIPANT_LABELS[host]} · "
        f"profile {prof}{recipe_suffix}{deg_suffix} · agenda: {state['title']}"
    )

    if active_call:
        who = PARTICIPANT_LABELS.get(
            active_call.get("participant", ""), active_call.get("participant", "")
        )
        task = active_call.get("task") or active_call.get("role") or "call"
        curr_part = f"Current: {who} {task} in progress ({inflight_sec}s, started {active_call.get('started_at')})"
    else:
        curr_part = "No call currently running"

    if next_turn_info and next_turn_info.get("next_speaker"):
        speaker = next_turn_info["next_speaker"]
        if speaker == "user":
            nxt_who = "user"
        elif speaker == MODERATOR_SPEAKER:
            nxt_who = f"moderator ({PARTICIPANT_LABELS[host]})"
        elif speaker == HOST_SPEAKER:
            nxt_who = f"host ({PARTICIPANT_LABELS[host]})"
        else:
            nxt_who = PARTICIPANT_LABELS.get(speaker, speaker)
        nxt_part = f"Next: {nxt_who} — {next_turn_info.get('reason', '')}"
    else:
        nxt_part = "Waiting for next turn"
    lines.append(f"{curr_part} · {nxt_part}")

    rounds = state.get("blind_rounds") or {}
    blind_active = blind_discussion_state(state) is not None
    blind_status = {
        "active": blind_active,
        "total_rounds": rounds.get("total_rounds", 0),
        "current_round": rounds.get("current_round", 0),
        "completed_rounds": rounds.get("completed_rounds", 0),
        "ended_reason": rounds.get("ended_reason"),
    }
    if blind_active:
        lines.append(f"Blind opening round {blind_status['current_round']}/{blind_status['total_rounds']}")

    if last_entry:
        lines.append(
            f"Last committed entry #{last_entry['seq']} [{last_entry.get('speaker')}/{last_entry.get('type')}]: {last_entry.get('summary', '')}"
        )

    if recent_activity:
        lines.append("Recent agent activity")
        for activity in recent_activity:
            path = f" · {activity['path']}" if activity.get("path") else ""
            lines.append(
                f"  {activity.get('ts', '')} [{activity.get('participant', '')}] "
                f"{activity.get('tool', '')} {activity.get('summary', '')}{path}"
            )

    lines.append(
        f"total calls {usage['total_calls_attempted']}/{limits['max_total_calls']} · "
        f"discussion {usage['discussion_calls_attempted']}/{limits['max_discussion_calls']} · "
        f"runtime {int(elapsed_sec // 60)}/{int(limits['max_total_seconds'] // 60)} min · "
        f"revisions {usage['revisions_used']}/{limits['max_revisions']} · "
        f"no-progress checks {usage['no_progress_streak']}/{limits['max_no_progress']}"
    )

    for p in configured:
        is_inflight = bool(active_call and active_call.get("participant") == p)
        lines.append(_format_participant_usage_line(p, usage["participants"][p], is_inflight))

    if active_blocks:
        blk_summary = "; ".join(f"#{b['seq']}({b['speaker']}): {b['reason']}" for b in active_blocks)
        lines.append(f"BLOCK reasons: {blk_summary}")

    if state.get("halt_reason"):
        lines.append(f"Halt/hold reason: {state['halt_reason']}")

    if state.get("phase") in ("implement", "review", "complete"):
        impl_info = state.get("implementation") or {}
        rev_info = state.get("review") or {}
        test_info = impl_info.get("last_test") or {}
        test_obs = f"rc={test_info.get('exit_code')}" if test_info.get("observed") else "unobserved"
        reviewer_label = ",".join(state_reviewers(state)) or "-"
        lines.append(
            f"implementer: {state.get('implementer') or '-'} · reviewer: {reviewer_label} · "
            f"test: {test_info.get('status', 'not_run')}({test_obs}) · review verdict: {rev_info.get('verdict', 'pending')} "
            f"(snapshot {rev_info.get('snapshot_id') or '-'})"
        )
        pending_reviewers = rev_info.get("pending_reviewers") or []
        if rev_info.get("review_cycle"):
            lines.append(
                f"review cycle: {rev_info.get('review_cycle')} · pending reviewers: "
                f"{','.join(pending_reviewers) if pending_reviewers else '-'}"
            )

    lines.append(f"Last state update: {state.get('updated_at')}")

    return {
        "session_id": state["id"],
        "host": host,
        "configured_participants": list(configured),
        "active_participants": active,
        "title": state["title"],
        "mode": state.get("mode"),
        "phase": state["phase"],
        "status": state["status"],
        "profile": prof,
        "recipe": recipe,
        "degraded_participants": degraded,
        "participant_models": state.get("participant_models") or {},
        "participant_efforts": state.get("participant_efforts") or {},
        "elapsed_seconds": round(elapsed_sec, 2),
        "active_call": active_call,
        "live_events": recent_activity,
        "inflight_seconds": inflight_sec,
        "last_seq": state.get("last_seq", 0),
        "last_entry": last_entry,
        "next_turn": next_turn_info,
        "blind_rounds": blind_status,
        "active_blocks": active_blocks,
        "halt_reason": state.get("halt_reason"),
        "limits": limits,
        "usage": usage,
        "formatted": "\n".join(lines),
    }
