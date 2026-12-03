"""Constants, defaults, schema validation, and secret redaction."""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any

from .adapters import (
    AGY_EFFORT_LEVELS,
    CLAUDE_EFFORT_LEVELS,
    CODEX_EFFORT_LEVELS,
    DEFAULT_PARTICIPANTS,
    effort_levels_by_cli,
    has_adapter,
    host_adapter_ids,
    participant_labels,
    registered_participant_ids,
)

RUNTIME_VERSION = "0.3.0"
SKILL_VERSION = RUNTIME_VERSION
CLI_API_VERSION = 1
MIN_STATE_SCHEMA_VERSION = 2
MAX_STATE_SCHEMA_VERSION = 2
SPEECH_ACT_SCHEMA_VERSION = 1

PARTICIPANTS = registered_participant_ids()
SUB_CLIS = PARTICIPANTS
DEFAULT_HOST = DEFAULT_PARTICIPANTS[0]
PARTICIPANT_LABELS = participant_labels()


def session_host(state: dict[str, Any]) -> str:
    return state.get("host", DEFAULT_HOST)


def session_participants(state: dict[str, Any]) -> tuple[str, ...]:
    # Fail closed if a persisted session references a removed or unregistered adapter ID.
    configured = tuple(state.get("configured_participants", DEFAULT_PARTICIPANTS))
    for participant in configured:
        if not has_adapter(participant):
            raise ValueError(
                f"UNKNOWN_ADAPTER: session references unregistered participant {participant!r}"
            )
    return configured


def active_participants(state: dict[str, Any]) -> list[str]:
    participants = state["participants"]
    return [p for p in session_participants(state) if not participants[p].get("degraded")]


def require_participant(participant: str, participants: tuple[str, ...] | list[str], field: str) -> None:
    if participant not in participants:
        raise ValueError(f"PARTICIPANT_NOT_IN_SESSION: {field} {participant!r}; expected one of {', '.join(participants)}")


def resolve_participants(host: str | None, selection: str | None = None) -> tuple[str, ...]:
    registered = registered_participant_ids()
    valid_hosts = host_adapter_ids()
    if host is not None and host not in valid_hosts:
        raise ValueError(f"Invalid host: {host!r}. Must be one of {valid_hosts}")
    if selection is None:
        if host is not None and host not in DEFAULT_PARTICIPANTS:
            raise ValueError(
                f"HOST_NOT_IN_DEFAULT_PARTICIPANTS: pass --participants explicitly when using host {host!r}"
            )
        return DEFAULT_PARTICIPANTS
    participants = tuple(part.strip() for part in selection.split(","))
    for participant in participants:
        require_participant(participant, registered, "participant")
    if len(set(participants)) != len(participants):
        raise ValueError("DUPLICATE_PARTICIPANT: each participant must be listed once")
    if host is not None:
        require_participant(host, participants, "host")
    if len(participants) < 2:
        raise ValueError("MIN_PARTICIPANTS_REQUIRED: configure at least 2 participants")
    return participants


ROLES = ("host", "moderator", "participant", "implementer", "reviewer", "user", "system")
MODES = ("full", "discuss", "plan", "review")
PROFILES = ("fast", "balanced", "deep")
RECIPES = ("review", "plan", "brainstorm")
LANGUAGES = ("auto", "ko", "en")
PHASES = ("discuss", "decide", "implement", "review", "complete", "paused", "aborted")
STATUSES = ("active", "paused", "completed", "aborted", "blocked")

EFFORT_LEVELS_BY_CLI: dict[str, tuple[str, ...]] = effort_levels_by_cli()
MODEL_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/\[\]-]*$")

SPEECH_ACT_TYPES = (
    "PROPOSE",
    "AGREE",
    "DISAGREE",
    "CHALLENGE",
    "CONCEDE",
    "QUESTION",
    "INTERRUPT",
    "REQUEST_TOOL",
    "CONSENSUS",
    "PASS",
    "BLOCK",
    "DECISION",
)

SYSTEM_EVENT_TYPES = (
    "USER_INPUT",
    "SYSTEM",
    "PHASE_CHANGE",
    "BUDGET_OVERRIDE",
    "IMPLEMENTATION_REPORT",
    "REVIEW_VERDICT",
    "TEST_RESULT",
    "UNBLOCK",
    "RECOVERY",
    "MODERATOR_CHECK",
    "DEGRADE",
    "RESTORE",
    "APPROVAL",
)

ALL_TRANSCRIPT_TYPES = SPEECH_ACT_TYPES + SYSTEM_EVENT_TYPES

REVIEW_VERDICTS = ("APPROVE", "REQUEST_CHANGES", "REDESIGN")
SEVERITIES = ("none", "low", "medium", "high", "critical")

