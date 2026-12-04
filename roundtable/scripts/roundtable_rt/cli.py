"""Command-line interface dispatcher for roundtable scripts."""

from __future__ import annotations

import argparse
import json
import math
import os
import sys
import time
from pathlib import Path
from typing import Any

from .config import (
    SCHEMA_BY_KEY,
    format_effective_config_table,
    format_toml_value,
    get_repo_config_path,
    get_user_config_path,
    init_config_file,
    load_config_file,
    resolve_config_key,
    resolve_effective_config,
    scoped_repo_root,
    set_config_value,
    unset_config_value,
    validate_config_files,
    validate_configured_state_root,
    validate_effort_level,
    validate_model_name,
)
from .constants import (
    CLI_API_VERSION,
    CROSS_IMPLEMENT_POLICIES,
    DEFAULT_HOST,
    MAX_STATE_SCHEMA_VERSION,
    MIN_STATE_SCHEMA_VERSION,
    PARTICIPANTS,
    RECIPES,
    REVIEW_POLICIES,
    RUNTIME_VERSION,
    SPEECH_ACT_SCHEMA_VERSION,
    redact_secrets,
    redact_secrets_deep,
)
from .packaging import (
    default_bin_dir,
    launcher_path_for,
    rollback_runtime,
    run_sync_or_install,
    runtime_status,
    verify_self,
)
from .security import get_runtime_path, is_zipapp_runtime
from .engine import (
    add_knowledge,
    compute_next_turn,
    degrade_participant,
    delete_session,
    display_text,
    export_session_to_repo,
    get_status,
    init_session,
    invoke_participant,
    list_sessions,
    moderator_check,
    override_limit,
    pause_session,
    record_decision,
    record_entry,
    record_review,
    record_test_result,
    recover_session,
    replace_participant_session,
    resolve_session_id,
    restore_participant,
    resume_session,
    run_test_command,
    sessions_for_repo,
    snapshot_action,
    step_session,
    transition_phase,
    unblock_issue,
    update_summary,
    view_session,
)
from .engine_state import _load_state
from .git_ops import resolve_repo_root
from .storage import read_json, read_transcript, state_path


DURABLE_SETUP_KEYS = (
    "defaults.blind_rounds",
    "defaults.cross_implement",
    "defaults.review_policy",
    "defaults.profile",
)
SETUP_CONFIG_KEYS = (*DURABLE_SETUP_KEYS, "defaults.mode")


def _cli_reviewers(args: argparse.Namespace) -> list[str] | str | None:
    """Merge repeatable --reviewer and --reviewers (list or 'all') into one engine argument."""
    single = list(getattr(args, "reviewer", None) or [])
    multi = getattr(args, "reviewers", None)
    if single and multi:
        raise ValueError("REVIEWER_OPTION_CONFLICT: use either repeated --reviewer or --reviewers, not both")
    if multi is not None:
        text = str(multi).strip()
        if text.lower() == "all":
            return "all"
        return [part.strip() for part in text.split(",") if part.strip()]
    return single or None


def _add_config_scope_flags(parser: argparse.ArgumentParser) -> None:
    scope = parser.add_mutually_exclusive_group()
    scope.add_argument("--user", action="store_true", help="Write user config (default)")
    scope.add_argument("--repo", nargs="?", const=".", help="Write <repo>/.roundtable.toml instead of user config")