# Recommended operational defaults from roundtable-spec.md Section 7.1
DEFAULT_LIMITS: dict[str, int] = {
    "max_total_calls": 36,
    "max_discussion_calls": 18,
    "max_moderator_checks": 10,
    "max_revisions": 3,
    "max_no_progress": 3,
    "max_total_seconds": 2700,   # 45 minutes
    "max_call_seconds": 480,     # 8 minutes
    "max_input_bytes": 32768,    # 32 KiB
    "max_readonly_retries": 1,
}

PROFILE_PRESETS: dict[str, dict[str, Any]] = {
    "fast": {
        "limits": {
            "max_total_calls": 18,
            "max_discussion_calls": 8,
            "max_moderator_checks": 6,
            "max_revisions": 2,
            "max_no_progress": 2,
            "max_total_seconds": 900,
            "max_call_seconds": 180,
            "max_input_bytes": 24576,
            "max_readonly_retries": 1,
        },
        "exploration_guidance": (
            "PROFILE=FAST: Keep repository inspection tightly bounded (read only directly implicated files/lines, "
            "aim for <= 5 targeted reads) and keep responses concise."
        ),
    },
    "balanced": {
        "limits": dict(DEFAULT_LIMITS),
        "exploration_guidance": (
            "PROFILE=BALANCED: Inspect relevant files selectively with targeted line ranges; "
            "avoid scanning unrelated directories or re-reading unchanged files."
        ),
    },
    "deep": {
        "limits": {
            "max_total_calls": 54,
            "max_discussion_calls": 28,
            "max_moderator_checks": 15,
            "max_revisions": 4,
            "max_no_progress": 3,
            "max_total_seconds": 4500,
            "max_call_seconds": 600,
            "max_input_bytes": 32768,
            "max_readonly_retries": 1,
        },
        "exploration_guidance": (
            "PROFILE=DEEP: Perform thorough verification across affected call sites, concurrency/security edge cases, and tests."
        ),
    },
}

RECIPE_DEFINITIONS: dict[str, dict[str, Any]] = {
    "review": {
        "overrides": {
            "defaults.mode": "review",
        },
        "summary": "Standalone independent code review against HEAD by default (use --base <ref> for branch diffs).",
        "guidance": (
            "RECIPE=REVIEW: Inspect the target diff and surrounding repository files read-only, "
            "report concrete severity-ranked findings bound to snapshot_id, and note any unverified scope."
        ),
        "closing": {
            "template_sections": ["verdict", "snapshot_id", "findings", "unverified_scope"],
            "close_actions": ["record-review", "complete"],
            # Metadata only: record-review cannot run in discuss, so no closing recommendation is surfaced
            # even when --mode discuss overrides the recipe mode.
            "recommend_in_discuss": False,
            "handoff_hint": "Start a full-mode meeting with the findings as agenda to implement the requested changes.",
        },
    },
    "plan": {
        "overrides": {
            "defaults.mode": "plan",
        },
        "summary": "Read-only architecture and implementation planning ending with a DECISION and proposed allowed_paths.",
        "guidance": (
            "RECIPE=PLAN: Compare options with concrete file evidence, surface material ambiguities for host/user "
            "clarification before locking the decision, and finish with a DECISION naming scope, rationale, "
            "proposed allowed_paths, and acceptance criteria without editing project code."
        ),
        "closing": {
            "template_sections": ["chosen_option", "rationale", "scope", "allowed_paths", "acceptance_criteria"],
            "close_actions": ["decide", "complete"],
            "handoff_hint": "Start a full-mode meeting seeded with the recorded DECISION to implement and review it.",
        },
    },
    "brainstorm": {
        "overrides": {
            "defaults.mode": "discuss",
            "defaults.profile": "fast",
        },
        "summary": "Fast read-only discussion for exploring options, trade-offs, and open questions.",
        "guidance": (
            "RECIPE=BRAINSTORM: Explore distinct options concisely under the fast discussion budget, "
            "highlight key trade-offs, and converge on prioritized recommendations or next validation questions."
        ),
        "closing": {
            "template_sections": ["options", "trade_offs", "priorities", "validation_questions"],
            "close_actions": ["summary", "complete"],
            "handoff_hint": "Use --recipe plan to lock a DECISION, or a full-mode meeting to implement the top priority.",
        },
    },
}

# Fraction of a discussion/call/time budget that triggers a wrap_up_soon closing recommendation.
CLOSING_WRAP_UP_RATIO = 0.8

# Destructive command patterns that require explicit user approval
DESTRUCTIVE_PATTERNS = [
    re.compile(r"\bgit\s+push\b", re.IGNORECASE),
    re.compile(r"\bgit\s+commit\b", re.IGNORECASE),
    re.compile(r"\bgit\s+reset\s+--hard\b", re.IGNORECASE),
    re.compile(r"\bgit\s+clean\s+-[a-zA-Z]*f", re.IGNORECASE),
    re.compile(r"\brm\s+-[a-zA-Z]*r[a-zA-Z]*f", re.IGNORECASE),
]