def _parse_participant_models(specs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs or []:
        if ":" not in spec:
            raise ValueError(f"Invalid --model format: {spec!r}. Expected cli:model_name (e.g. agy:gemini-4-neon-high, codex:gpt-5)")
        cli, model_name = spec.split(":", 1)
        cli = cli.strip()
        model_name = model_name.strip()
        if cli not in PARTICIPANTS:
            raise ValueError(f"Unknown CLI in --model: {cli!r}")
        if not model_name:
            raise ValueError(f"Empty model name in --model: {spec!r}")
        out[cli] = validate_model_name(cli, model_name)
    return out


def _parse_participant_efforts(specs: list[str] | None) -> dict[str, str]:
    out: dict[str, str] = {}
    for spec in specs or []:
        if ":" not in spec:
            raise ValueError(f"Invalid --effort format: {spec!r}. Expected cli:level (e.g. agy:high, codex:medium, claude:high)")
        cli, level = spec.split(":", 1)
        cli = cli.strip()
        level = level.strip()
        if cli not in PARTICIPANTS:
            raise ValueError(f"Unknown CLI in --effort: {cli!r}")
        if not level:
            raise ValueError(f"Empty effort level in --effort: {spec!r}")
        out[cli] = validate_effort_level(cli, level)
    return out


def _parse_token_budgets(specs: list[str] | None) -> dict[str, dict[str, Any]]:
    out: dict[str, dict[str, Any]] = {}
    for spec in specs or []:
        parts = spec.split(":")
        if len(parts) not in (2, 3):
            raise ValueError(f"Invalid --token-budget format: {spec!r}. Expected cli:max_tokens[:strict]")
        cli = parts[0].strip()
        if cli not in PARTICIPANTS:
            raise ValueError(f"Unknown CLI in --token-budget: {cli!r}")
        max_tok = int(parts[1])
        strict = len(parts) == 3 and parts[2].strip().lower() in ("strict", "true", "1")
        out[cli] = {"max_tokens": max_tok, "strict": strict}
    return out


def _print_json(data: Any) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _print_host_access(res: dict[str, Any]) -> None:
    print(f"Host access     : {res['repo']} (participants: {', '.join(res['participants']) or '-'})")
    for c in res["checks"]:
        label = {"ok": "OK", "not_applicable": "N/A"}.get(c["status"], c["status"].upper())
        tag = "" if c["confidence"] == "confirmed" else " (advisory)"
        who = f"{c['participant']}: " if c.get("participant") else ""
        where = f" {c['path']}" if c.get("path") else ""
        err = f" [{c['errno'] or 'error'}: {c['error']}]" if c.get("error") else ""
        note = f" - {c['detail']}" if c.get("detail") else ""
        print(f"  [{label}]{tag} {c['check']}: {who}{c['operation']}{where}{err}{note}")
    print("  Not verified by the host: " + "; ".join(res["unverified"]))
    print("Host access check passed." if res["ok"] else f"Host access check failed ({res['failures']} confirmed failure(s)).")


MAX_TEXT_FILE_BYTES = 1024 * 1024
_TEXT_FILE_DESTS: dict[str, tuple[str, bool]] = {}


def _add_text_arg(parser: argparse.ArgumentParser, flag: str, *, required: bool = False, default: Any = None, append: bool = False) -> None:
    """Add ``--x`` plus ``--x-file PATH`` (UTF-8, ``-`` = stdin).

    Windows PowerShell and the ``roundtable.cmd`` launcher cannot carry newlines or embedded
    double quotes in native-command arguments, so host-authored text needs a file channel.
    """
    dest = flag.lstrip("-").replace("-", "_")
    file_dest = f"{dest}_file"
    _TEXT_FILE_DESTS[file_dest] = (dest, append)
    if append:
        parser.add_argument(flag, dest=dest, action="append", default=[])
        parser.add_argument(f"{flag}-file", dest=file_dest, action="append", default=[], metavar="PATH",
                            help=f"Read one {flag} entry from a UTF-8 file ('-' for stdin); repeatable")
        return
    group = parser.add_mutually_exclusive_group(required=required)
    group.add_argument(flag, dest=dest, default=default)
    group.add_argument(f"{flag}-file", dest=file_dest, default=None, metavar="PATH",
                       help=f"Read {flag} from a UTF-8 file ('-' for stdin)")


def _read_text_file_arg(path: str, flag: str, stdin_used: list[bool]) -> str:
    if not path:
        raise ValueError(f"--{flag}-file: path must not be empty")
    if path == "-":
        if stdin_used[0]:
            raise ValueError(f"--{flag}-file: stdin ('-') can only be used once per command")
        stdin_used[0] = True
        data = sys.stdin.buffer.read(MAX_TEXT_FILE_BYTES + 1)
    else:
        with open(path, "rb") as handle:
            data = handle.read(MAX_TEXT_FILE_BYTES + 1)
    if len(data) > MAX_TEXT_FILE_BYTES:
        raise ValueError(f"--{flag}-file exceeds {MAX_TEXT_FILE_BYTES} bytes: {path}")
    try:
        text = data.decode("utf-8-sig")
    except UnicodeDecodeError as exc:
        raise ValueError(f"--{flag}-file must be UTF-8 text: {path}") from exc
    # Normalise Windows line endings and drop the single trailing newline editors append.
    text = text.replace("\r\n", "\n")
    return text[:-1] if text.endswith("\n") else text


def _resolve_text_file_args(args: argparse.Namespace) -> None:
    stdin_used = [False]
    for file_dest, (dest, append) in _TEXT_FILE_DESTS.items():
        value = getattr(args, file_dest, None)
        if value is None or (append and not value):
            continue
        flag = dest.replace("_", "-")
        if append:
            current = list(getattr(args, dest, None) or [])
            current.extend(_read_text_file_arg(path, flag, stdin_used) for path in value)
            setattr(args, dest, current)
        else:
            setattr(args, dest, _read_text_file_arg(value, flag, stdin_used))


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="roundtable", description="Roundtable Agent Skill engine")
    sub = parser.add_subparsers(dest="cmd", required=True)

    # init
    p_init = sub.add_parser("init", help="Start a new isolated roundtable session")
    p_init.add_argument("--repo", required=True)
    p_init.add_argument("--title", required=True)
    _add_text_arg(p_init, "--agenda", required=True)
    _add_text_arg(p_init, "--scope", default="")
    _add_text_arg(p_init, "--acceptance", append=True)
    p_init.add_argument("--mode", default=None, choices=["full", "discuss", "plan", "review"])
    p_init.add_argument("--blind-rounds", type=int, default=None, help="Number of blind opening rounds (0–4)")
    p_init.add_argument("--profile", default=None, choices=["fast", "balanced", "deep"])
    p_init.add_argument("--recipe", default=None, choices=RECIPES)
    p_init.add_argument("--cross-implement", choices=CROSS_IMPLEMENT_POLICIES, help="Override the cross-implementation preference")
    p_init.add_argument("--review-policy", choices=REVIEW_POLICIES, help="Override the default reviewer assignment policy")
    p_init.add_argument("--model", dest="participant_models", action="append", default=[])
    p_init.add_argument("--effort", dest="participant_efforts", action="append", default=[])
    p_init.add_argument("--host", default=None, choices=PARTICIPANTS)
    p_init.add_argument("--participants", default=None, help="Comma-separated sub-CLI meeting participants")
    p_init.add_argument(
        "--reviewer", action="append", default=[], choices=PARTICIPANTS,
        help="Designated reviewer (repeat for multiple independent reviewers; default is one)",
    )
    p_init.add_argument(
        "--reviewers", default=None,
        help="Comma-separated reviewer list or 'all' (every configured participant)",
    )
    p_init.add_argument("--base", dest="review_base", default=None)
    p_init.add_argument("--host-conversation")
    p_init.add_argument("--excerpt", default=None)
    p_init.add_argument("--excerpt-file", default=None)
    p_init.add_argument("--id", dest="custom_id", default=None)
    p_init.add_argument("--max-total-calls", type=int, default=None)
    p_init.add_argument("--max-discussion-calls", type=int, default=None)
    p_init.add_argument("--max-moderator-checks", type=int, default=None)
    p_init.add_argument("--max-revisions", type=int, default=None)
    p_init.add_argument("--max-no-progress", type=int, default=None)
    p_init.add_argument("--max-total-seconds", type=int, default=None)
    p_init.add_argument("--max-call-seconds", type=int, default=None)
    p_init.add_argument("--max-input-bytes", type=int, default=None)
    p_init.add_argument("--token-budget", action="append", default=[])
    p_init.add_argument("--trust-repo-config", action="store_true")
    p_init.add_argument("--no-repo-config", action="store_true")
    p_init.add_argument(
        "--approval-policy", choices=["manual", "auto"], default=None,
        help="Session approval policy chosen by the user at start (default manual). 'auto' needs explicit grants",
    )
    p_init.add_argument(
        "--auto-implement-path", action="append", default=[],
        help="Grant: first implementation may proceed when the DECISION paths stay within these (repeatable; full mode)",
    )
    p_init.add_argument(
        "--auto-max-total-calls", type=int, default=None,
        help="Grant: an exhausted max_total_calls may be extended up to this cap",
    )
    p_init.add_argument(
        "--auto-max-total-seconds", type=int, default=None,
        help="Grant: an exhausted max_total_seconds may be extended up to this cap",
    )

    # list
    p_list = sub.add_parser("list", help="List saved sessions (metadata only)")
    p_list.add_argument("--repo", default=None)

    # resume
    p_res = sub.add_parser("resume", help="Resume a saved roundtable session")
    p_res.add_argument("session_id")
    p_res.add_argument("--host-conversation")
    p_res.add_argument("--host", choices=PARTICIPANTS, help="Confirm the saved host")
    p_res.add_argument("--force-rebind", action="store_true")

    # pause
    p_pause = sub.add_parser("pause", help="Pause session and stop runtime clock")
    p_pause.add_argument("session_id")
    p_pause.add_argument("--reason", default="Paused by user")

    # status
    p_stat = sub.add_parser("status", help="Pure read-only status and usage summary")
    p_stat.add_argument("session_id", nargs="?")
    p_stat.add_argument("--json", dest="as_json", action="store_true")
    p_stat.add_argument("--repo")
    p_stat.add_argument("--watch", action="store_true")
    p_stat.add_argument("--interval", type=float, default=None)
    p_stat.add_argument("--iterations", type=int)

    p_view = sub.add_parser("view", help="Read saved roundtable transcripts and reports")
    p_view.add_argument("session_id", nargs="?")
    p_view.add_argument("--repo")
    p_view.add_argument("--json", dest="as_json", action="store_true")
    p_view.add_argument("--tail", type=int)
    p_view.set_defaults(section="transcript")
    sections = p_view.add_mutually_exclusive_group()
    for section in ("list", "transcript", "summary", "decision", "review", "all"):
        sections.add_argument(f"--{section}", dest="section", action="store_const", const=section)

    p_export = sub.add_parser("export", help="Export redacted Markdown to the repository's .roundtable directory")
    p_export.add_argument("session_id", nargs="?")
    p_export.add_argument("--repo")
    p_export.add_argument("--to-repo", action="store_true", required=True)
    p_export.add_argument("--out")

    # next-turn
    p_nxt = sub.add_parser("next-turn", help="Compute next dynamic speaker and reason")
    p_nxt.add_argument("session_id")

    # record
    p_rec = sub.add_parser("record", help="Record a validated transcript entry (host/user/system)")
    p_rec.add_argument("session_id")
    p_rec.add_argument("--speaker", required=True)
    p_rec.add_argument("--role", required=True)
    p_rec.add_argument("--type", dest="entry_type", required=True)
    _add_text_arg(p_rec, "--summary", required=True)
    _add_text_arg(p_rec, "--content", required=True)
    p_rec.add_argument("--target", default=None)
    p_rec.add_argument("--reply-to", type=int, default=None)
    p_rec.add_argument("--evidence", action="append", default=[])
    p_rec.add_argument("--block-reason", default=None)
    p_rec.add_argument("--unblock-condition", default=None)
    p_rec.add_argument("--requested-action", default=None)
    p_rec.add_argument("--knowledge", action="append", default=[])
    p_rec.add_argument("--invocation-id", default=None)

    # unblock
    p_unb = sub.add_parser("unblock", help="Resolve an active BLOCK")
    p_unb.add_argument("session_id")
    p_unb.add_argument("--block-seq", type=int, required=True)
    p_unb.add_argument("--by", default="moderator")
    _add_text_arg(p_unb, "--reason", required=True)

    # moderator-check
    p_mc = sub.add_parser("moderator-check", help="Record moderator progress/stall check")
    p_mc.add_argument("session_id")
    p_mc.add_argument("--made-progress", required=True, choices=["true", "false"])
    _add_text_arg(p_mc, "--evidence", default="")
    _add_text_arg(p_mc, "--summary", default="")

    # decide
    p_dec = sub.add_parser("decide", help="Record moderator DECISION and assign implementer/reviewer")
    p_dec.add_argument("session_id")
    p_dec.add_argument("--decision-id", required=True)
    _add_text_arg(p_dec, "--chosen", required=True)
    _add_text_arg(p_dec, "--rationale", required=True)
    _add_text_arg(p_dec, "--scope", required=True)
    p_dec.add_argument("--implementer", default=None)
    p_dec.add_argument(
        "--reviewer", action="append", default=[],
        help="Designated reviewer (repeat for multiple independent reviewers; default is one)",
    )
    p_dec.add_argument(
        "--reviewers", default=None,
        help="Comma-separated reviewer list or 'all' (every active participant except the implementer)",
    )
    p_dec.add_argument(
        "--user-approved", action="store_true",
        help="Allow replacing a decision while its review cycle still has submitted verdicts",
    )
    p_dec.add_argument("--lead-proposer", choices=PARTICIPANTS, help="Participant whose proposal was adopted")
    p_dec.add_argument("--allowed-path", action="append", default=[])
    p_dec.add_argument("--risk", action="append", default=[])
    _add_text_arg(p_dec, "--dissent", append=True)
    _add_text_arg(p_dec, "--criteria", append=True)
    _add_text_arg(p_dec, "--summary", default="")

    # phase
    p_ph = sub.add_parser("phase", help="Transition session phase with safety guards")
    p_ph.add_argument("session_id")
    p_ph.add_argument("new_phase", choices=["discuss", "decide", "implement", "review", "complete", "paused", "aborted"])
    p_ph.add_argument("--reason", default="")
    p_ph.add_argument("--user-approved", action="store_true")
    p_ph.add_argument("--allow-dirty", action="store_true")
    p_ph.add_argument("--allow-drift-override", action="store_true")
    p_ph.add_argument("--approval-ref", type=int, default=None)
    p_ph.add_argument(
        "--use-preapproval", action="store_true",
        help="Host decision: use the session's init-time grant for the first implementation (rechecked under lock)",
    )
    p_ph.add_argument("--decision-ref", type=int, default=None, help="Current DECISION seq bound by --use-preapproval")

    # snapshot
    p_snap = sub.add_parser("snapshot", help="Capture/verify Git snapshot and meeting diff")
    p_snap.add_argument("session_id")
    p_snap.add_argument("--kind", default="check", choices=["baseline", "pre_impl", "post_impl", "review_target", "check"])

    # run-test (host-executed observed test gate)
    p_rtst = sub.add_parser("run-test", help="Execute test command directly in active work_root and bind exit_code to snapshot")
    p_rtst.add_argument("session_id")
    p_rtst.add_argument("--command", required=True)
    p_rtst.add_argument("--timeout", type=int, default=None)
    p_rtst.add_argument("--shell", dest="use_shell", action="store_true")

    # record-test
    p_tst = sub.add_parser("record-test", help="Record manual/unobserved test attestation bound to current snapshot")
    p_tst.add_argument("session_id")
    p_tst.add_argument("--command", required=True)
    p_tst.add_argument("--status", required=True, choices=["pass", "fail", "not_run"])
    p_tst.add_argument("--output", default="")

    # degrade / restore
    p_deg = sub.add_parser("degrade", help="Drop a failed sub-CLI into 2-way mode after user confirmation")
    p_deg.add_argument("session_id")
    p_deg.add_argument("--drop", dest="participant", required=True, choices=PARTICIPANTS)
    p_deg.add_argument("--reason", required=True)
    p_deg.add_argument("--user-approved", action="store_true")
    p_deg.add_argument("--approval-ref", type=int, default=None)

    p_rst = sub.add_parser("restore", help="Re-enable a degraded sub-CLI participant")
    p_rst.add_argument("session_id")
    p_rst.add_argument("--participant", required=True, choices=PARTICIPANTS)
    p_rst.add_argument("--reason", default="CLI recovered")

    # step
    p_stp = sub.add_parser("step", help="Inspect next turn + status, optionally executing the next sub-CLI turn")
    p_stp.add_argument("session_id")
    p_stp.add_argument("--execute", action="store_true")
    _add_text_arg(p_stp, "--task", default="")
    p_stp.add_argument(
        "--parallel-round", action="store_true",
        help="Opt in: run one read-only discussion round for every active participant concurrently "
             "from one shared briefing (requires --execute; promotes the session to state schema v4)",
    )
    _add_text_arg(p_stp, "--briefing", default=None)
    p_stp.add_argument(
        "--retry-round", action="store_true",
        help="With --parallel-round: rerun only the missing members of the open round with its frozen briefing",
    )

    # record-review
    p_rev = sub.add_parser("record-review", help="Record independent review verdict bound to snapshot")
    p_rev.add_argument("session_id")
    p_rev.add_argument("--reviewer", required=True)
    p_rev.add_argument("--verdict", required=True, choices=["APPROVE", "REQUEST_CHANGES", "REDESIGN"])
    p_rev.add_argument("--snapshot-id", required=True)
    p_rev.add_argument("--severity", default="none", choices=["none", "low", "medium", "high", "critical"])
    _add_text_arg(p_rev, "--summary", required=True)
    _add_text_arg(p_rev, "--content", required=True)
    p_rev.add_argument("--unverified", action="append", default=[])
    _add_text_arg(p_rev, "--finding", append=True)

    # knowledge
    p_kn = sub.add_parser("knowledge", help="Append verified repository fact to session knowledge.md")
    p_kn.add_argument("session_id")
    _add_text_arg(p_kn, "--add", required=True)
    p_kn.add_argument("--source", default="host")

    # summary
    p_sum = sub.add_parser("summary", help="Write/update session summary.md with #seq watermark")
    p_sum.add_argument("session_id")
    _add_text_arg(p_sum, "--content", required=True)
    p_sum.add_argument("--watermark-seq", type=int, default=None)

    # override-limit
    p_ovr = sub.add_parser("override-limit", help="Explicitly adjust an operational limit")
    p_ovr.add_argument("session_id")
    p_ovr.add_argument("--limit", required=True)
    p_ovr.add_argument("--value", type=int, required=True)
    p_ovr.add_argument("--reason", required=True)
    p_ovr.add_argument("--user-approved", action="store_true")
    p_ovr.add_argument(
        "--use-preapproval", action="store_true",
        help="Host decision: extend an exhausted total time/call budget within the init-time cap",
    )

    # recover
    p_rcv = sub.add_parser("recover", help="Repair torn transcript, reconcile interrupted calls, check drift")
    p_rcv.add_argument("session_id")

    # replace-session
    p_rpl = sub.add_parser("replace-session", help="Trigger clean native session replacement for a sub-CLI")
    p_rpl.add_argument("session_id")
    p_rpl.add_argument("--participant", required=True, choices=PARTICIPANTS)
    p_rpl.add_argument("--reason", required=True)

    # delete
    p_del = sub.add_parser("delete", help="Delete one roundtable session directory (requires --user-approved)")
    p_del.add_argument("session_id")
    p_del.add_argument("--user-approved", action="store_true")

    # invoke
    p_inv = sub.add_parser("invoke", help="Invoke a configured sub-CLI with delta delivery and limits")
    p_inv.add_argument("session_id")
    p_inv.add_argument("--participant", required=True, choices=PARTICIPANTS)
    p_inv.add_argument("--role", default="participant", choices=["participant", "implementer", "reviewer"])
    p_inv.add_argument("--mode", default="read-only", choices=["read-only", "write"])
    _add_text_arg(p_inv, "--task", default="")
    p_inv.add_argument("--allowed-path", action="append", default=[])
    p_inv.add_argument("--snapshot-id", default=None)
    p_inv.add_argument("--model", default=None)
    p_inv.add_argument("--effort", default=None)
    p_inv.add_argument("--dry-run", action="store_true")

    # config
    p_cfg = sub.add_parser("config", help="Manage Roundtable TOML configuration files")
    cfg_sub = p_cfg.add_subparsers(dest="config_cmd", required=True)

    p_cfg_init = cfg_sub.add_parser("init", help="Create a commented config template")
    _add_config_scope_flags(p_cfg_init)
    p_cfg_init.add_argument("--force", action="store_true", help="Overwrite an existing config file")

    p_cfg_path = cfg_sub.add_parser("path", help="Print resolved user and repository config paths")
    p_cfg_path.add_argument("--repo", default=None)
    p_cfg_path.add_argument("--json", dest="as_json", action="store_true")

    p_cfg_show = cfg_sub.add_parser("show", help="Show configured or effective settings")
    p_cfg_show.add_argument("--repo", default=None)
    p_cfg_show.add_argument("--effective", action="store_true")
    p_cfg_show.add_argument("--sources", action="store_true")
    p_cfg_show.add_argument("--setup", action="store_true", help="Preview first-meeting settings for the target project")
    p_cfg_show.add_argument("--recipe", default=None, choices=RECIPES, help="Apply a built-in workflow recipe to the preview")
    p_cfg_show.add_argument("--no-repo-config", action="store_true", help="Ignore repository configuration")
    p_cfg_show.add_argument("--trust-repo-config", action="store_true")
    p_cfg_show.add_argument("--json", dest="as_json", action="store_true")

    p_cfg_get = cfg_sub.add_parser("get", help="Read one configuration key")
    p_cfg_get.add_argument("key")
    p_cfg_get.add_argument("--repo", default=None)
    p_cfg_get.add_argument("--effective", action="store_true")
    p_cfg_get.add_argument("--no-repo-config", action="store_true", help="Ignore repository configuration")
    p_cfg_get.add_argument("--trust-repo-config", action="store_true")
    p_cfg_get.add_argument("--json", dest="as_json", action="store_true")

    p_cfg_set = cfg_sub.add_parser("set", help="Set one configuration key while preserving comments")
    p_cfg_set.add_argument("key")
    p_cfg_set.add_argument("value")
    _add_config_scope_flags(p_cfg_set)

    p_cfg_unset = cfg_sub.add_parser("unset", help="Comment out one configuration key while preserving comments")
    p_cfg_unset.add_argument("key")
    _add_config_scope_flags(p_cfg_unset)

    p_cfg_val = cfg_sub.add_parser("validate", help="Validate Roundtable configuration file(s)")
    p_cfg_val.add_argument("--repo", default=None)
    p_cfg_val.add_argument("--file", dest="file_path", default=None)
    p_cfg_val.add_argument("--trust-repo-config", action="store_true")
    p_cfg_val.add_argument("--json", dest="as_json", action="store_true")

    # capabilities
    p_caps = sub.add_parser("capabilities", help="Report runtime version, CLI API contract, schema bounds, and features")
    p_caps.add_argument("--json", dest="as_json", action="store_true")

    # verify
    p_ver = sub.add_parser("verify", help="Verify Roundtable installation integrity (--self) or host environment")
    p_ver.add_argument("--self", dest="verify_self", action="store_true", help="Verify runtime archive manifest, Python interpreter, thin skills, and repo shadowing")
    p_ver.add_argument("--bin-dir", default=None, help="User-space bin directory containing roundtable launcher (default ~/.local/bin)")
    p_ver.add_argument("--host-access", dest="host_access", action="store_true", help="Check host repo/state/temp/CLI-home access and TCP socket creation without any provider call")
    p_ver.add_argument("--participants", default=None, help="Comma-separated participants for --host-access (default: all registered)")
    p_ver.add_argument("--repo", default=None, help="Target repository path to check for project-local skill shadowing")
    p_ver.add_argument("--json", dest="as_json", action="store_true")

    # install
    p_inst = sub.add_parser("install", help="Install immutable user-space runtime and thin declarative skills")
    inst_op = p_inst.add_mutually_exclusive_group()
    inst_op.add_argument("--force", action="store_true", help="Allow replacing installations while sessions are active")
    inst_op.add_argument("--check", action="store_true", help="Check whether installed thin skills are in sync without writing")
    p_inst.add_argument("--bin-dir", default=None, help="Target bin directory for roundtable launcher (default ~/.local/bin)")
    p_inst.add_argument("--python", dest="python_path", default=None, help="Explicit absolute Python 3.10+ interpreter path")
    p_inst.add_argument("--expected-sha256", default=None, help="Expected SHA-256 hex digest of the runtime archive")
    p_inst.add_argument("--sha256-file", default=None, help="Path to a SHA-256 digest file for external verification")
    p_inst.add_argument("--source", default=None, help="Path to Roundtable skill source directory")
    p_inst.add_argument("--skill-only", action="store_true", help="Sync only declarative skill directories without rebuilding runtime")
    p_inst.add_argument("--prune", action="store_true", help="Unavailable: retained runtimes may be in use by other projects")
    p_inst.add_argument("--json", dest="as_json", action="store_true")

    # self (runtime management & rollback)
    p_self = sub.add_parser("self", help="Inspect or roll back the user-space Roundtable runtime")
    self_sub = p_self.add_subparsers(dest="self_cmd", required=True)
    p_self_status = self_sub.add_parser("status", help="Show installed runtime archives and launcher pointer")
    p_self_status.add_argument("--bin-dir", default=None)
    p_self_status.add_argument("--json", dest="as_json", action="store_true")
    p_self_rb = self_sub.add_parser("rollback", help="Atomically switch launcher back to previous retained runtime archive")
    p_self_rb.add_argument("--bin-dir", default=None)
    p_self_rb.add_argument("--json", dest="as_json", action="store_true")

    args = parser.parse_args(argv)
    # `step` and `next-turn` render transcript-derived summaries and queue text that a sub-CLI must not
    # see outside its frozen prompt (e.g. same-round peers of an open parallel round). Check the
    # guard before any --*-file argument is read.
    host_only_violation = (
        args.cmd in ("status", "view", "export", "config", "install", "self", "verify", "step", "next-turn")
        and os.environ.get("ROUNDTABLE_SUBCLI") == "1"
    )
    if not host_only_violation:
        try:
            _resolve_text_file_args(args)
        except (OSError, ValueError) as exc:
            parser.error(str(exc))

    try:
        if host_only_violation:
            raise RuntimeError(
                "HOST_ONLY: session viewers, step/next-turn, exports, config, and runtime management commands "
                "are for the host and user"
            )

        if args.cmd == "init":
            excerpt = args.excerpt
            if args.excerpt_file:
                excerpt = Path(args.excerpt_file).read_text(encoding="utf-8")
            overrides = {}
            for k in (
                "max_total_calls",
                "max_discussion_calls",
                "max_moderator_checks",
                "max_revisions",
                "max_no_progress",
                "max_total_seconds",
                "max_call_seconds",
                "max_input_bytes",
            ):
                val = getattr(args, k)
                if val is not None:
                    overrides[k] = val
            res = init_session(
                repo=args.repo,
                title=args.title,
                agenda=args.agenda,
                scope=args.scope,
                acceptance_criteria=args.acceptance,
                mode=args.mode,
                blind_rounds=args.blind_rounds,
                host=args.host,
                participants=args.participants,
                host_conversation_id=args.host_conversation,
                excerpt=excerpt,
                custom_id=args.custom_id,
                limits_override=overrides or None,
                token_budgets=_parse_token_budgets(args.token_budget),
                profile=args.profile,
                recipe=args.recipe,
                cross_implement=args.cross_implement,
                review_policy=args.review_policy,
                participant_models=_parse_participant_models(args.participant_models),
                participant_efforts=_parse_participant_efforts(args.participant_efforts),
                reviewers=_cli_reviewers(args),
                review_base=args.review_base,
                trust_repo_config=args.trust_repo_config,
                use_repo_config=not args.no_repo_config,
                approval_policy=args.approval_policy,
                auto_implement_paths=args.auto_implement_path,
                auto_max_total_calls=args.auto_max_total_calls,
                auto_max_total_seconds=args.auto_max_total_seconds,
            )
            _print_json(res)
            return 0

        if args.cmd == "list":
            repo_filter = resolve_repo_root(os.path.expanduser(args.repo)) if args.repo else None
            _print_json({"sessions": list_sessions(repo_filter)})
            return 0

        if args.cmd == "resume":
            _print_json(
                resume_session(
                    args.session_id,
                    host=args.host,
                    host_conversation_id=args.host_conversation,
                    force_rebind=args.force_rebind,
                )
            )
            return 0

        if args.cmd == "pause":
            _print_json(pause_session(args.session_id, reason=args.reason))
            return 0

        if args.cmd == "status":
            scoped_repo = resolve_repo_root(os.path.expanduser(args.repo)) if args.repo else None
            with scoped_repo_root(scoped_repo):
                interval = args.interval
                if interval is None:
                    resolved_cfg = resolve_effective_config(repo_root=args.repo, use_repo_config=bool(args.repo))
                    interval = float(resolved_cfg["values"]["defaults.status_interval"])
                if not math.isfinite(interval) or interval <= 0:
                    raise ValueError("--interval must be a positive finite number")
                if args.iterations is not None and (not args.watch or args.iterations < 1):
                    raise ValueError("--iterations requires --watch and a positive count")
                session_id = resolve_session_id(args.session_id, args.repo)
                iteration = 0
                try:
                    while True:
                        st = get_status(session_id)
                        if args.as_json and args.watch:
                            print(json.dumps(st, ensure_ascii=False), flush=True)
                        elif args.as_json:
                            _print_json(st)
                        else:
                            if iteration and sys.stdout.isatty():
                                print("\x1b[2J\x1b[H", end="")
                            print(display_text(st["formatted"]), flush=True)
                        iteration += 1
                        if not args.watch or iteration == args.iterations:
                            break
                        time.sleep(interval)
                except KeyboardInterrupt:
                    return 0
                return 0

        if args.cmd == "view":
            if args.tail is not None and args.tail < 0:
                raise ValueError("--tail must be nonnegative")
            scoped_repo = resolve_repo_root(os.path.expanduser(args.repo)) if args.repo else None
            with scoped_repo_root(scoped_repo):
                if args.section == "list":
                    if args.session_id is not None:
                        raise ValueError("--list accepts --repo but no session ID")
                    rows = sessions_for_repo(args.repo)
                    rows = rows[:args.tail]
                    if args.as_json:
                        _print_json({"sessions": rows})
                    elif not rows:
                        print("No roundtable sessions found for this repository.")
                    else:
                        for row in rows:
                            print(display_text(f"{row['id']}  {row['status']}/{row['phase']}  {row['title']}"))
                    return 0
                result = view_session(resolve_session_id(args.session_id, args.repo), args.section, args.tail)
                if args.as_json:
                    _print_json(result)
                else:
                    print(result["formatted"])
                return 0

        if args.cmd == "export":
            scoped_repo = resolve_repo_root(os.path.expanduser(args.repo)) if args.repo else None
            with scoped_repo_root(scoped_repo):
                _print_json(export_session_to_repo(resolve_session_id(args.session_id, args.repo), args.out))
            return 0

        if args.cmd == "next-turn":
            st = _load_state(args.session_id)
            tr = read_transcript(args.session_id, ignore_corrupt_tail=True)
            _print_json(compute_next_turn(st, tr))
            return 0

        if args.cmd == "record":
            res = record_entry(
                session_id=args.session_id,
                speaker=args.speaker,
                role=args.role,
                entry_type=args.entry_type,
                summary=args.summary,
                content=args.content,
                target=args.target,
                reply_to=args.reply_to,
                evidence=args.evidence,
                block_reason=args.block_reason,
                unblock_condition=args.unblock_condition,
                requested_action=args.requested_action,
                knowledge_updates=args.knowledge,
                invocation_id=args.invocation_id,
            )
            _print_json(res)
            return 0

        if args.cmd == "unblock":
            _print_json(unblock_issue(args.session_id, args.block_seq, args.by, args.reason))
            return 0

        if args.cmd == "moderator-check":
            _print_json(
                moderator_check(
                    args.session_id,
                    made_progress=(args.made_progress == "true"),
                    evidence=args.evidence,
                    summary=args.summary,
                )
            )
            return 0

        if args.cmd == "decide":
            _print_json(
                record_decision(
                    session_id=args.session_id,
                    decision_id=args.decision_id,
                    chosen_option=args.chosen,
                    rationale=args.rationale,
                    scope=args.scope,
                    implementer=args.implementer,
                    reviewers=_cli_reviewers(args),
                    user_approved=args.user_approved,
                    allowed_paths=args.allowed_path,
                    residual_risks=args.risk,
                    dissents=args.dissent,
                    acceptance_criteria=args.criteria,
                    summary=args.summary,
                    lead_proposer=args.lead_proposer,
                )
            )
            return 0

        if args.cmd == "phase":
            _print_json(
                transition_phase(
                    args.session_id,
                    args.new_phase,
                    reason=args.reason,
                    user_approved=args.user_approved,
                    allow_dirty=args.allow_dirty,
                    allow_drift_override=args.allow_drift_override,
                    approval_ref=args.approval_ref,
                    use_preapproval=args.use_preapproval,
                    decision_ref=args.decision_ref,
                )
            )
            return 0

        if args.cmd == "snapshot":
            _print_json(snapshot_action(args.session_id, kind=args.kind))
            return 0

        if args.cmd == "run-test":
            res = run_test_command(
                args.session_id,
                args.command,
                timeout_seconds=args.timeout,
                use_shell=args.use_shell,
            )
            _print_json(res)
            return 0 if res["test"]["status"] == "pass" else 2

        if args.cmd == "record-test":
            _print_json(record_test_result(args.session_id, args.command, args.status, args.output))
            return 0

        if args.cmd == "degrade":
            _print_json(
                degrade_participant(
                    args.session_id,
                    args.participant,
                    reason=args.reason,
                    user_approved=args.user_approved,
                    approval_ref=args.approval_ref,
                )
            )
            return 0

        if args.cmd == "restore":
            _print_json(restore_participant(args.session_id, args.participant, reason=args.reason))
            return 0

        if args.cmd == "step":
            res = step_session(
                args.session_id, execute=args.execute, task=args.task,
                parallel_round=args.parallel_round, briefing=args.briefing, retry_round=args.retry_round,
            )
            _print_json(res)
            if args.parallel_round:
                round_res = res.get("parallel_round") or {}
                if round_res.get("rejected"):
                    return 1
                return 0 if round_res.get("ok") else 2
            if res.get("executed") and not (res.get("invocation") or {}).get("ok"):
                return 2
            return 0

        if args.cmd == "record-review":
            findings = [json.loads(f) for f in (args.finding or [])]
            _print_json(
                record_review(
                    session_id=args.session_id,
                    reviewer=args.reviewer,
                    verdict=args.verdict,
                    snapshot_id=args.snapshot_id,
                    severity=args.severity,
                    summary=args.summary,
                    content=args.content,
                    unverified_scope=args.unverified,
                    findings=findings,
                )
            )
            return 0

        if args.cmd == "knowledge":
            _print_json(add_knowledge(args.session_id, args.add, args.source))
            return 0

        if args.cmd == "summary":
            _print_json(update_summary(args.session_id, args.content, args.watermark_seq))
            return 0

        if args.cmd == "override-limit":
            _print_json(
                override_limit(
                    args.session_id,
                    args.limit,
                    args.value,
                    args.reason,
                    args.user_approved,
                    use_preapproval=args.use_preapproval,
                )
            )
            return 0

        if args.cmd == "recover":
            _print_json(recover_session(args.session_id))
            return 0

        if args.cmd == "replace-session":
            _print_json(replace_participant_session(args.session_id, args.participant, args.reason))
            return 0

        if args.cmd == "delete":
            _print_json(delete_session(args.session_id, args.user_approved))
            return 0

        if args.cmd == "invoke":
            res = invoke_participant(
                session_id=args.session_id,
                participant=args.participant,
                role=args.role,
                mode=args.mode,
                task=args.task,
                allowed_paths=args.allowed_path,
                snapshot_id=args.snapshot_id,
                model=args.model,
                effort=args.effort,
                dry_run=args.dry_run,
            )
            _print_json(res)
            return 0 if res.get("ok") else 2

        if args.cmd == "config":
            if args.config_cmd == "init":
                repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo is not None else None
                _print_json(
                    init_config_file(
                        repo_root=repo_root,
                        is_repo_config=(args.repo is not None),
                        force=args.force,
                    )
                )
                return 0

            if args.config_cmd == "path":
                user_p = get_user_config_path()
                repo_p = get_repo_config_path(Path(args.repo).expanduser().resolve()) if args.repo else None
                payload = {
                    "user": {"path": str(user_p), "exists": user_p.exists()},
                    "repo": {"path": str(repo_p), "exists": repo_p.exists()} if repo_p else None,
                }
                if args.as_json:
                    _print_json(payload)
                else:
                    print(f"user: {user_p} ({'exists' if user_p.exists() else 'missing'})")
                    if repo_p:
                        print(f"repo: {repo_p} ({'exists' if repo_p.exists() else 'missing'})")
                return 0

            if args.config_cmd == "show":
                if args.setup:
                    repo_root = resolve_repo_root(os.path.expanduser(args.repo or os.getcwd()))
                else:
                    repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo else None
                use_repo_config = bool(repo_root) and not args.no_repo_config
                repo_path = get_repo_config_path(repo_root) if use_repo_config else None
                has_config = get_user_config_path().exists() or (repo_path is not None and repo_path.exists())
                if args.setup or args.effective or args.sources or args.recipe or not has_config:
                    resolved = resolve_effective_config(
                        repo_root=repo_root,
                        recipe=args.recipe,
                        trust_repo_config=args.trust_repo_config,
                        use_repo_config=use_repo_config,
                    )
                    if args.setup:
                        with scoped_repo_root(repo_root):
                            validate_configured_state_root(repo_root)
                            first_run = not list_sessions(repo_root)
                        first_global_run = not resolved["files"]["user"]["exists"]
                        setup_recipe_overrides = [
                            key for key in SETUP_CONFIG_KEYS if key in resolved["recipe_overrides"]
                        ]
                        persistence_note = (
                            "Use init flags to apply changes to this meeting only. "
                            "Saving with --user changes defaults for all future plain meetings across repositories. "
                            "Saving with --repo changes defaults for all future plain meetings in this repository."
                        )
                        if resolved["recipe"]:
                            override_label = ", ".join(setup_recipe_overrides) or "none"
                            persistence_note = (
                                f"Recipe '{resolved['recipe']}' overrides ({override_label}) apply to this meeting only. "
                                f"{persistence_note} Save recipe-sourced values only when the user explicitly asks to "
                                "change future defaults."
                            )
                        if args.as_json:
                            settings = {}
                            for key in SETUP_CONFIG_KEYS:
                                option = SCHEMA_BY_KEY[key]
                                item: dict[str, Any] = {
                                    "value": resolved["values"][key],
                                    "source": resolved["sources"][key],
                                    "recommended": option.default,
                                    "description": option.description,
                                }
                                if option.choices is not None:
                                    item["choices"] = list(option.choices)
                                if option.min_value is not None:
                                    item["min"] = option.min_value
                                if option.max_value is not None:
                                    item["max"] = option.max_value
                                settings[key] = item
                            preview = {
                                "first_run": first_run,
                                "first_global_run": first_global_run,
                                "recipe": resolved["recipe"],
                                "recipe_overrides": setup_recipe_overrides,
                                "durable_setup_keys": list(DURABLE_SETUP_KEYS),
                                "persistence_note": persistence_note,
                                "state_dir": resolved["state_dir"],
                                "files": resolved["files"],
                                "settings": settings,
                                "base_settings": {
                                    key: {
                                        "value": resolved["base_values"][key],
                                        "source": resolved["base_sources"][key],
                                    }
                                    for key in SETUP_CONFIG_KEYS
                                },
                                "repo_skipped": resolved["repo_skipped"],
                            }
                            _print_json(redact_secrets_deep(preview))
                        else:
                            if first_global_run:
                                print("No user config is saved.")
                            print("First meeting for this project." if first_run else "This project has saved meetings.")
                            print(format_effective_config_table(resolved, show_sources=True, keys=SETUP_CONFIG_KEYS))
                            if resolved["recipe"] and setup_recipe_overrides:
                                override_pairs = ", ".join(
                                    f"{key}={resolved['values'][key]}" for key in setup_recipe_overrides
                                )
                                base_pairs = ", ".join(
                                    f"{key}={resolved['base_values'][key]} [{resolved['base_sources'][key]}]"
                                    for key in setup_recipe_overrides
                                )
                                print(
                                    f"Recipe '{resolved['recipe']}' overrides apply to this meeting only ({override_pairs})."
                                )
                                print(f"Inherited defaults for future plain meetings: {base_pairs}.")
                            print(
                                "Warning: Saving settings to .roundtable.toml applies to all future plain meetings "
                                "in this repository."
                            )
                            print("Saving settings with --user changes defaults across repositories.")
                            if not resolved["state_dir"]["writable"]:
                                print(
                                    f"Warning: State directory {resolved['state_dir']['path']} is not writable "
                                    f"({resolved['state_dir']['error']})."
                                )
                            print("See all settings with config show --effective --sources.")
                    elif args.as_json:
                        _print_json(redact_secrets_deep(resolved))
                    else:
                        print(format_effective_config_table(resolved, show_sources=args.sources))
                    return 0
                user_vals = load_config_file(get_user_config_path(), is_repo_config=False)
                repo_vals = (
                    load_config_file(
                        repo_path,
                        is_repo_config=True,
                        trust_repo_config=args.trust_repo_config,
                    )
                    if repo_path is not None
                    else {}
                )
                raw_payload = {
                    "user": redact_secrets_deep(user_vals),
                    "repo": redact_secrets_deep(repo_vals),
                }
                if args.as_json:
                    _print_json(raw_payload)
                else:
                    lines: list[str] = []
                    for label, vals in (("user", user_vals), ("repo", repo_vals)):
                        if label == "repo" and repo_path is None:
                            continue
                        lines.append(f"# {label} explicit overrides")
                        if not vals:
                            lines.append("(none)")
                        else:
                            for k, v in sorted(vals.items()):
                                lines.append(f"{k} = {redact_secrets(format_toml_value(v))}")
                    print("\n".join(lines))
                return 0

            if args.config_cmd == "get":
                canonical_key = resolve_config_key(args.key)
                if canonical_key not in SCHEMA_BY_KEY:
                    raise ValueError(f"Unknown configuration key: {args.key!r}")
                repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo else None
                resolved = resolve_effective_config(
                    repo_root=repo_root,
                    trust_repo_config=args.trust_repo_config,
                    use_repo_config=bool(repo_root) and not args.no_repo_config,
                )
                if canonical_key == "storage.state_dir":
                    val = resolved["resolved_state_dir"] if args.effective else resolved["values"][canonical_key]
                    src = resolved["sources"][canonical_key]
                elif canonical_key.startswith("limits."):
                    lim_name = canonical_key.split(".", 1)[1]
                    val = resolved["effective_limits"][lim_name] if args.effective else resolved["values"][canonical_key]
                    src = resolved["limit_sources"][lim_name] if args.effective else resolved["sources"][canonical_key]
                else:
                    val = resolved["values"][canonical_key]
                    src = resolved["sources"][canonical_key]
                safe_val = redact_secrets_deep(val)
                if args.as_json:
                    _print_json({"key": canonical_key, "value": safe_val, "source": src})
                else:
                    print("" if safe_val is None else (safe_val if isinstance(safe_val, str) else format_toml_value(safe_val)))
                return 0

            if args.config_cmd == "set":
                repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo is not None else None
                _print_json(
                    set_config_value(
                        key=args.key,
                        raw_value=args.value,
                        repo_root=repo_root,
                        is_repo_config=(args.repo is not None),
                    )
                )
                return 0

            if args.config_cmd == "unset":
                repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo is not None else None
                _print_json(
                    unset_config_value(
                        key=args.key,
                        repo_root=repo_root,
                        is_repo_config=(args.repo is not None),
                    )
                )
                return 0

            if args.config_cmd == "validate":
                repo_root = str(Path(args.repo).expanduser().resolve()) if args.repo else None
                res = validate_config_files(
                    repo_root=repo_root,
                    file_path=args.file_path,
                    trust_repo_config=args.trust_repo_config,
                )
                if args.as_json:
                    _print_json(res)
                else:
                    if res["ok"]:
                        print("Configuration valid.")
                    else:
                        for err in res["errors"]:
                            print(err, file=sys.stderr)
                return 0 if res["ok"] else 1

        if args.cmd == "capabilities":
            payload = {
                "runtime_version": RUNTIME_VERSION,
                "cli_api": CLI_API_VERSION,
                "state_schema": {
                    "min": MIN_STATE_SCHEMA_VERSION,
                    "max": MAX_STATE_SCHEMA_VERSION,
                },
                "speech_act_schema": SPEECH_ACT_SCHEMA_VERSION,
                "features": [
                    "sequential-blind-rounds",
                    "parallel-discussion-rounds",
                    "session-preapproval",
                    "thin-skill",
                    "immutable-zipapp",
                    "capabilities-v1",
                    "runtime-driven-step",
                    "state-schema-gate",
                    "self-verify",
                    "self-rollback",
                    "recipes-tier1",
                    "agy-subcli-parity",
                    "per-cli-environment",
                    "host-moderator-separation",
                    "multi-reviewer-atomic",
                ],
                "runtime_path": str(get_runtime_path()),
                "is_zipapp": is_zipapp_runtime(),
                "launcher_default": str(launcher_path_for(default_bin_dir())),
                "python_version": f"{sys.version_info[0]}.{sys.version_info[1]}.{sys.version_info[2]}",
            }
            if args.as_json:
                _print_json(payload)
            else:
                print(
                    f"roundtable {payload['runtime_version']} (cli_api={payload['cli_api']}, "
                    f"state_schema={MIN_STATE_SCHEMA_VERSION}..{MAX_STATE_SCHEMA_VERSION}, "
                    f"python={payload['python_version']})"
                )
            return 0

        if args.cmd == "verify":
            if args.participants is not None and not args.host_access:
                raise ValueError("--participants requires --host-access")
            host_res = None
            if args.host_access:
                from .preflight import verify_host_access

                selected = None
                if args.participants is not None:
                    selected = [p.strip() for p in args.participants.split(",") if p.strip()]
                host_res = verify_host_access(args.repo, selected)
                if not args.verify_self:
                    if args.as_json:
                        _print_json(host_res)
                    else:
                        _print_host_access(host_res)
                    return 0 if host_res["ok"] else 1
            bin_dir = Path(args.bin_dir).expanduser() if args.bin_dir else None
            res = verify_self(bin_dir=bin_dir, repo_root=args.repo)
            if host_res is not None:
                combined = {"ok": bool(res["ok"] and host_res["ok"]), "self": res, "host_access": host_res}
                if args.as_json:
                    _print_json(combined)
                else:
                    _print_host_access(host_res)
                    for warn in res["warnings"]:
                        print(f"  [WARN] {warn}", file=sys.stderr)
                    for err in res["errors"]:
                        print(f"  [FAIL] {err}", file=sys.stderr)
                    print("Self-verification passed." if res["ok"] else "Self-verification failed.")
                return 0 if combined["ok"] else 1
            if args.as_json:
                _print_json(res)
            else:
                print(f"Runtime version : {res['runtime_version']} (cli_api={res['cli_api']})")
                print(f"Runtime path    : {res['runtime_path']} ({'zipapp' if res['is_zipapp'] else 'source'})")
                print(f"Python          : {res['python_executable']} ({res['python_version']})")
                if res["manifest"]["present"]:
                    print(f"Manifest        : {res['manifest']['verified_files']} files verified")
                for warn in res["warnings"]:
                    print(f"  [WARN] {warn}", file=sys.stderr)
                for err in res["errors"]:
                    print(f"  [FAIL] {err}", file=sys.stderr)
                if res["ok"]:
                    print("Self-verification passed.")
            return 0 if res["ok"] else 1

        if args.cmd == "install":
            res = run_sync_or_install(
                skill_source=Path(args.source).expanduser() if args.source else None,
                bin_dir=Path(args.bin_dir).expanduser() if args.bin_dir else None,
                python_path=args.python_path,
                expected_sha256=args.expected_sha256,
                sha256_file=Path(args.sha256_file).expanduser() if args.sha256_file else None,
                force=args.force,
                check=args.check,
                skill_only=args.skill_only,
                prune=args.prune,
            )
            if args.as_json:
                _print_json(res)
            else:
                for warn in res.get("warnings") or []:
                    print(f"Warning: {warn}", file=sys.stderr)
                if res.get("check"):
                    for p in res.get("in_sync") or []:
                        print(f"Skill in sync: {p}")
                    for p in res.get("drifted") or []:
                        print(f"Skill drift: {p}", file=sys.stderr)
                else:
                    rt = res.get("runtime")
                    if rt:
                        print(f"Installed runtime {rt['version']} -> {rt['launcher']} (archive: {rt['archive']})")
                    for p in res.get("synced_skills") or []:
                        print(f"Synced thin skill -> {p}")
            return 0 if res.get("ok") else 1

        if args.cmd == "self":
            bin_dir = Path(args.bin_dir).expanduser() if args.bin_dir else None
            if args.self_cmd == "status":
                res = runtime_status(bin_dir=bin_dir)
                if args.as_json:
                    _print_json(res)
                else:
                    print(f"Launcher : {res['launcher']} ({'present' if res['launcher_exists'] else 'missing'})")
                    print(f"Current  : {res['current']} (version={res['version']})")
                    print(f"Previous : {res['previous']}")
                    print(f"Retained : {', '.join(res['installed_archives']) or '(none)'}")
                return 0
            if args.self_cmd == "rollback":
                res = rollback_runtime(bin_dir=bin_dir)
                if args.as_json:
                    _print_json(res)
                else:
                    print(f"Rolled back {res['rolled_back_from']} -> {res['current']} ({res['launcher']})")
                return 0

    except Exception as exc:
        print(json.dumps({"ok": False, "error": str(exc)}, ensure_ascii=False), file=sys.stderr)
        return 1

    return 1


if __name__ == "__main__":
    raise SystemExit(main())