# Secret redaction patterns (Section 8 & A10)
SECRET_PATTERNS = [
    (re.compile(r"sk-[A-Za-z0-9_\-]{16,}"), "[REDACTED_SECRET]"),
    (re.compile(r"sk-ant-[A-Za-z0-9_\-]{16,}"), "[REDACTED_SECRET]"),
    (re.compile(r"AIza[0-9A-Za-z_\-]{20,}"), "[REDACTED_SECRET]"),
    (re.compile(r"gh[pousr]_[A-Za-z0-9]{20,}"), "[REDACTED_SECRET]"),
    (re.compile(r"(?i)(Bearer\s+)[A-Za-z0-9._\-]{16,}"), r"\1[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?i)\b((?:OPENAI|ANTHROPIC|GEMINI|GOOGLE|CLAUDE|CODEX|API|AUTH|ACCESS|REFRESH)_[A-Z0-9_]*(?:KEY|TOKEN|SECRET))\s*[:=]\s*['\"]?([^\s'\",;]{6,})['\"]?"
        ),
        r"\1=[REDACTED]",
    ),
    (
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
        "[REDACTED_PRIVATE_KEY]",
    ),
]


def get_skill_dir() -> Path:
    """Resolve the portable roundtable skill package root."""
    return Path(__file__).resolve().parent.parent.parent


def get_state_root(repo_root: str | Path | None = None) -> Path:
    """Resolve session state root ($ROUNDTABLE_STATE_DIR > user config storage.state_dir > <repo>/.roundtable-tmp > XDG/home)."""
    from .config import get_configured_state_root

    return get_configured_state_root(repo_root=repo_root)


def redact_secrets(text: str) -> str:
    """Remove credential-like patterns before storing logs or diagnostics."""
    if not text:
        return text
    out = text
    for pattern, repl in SECRET_PATTERNS:
        out = pattern.sub(repl, out)
    return out


def redact_secrets_deep(obj: Any) -> Any:
    """Recursively redact secrets across nested dicts, lists, tuples, and strings."""
    if isinstance(obj, str):
        return redact_secrets(obj)
    if isinstance(obj, list):
        return [redact_secrets_deep(item) for item in obj]
    if isinstance(obj, tuple):
        return [redact_secrets_deep(item) for item in obj]
    if isinstance(obj, dict):
        return {k: redact_secrets_deep(v) for k, v in obj.items()}
    return obj


SPEECH_ACT_REQUIRED_KEYS = frozenset(
    {
        "type",
        "summary",
        "content",
        "target",
        "reply_to",
        "evidence",
        "block_reason",
        "unblock_condition",
        "requested_action",
        "knowledge_updates",
        "review",
        "decision",
    }
)

REVIEW_REQUIRED_KEYS = frozenset(
    {"verdict", "snapshot_id", "severity", "unverified_scope", "findings"}
)

FINDING_REQUIRED_KEYS = frozenset({"severity", "location", "issue", "suggestion"})

DECISION_REQUIRED_KEYS = frozenset(
    {
        "decision_id",
        "chosen_option",
        "rationale",
        "residual_risks",
        "dissents",
        "scope",
        "allowed_paths",
        "acceptance_criteria",
        "implementer",
        "reviewer",
        "made_progress",
        "progress_evidence",
    }
)


def validate_speech_act(data: Any) -> tuple[bool, list[str]]:
    """Validate structured speech-act JSON strictly against speech_act.schema.json."""
    errors: list[str] = []
    if not isinstance(data, dict):
        return False, ["response must be a JSON object"]

    keys = set(data.keys())
    missing = sorted(SPEECH_ACT_REQUIRED_KEYS - keys)
    extra = sorted(keys - SPEECH_ACT_REQUIRED_KEYS)
    if missing:
        errors.append(f"missing required keys: {', '.join(missing)}")
    if extra:
        errors.append(f"unexpected extra keys: {', '.join(extra)}")

    msg_type = data.get("type")
    if msg_type not in SPEECH_ACT_TYPES:
        errors.append(f"invalid type: {msg_type!r}")

    if not isinstance(data.get("summary"), str) or not data["summary"].strip():
        errors.append("summary must be a non-empty string")
    if not isinstance(data.get("content"), str) or not data["content"].strip():
        errors.append("content must be a non-empty string")

    valid_participants = registered_participant_ids()
    target = data.get("target")
    if target is not None and target not in (*valid_participants, "moderator", "user"):
        errors.append(f"invalid target: {target!r}")

    reply_to = data.get("reply_to")
    if reply_to is not None and (not isinstance(reply_to, int) or isinstance(reply_to, bool) or reply_to < 1):
        errors.append(f"invalid reply_to: {reply_to!r}")

    evidence = data.get("evidence")
    if not isinstance(evidence, list) or not all(isinstance(x, str) for x in evidence):
        errors.append("evidence must be an array of strings")

    k_updates = data.get("knowledge_updates")
    if not isinstance(k_updates, list) or not all(isinstance(x, str) for x in k_updates):
        errors.append("knowledge_updates must be an array of strings")

    for opt_str in ("block_reason", "unblock_condition", "requested_action"):
        val = data.get(opt_str)
        if val is not None and not isinstance(val, str):
            errors.append(f"{opt_str} must be a string or null")

    if msg_type == "BLOCK":
        if not isinstance(data.get("block_reason"), str) or not data["block_reason"].strip():
            errors.append("BLOCK requires non-empty block_reason")
        if not isinstance(data.get("unblock_condition"), str) or not data["unblock_condition"].strip():
            errors.append("BLOCK requires non-empty unblock_condition")

    review = data.get("review")
    if review is not None:
        if not isinstance(review, dict):
            errors.append("review must be an object or null")
        else:
            r_keys = set(review.keys())
            r_missing = sorted(REVIEW_REQUIRED_KEYS - r_keys)
            r_extra = sorted(r_keys - REVIEW_REQUIRED_KEYS)
            if r_missing:
                errors.append(f"review missing required keys: {', '.join(r_missing)}")
            if r_extra:
                errors.append(f"review unexpected extra keys: {', '.join(r_extra)}")
            if review.get("verdict") not in REVIEW_VERDICTS:
                errors.append(f"invalid review.verdict: {review.get('verdict')!r}")
            if not isinstance(review.get("snapshot_id"), str) or not review["snapshot_id"].strip():
                errors.append("review.snapshot_id must be a non-empty string")
            if review.get("severity") not in SEVERITIES:
                errors.append(f"invalid review.severity: {review.get('severity')!r}")
            unv = review.get("unverified_scope")
            if not isinstance(unv, list) or not all(isinstance(x, str) for x in unv):
                errors.append("review.unverified_scope must be an array of strings")
            findings = review.get("findings")
            if not isinstance(findings, list):
                errors.append("review.findings must be an array")
            else:
                for idx, f in enumerate(findings):
                    if not isinstance(f, dict):
                        errors.append(f"review.findings[{idx}] must be an object")
                        continue
                    f_keys = set(f.keys())
                    f_missing = sorted(FINDING_REQUIRED_KEYS - f_keys)
                    f_extra = sorted(f_keys - FINDING_REQUIRED_KEYS)
                    if f_missing:
                        errors.append(f"review.findings[{idx}] missing keys: {', '.join(f_missing)}")
                    if f_extra:
                        errors.append(f"review.findings[{idx}] extra keys: {', '.join(f_extra)}")
                    if f.get("severity") not in ("low", "medium", "high", "critical"):
                        errors.append(f"invalid review.findings[{idx}].severity: {f.get('severity')!r}")
                    for fk in ("location", "issue", "suggestion"):
                        if not isinstance(f.get(fk), str):
                            errors.append(f"review.findings[{idx}].{fk} must be a string")

    decision = data.get("decision")
    if decision is not None:
        if not isinstance(decision, dict):
            errors.append("decision must be an object or null")
        else:
            d_keys = set(decision.keys())
            d_missing = sorted(DECISION_REQUIRED_KEYS - d_keys)
            d_extra = sorted(d_keys - DECISION_REQUIRED_KEYS)
            if d_missing:
                errors.append(f"decision missing required keys: {', '.join(d_missing)}")
            if d_extra:
                errors.append(f"decision unexpected extra keys: {', '.join(d_extra)}")
            for req_key in ("decision_id", "chosen_option", "rationale", "scope"):
                if not isinstance(decision.get(req_key), str) or not decision[req_key].strip():
                    errors.append(f"decision.{req_key} must be a non-empty string")
            for list_key in ("residual_risks", "dissents", "allowed_paths", "acceptance_criteria"):
                lv = decision.get(list_key)
                if not isinstance(lv, list) or not all(isinstance(x, str) for x in lv):
                    errors.append(f"decision.{list_key} must be an array of strings")
            impl = decision.get("implementer")
            rev = decision.get("reviewer")
            if impl is not None and impl not in valid_participants:
                errors.append(f"invalid decision.implementer: {impl!r}")
            if rev is not None and rev not in valid_participants:
                errors.append(f"invalid decision.reviewer: {rev!r}")
            if not isinstance(decision.get("made_progress"), bool):
                errors.append("decision.made_progress must be a boolean")
            if not isinstance(decision.get("progress_evidence"), str):
                errors.append("decision.progress_evidence must be a string")

    return len(errors) == 0, errors
