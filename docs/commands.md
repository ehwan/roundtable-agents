# Command Reference

Every wrapper script lives under `roundtable/scripts/` (or `./scripts/` inside an installed skill directory), except `scripts/dev_sync.sh` which is development-only in this repository.

Runtime transcript summaries and formatted status lines follow the session's active language behavior. The examples below show realistic CLI inputs and outputs matching the actual command parsers.

## Profiles & Budgets

| Profile | Total Calls | Discussion Calls | Moderator Checks | Revisions | No-Progress Limit | Active Time | Per-Call Timeout | Prompt Cap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fast` | 18 | 8 | 6 | 2 | 2 | 15 min | 3 min | 24 KiB |
| `balanced` (default) | 36 | 18 | 10 | 3 | 3 | 45 min | 8 min | 32 KiB |
| `deep` | 54 | 28 | 15 | 4 | 3 | 75 min | 10 min | 32 KiB |

Warnings emit once at 80% of each numeric budget. Optional per-sub-CLI token caps (`--token-budget claude:50000:strict` or `[token_budgets.*]`) block the next call once reported usage reaches the cap; host conversation tokens are reported as unmeasured.

## Workflow Recipes (`--recipe`)

Built-in Tier 1 recipes bundle common read-only workflows for `meeting.sh init --recipe <name>` and `config.sh show --recipe <name>`. Precedence is `CLI flags > --recipe > environment variables > repo .roundtable.toml > user config.toml > profile/defaults`, while preserving all repository trust and budget clamping rules.

| Recipe | Overrides | Summary |
| --- | --- | --- |
| `review` | `defaults.mode = "review"` | Standalone independent review against `HEAD` by default (includes uncommitted and untracked files in Git; pass `--base <ref>` for a branch diff). |
| `plan` | `defaults.mode = "plan"` | Read-only design and architecture alignment ending in a `DECISION` with proposed `allowed_paths`. |
| `brainstorm` | `defaults.mode = "discuss"`, `defaults.profile = "fast"` | Fast read-only discussion reusing the `fast` 8-call discussion cap for exploring options and trade-offs. |

### Recipe closing guidance

During the `discuss` phase of a recipe meeting, `meeting.sh step` adds a read-only `closing_recommendation` object (otherwise `null`). It never changes the session; the host decides whether to run the suggested commands.

| `stage` | Trigger | `should_close` |
| --- | --- | --- |
| `deferred` | A trigger below fired, but an unresolved `BLOCK`, an unanswered targeted `QUESTION`, or an in-flight call remains, or the session changed while it was being read (step again). `deferred_reason`, `unresolved_blocks`, and `unresolved_questions` list what to settle first. | `false` |
| `ready_to_close` | All active participants signalled `AGREE`/`PASS`/`CONSENSUS` since the last substantive entry, the stall limit was reached, or a discussion/call/time budget is exhausted. | `true` |
| `wrap_up_soon` | Any discussion/call/time budget reached 80%. | `false` |

Priority is `deferred > ready_to_close > wrap_up_soon`. A `QUESTION` counts as answered only when its addressee records an entry after the question whose `reply_to` is the question's `#seq`. Entries recorded before the question and a `PASS` without `reply_to` do not answer it. A question addressed to the user is answered only by a later `USER_INPUT`, so a user `PASS` leaves it open. Record the answer with `meeting.sh record <ID> --speaker user --role user --type USER_INPUT --reply-to <QUESTION_SEQ> ...`. Clear a `BLOCK` with `meeting.sh unblock`.

The object also carries `template_sections` (the closing summary or decision outline), `suggested_closing_commands`, and `handoff_hint`:

| Recipe | `template_sections` | Closing commands |
| --- | --- | --- |
| `brainstorm` | `options`, `trade_offs`, `priorities`, `validation_questions` | `meeting.sh summary`, then `meeting.sh phase <ID> complete` |
| `plan` | `chosen_option`, `rationale`, `scope`, `allowed_paths`, `acceptance_criteria` | `meeting.sh decide` with `--by`, `--decision-id`, `--chosen`, `--rationale`, `--scope`, `--allowed-path`, `--criteria`, then `meeting.sh phase <ID> complete` |
| `review` | `verdict`, `snapshot_id`, `findings`, `unverified_scope` | Metadata only. No closing recommendation is produced, even when `--mode discuss` overrides the recipe mode. Review sessions close through `record-review` outside the `discuss` phase. |

If `--mode full` overrides the recipe mode, the commands follow the full workflow instead: `decide` with `--implementer`/`--reviewer`, then `phase <ID> implement --user-approved`. Follow `handoff_hint` to carry the result into the next meeting.

---

## 1. Environment & Installation Wrappers

### `verify_env.sh`

Check local tools, CLI capability flags, state directory validity, write access, auth status, and optional live `--smoke` checks for sub-CLIs. The check exits early if `python3` on `PATH` is missing or cannot run Python 3.10 or later.

Including AGY under a Codex or Claude host returns `AGY_SUBCLI_NOT_SUPPORTED` before probing any CLI. Start an interactive AGY host to include AGY, or select `codex,claude`. [Provider policy rules](../roundtable/rules/authentication.md#provider-policy-sources)

```bash
./scripts/verify_env.sh --host agy --participants agy,codex,claude --repo /path/to/repo
./scripts/verify_env.sh --host codex --no-auth
./scripts/verify_env.sh --host agy --smoke
```

Sample output:

```text
=== Roundtable Environment Check ===
Skill directory : /path/to/roundtable
State directory : /home/user/.local/state/roundtable
User config     : /home/user/.config/roundtable/config.toml
Host / participants: agy / agy codex claude
Kernel          : Linux 6.12.15 x86_64

--- Required Tools ---
  [OK]   agy        -> /home/user/.local/bin/agy
  [OK]   codex      -> /home/user/.local/bin/codex
  [OK]   claude     -> /home/user/.local/bin/claude
...
--- Auth Status (Non-Secret) ---
  [OK]   codex login status: logged in
  [OK]   claude auth status: logged in
```

#### Real-host smoke checklist

`verify_env.sh --smoke` sends one schema-checked call to each sub-CLI in a temporary Git repository. Before relying on a new host, sandbox, or CLI version, also run this checklist on a disposable meeting in the real host:

1. **Environment**: `./scripts/verify_env.sh --host <HOST> --participants <LIST> --repo <REPO> --smoke` reports `[OK]` for every tool, auth check, and smoke call.
2. **First call**: `init` a throwaway `brainstorm` meeting and run `meeting.sh step <ID>` without `--execute`. If `next_turn` names the host (common when AGY hosts), `step --execute` returns `executed: false`. Record the host turn with the `suggested_command` (`record ... --count-call`) first, then step again. Once a sub-CLI is next, run `meeting.sh step <ID> --execute` and confirm `executed: true`, `invocation.ok: true`, and that `status.sh <ID>` shows the recorded statement.
3. **Resume**: Keep alternating between host turns (recorded from `suggested_command`) and `step --execute` until the same sub-CLI speaks again. Confirm the second call resumes that participant's native CLI session instead of starting a new one, and that no `SESSION_NOT_FOUND` or `needs_recovery` is reported.
4. **Launch failure**: Wait until `next_turn` names the sub-CLI under test, then point it at a missing binary (for example `ROUNDTABLE_CODEX_BIN=/nonexistent` when Codex is next) and run `step --execute`. Confirm exit 2, `invocation.error_type: CLI_UNAVAILABLE`, a `remediation_hint`, and unchanged call counters. Restore the binary, run `meeting.sh resume <ID>`, and step again. Confirm the turn is recorded exactly once.
5. **Interrupted call**: Use a fresh disposable meeting or make sure the current meeting has enough calls left for both checks and any intervening turns.
   - **Clean interrupt**: Press Ctrl-C once during a running `step --execute`. The engine handles the interrupt itself. Confirm `status.sh <ID>` shows no current call and the next `step` suggests the normal next action, not `recover`.
   - **Stale call**: Terminate both the host command and the child CLI abruptly (for example `kill -9` both PIDs, or close the terminal) so the `active_call` record is left behind. Confirm `step` reports `executed: false` and suggests `meeting.sh recover <ID>` only after both the child `pid` and the `host_pid` are gone. Before that, it suggests `status.sh <ID>`. Run `recover` and confirm `active_call` is cleared without a duplicate transcript entry.
6. **Cleanup**: `meeting.sh phase <ID> complete` (or `delete <ID> --user-approved`) the throwaway meeting.

### `sync_skill.sh`

Install or update the local `roundtable/` package for AGY, Codex, and Claude Code. Use `global` for the three home directories or `local [REPO_ROOT]` for the two project directories. With no arguments, the installer uses the current directory as the project.

`--check` reports whether each copy matches the source and exits with status 1 if any copy is missing or differs. Replacing a copy requires inactive sessions or `--force`.

```bash
./roundtable/scripts/sync_skill.sh global
./roundtable/scripts/sync_skill.sh local /path/to/repo
./roundtable/scripts/sync_skill.sh --check local /path/to/repo
./roundtable/scripts/sync_skill.sh --force local /path/to/repo
```

Pass a directory path as `TARGET_DIR` to copy the package to a custom location.

Sample output:

```text
Synced /path/to/roundtable-agents/roundtable -> /path/to/repo/.agents/skills/roundtable
Synced /path/to/roundtable-agents/roundtable -> /path/to/repo/.claude/skills/roundtable
```

### `scripts/dev_sync.sh` (Repository Development Only)

Check or refresh the local `.agents/skills/roundtable` and `.claude/skills/roundtable` mirrors inside this repository.

```bash
./scripts/dev_sync.sh --check
./scripts/dev_sync.sh
```

Sample output:

```text
Synced /path/to/roundtable-agents/roundtable -> /path/to/roundtable-agents/.agents/skills/roundtable
Synced /path/to/roundtable-agents/roundtable -> /path/to/roundtable-agents/.claude/skills/roundtable
Open a new session in your host, or run /skills reload in AGY.
```

---

## 2. Configuration Commands (`config.sh` / `meeting.sh config`)

`./scripts/config.sh <subcommand>` and `./scripts/meeting.sh config <subcommand>` invoke the exact same parser. Both are refused when `ROUNDTABLE_SUBCLI=1`.

### Project-local state (default in Git repositories)

Inside a Git repository, Roundtable defaults to `<repo>/.roundtable-tmp` for live session state, locks, and managed worktrees when neither `ROUNDTABLE_STATE_DIR` nor user `storage.state_dir` is set. Outside Git, state falls back to `$XDG_STATE_HOME/roundtable` or `~/.local/state/roundtable`.

To override back to global/external storage, configure `storage.state_dir` in `~/.config/roundtable/config.toml` or export `ROUNDTABLE_STATE_DIR`:

```bash
./scripts/config.sh set storage.state_dir ~/.local/state/roundtable
# Or per-shell:
export ROUNDTABLE_STATE_DIR="$HOME/.local/state/roundtable"
```

Roundtable creates `<repo>/.roundtable-tmp` with private permissions (`0700`) and its own `.gitignore` (`*`) on meeting initialization. Git and Roundtable snapshots ignore the directory and any nested worktrees. Setup previews leave the filesystem untouched and report `state_dir.writable` in `--setup --json`. Git worktree creation and removal still need access to Git metadata.

Project-local state supports discussion, planning, review, and full meetings with worktree isolation. Full meetings with `inplace` isolation require an external state directory. Git cleanup with `git clean -x` can remove ignored state.

### `config init`

Create a commented TOML template at `~/.config/roundtable/config.toml` (or `<repo>/.roundtable.toml` with `--repo`). Untouched files contribute zero overrides.

```bash
./scripts/config.sh init
./scripts/meeting.sh config init --repo /path/to/repo --force
```

Sample output:

```json
{
  "created": true,
  "scope": "user",
  "path": "/home/user/.config/roundtable/config.toml"
}
```

### `config path`

Print resolved user and optional repository config file paths.

```bash
./scripts/config.sh path --repo /path/to/repo
./scripts/config.sh path --repo /path/to/repo --json
```

Sample output:

```text
user: /home/user/.config/roundtable/config.toml (exists)
repo: /path/to/repo/.roundtable.toml (missing)
```

### `config show`

Show explicit overrides or the full resolved effective configuration with source labels (`default`, `profile`, `user`, `repo`, `env`, `recipe`, `flag`).

Use `--setup` for a read-only preview of profile, mode, language, and isolation. It defaults to the current project's root and prints sources for the displayed settings. Pass `--recipe review|plan|brainstorm` to preview the exact settings resolved for that recipe. When a recipe is active, text output flags the recipe overrides as this-meeting-only alongside the inherited defaults for future plain meetings, and every `--setup` text preview prints a warning that saving to `.roundtable.toml` applies to all future plain meetings in the repository. With `--json`, the response includes `recipe`, `recipe_overrides` (setup keys overridden by the recipe), `durable_setup_keys` (`["defaults.profile", "defaults.language"]`), `persistence_note`, `settings` (effective values for this meeting with choices), `base_settings` (recipe-free inherited defaults for future plain meetings), `state_dir` (`path`, `source`, `project_local`, `writable`, `error`), and a `first_run` boolean based on the absence of saved meeting metadata for the project under the active state root. The preview uses the same repo config trust rules as `meeting.sh init`. Pass `--no-repo-config` to skip the repo layer; `--trust-repo-config` opts into allowed trusted overrides.

```bash
./scripts/config.sh show --effective --sources --repo /path/to/repo
./scripts/config.sh show --effective --json
./scripts/config.sh show --setup --repo /path/to/repo
./scripts/config.sh show --setup --repo /path/to/repo --recipe brainstorm --json
./scripts/config.sh show --setup --repo /path/to/repo --no-repo-config --json
```

Sample output:

```text
User config : /home/user/.config/roundtable/config.toml (loaded)
Repo config : /path/to/repo/.roundtable.toml (loaded)
State dir   : /home/user/.local/state/roundtable

defaults.profile                   = "balanced"                   [user]
defaults.language                  = "en"                         [repo]
models.codex                       = "gpt-5.4"                    [user]
effort.codex                       = "medium"                     [user]
effort.claude                      = "high"                       [user]
```

### `config get`

Read one configuration key by dotted name. Pass `--no-repo-config` to resolve it without the repo layer.

```bash
./scripts/config.sh get models.codex
./scripts/config.sh get limits.max_total_calls --effective --json
```

Sample output:

```json
{
  "key": "limits.max_total_calls",
  "value": 36,
  "source": "profile"
}
```

### `config set`

Validate and update one key in place while preserving all comments and formatting. Writing to `<repo>/.roundtable.toml` via `--repo` sets defaults for **all future plain meetings** in that repository (not just the current session). Recipes (`review`, `plan`, `brainstorm`) are invocation-only and are never stored as config keys; during first-meeting setup, only persist `defaults.mode` or `defaults.isolation` when explicitly requested for future plain meetings.

```bash
./scripts/config.sh set models.codex gpt-5.4
./scripts/config.sh set effort.claude high
./scripts/config.sh set defaults.language en --repo /path/to/repo
```

Sample output:

```json
{
  "updated": true,
  "scope": "user",
  "path": "/home/user/.config/roundtable/config.toml",
  "key": "effort.claude",
  "value": "high"
}
```

### `config unset`

Comment out an active key in place without deleting surrounding documentation comments.

```bash
./scripts/config.sh unset models.codex
./scripts/meeting.sh config unset defaults.language --repo /path/to/repo
```

Sample output:

```json
{
  "unset": true,
  "scope": "user",
  "path": "/home/user/.config/roundtable/config.toml",
  "key": "models.codex"
}
```

### `config validate`

Validate user/repo config files or an explicit `--file`. Exits non-zero with `KEY: reason` errors on failure.

```bash
./scripts/config.sh validate --repo /path/to/repo
./scripts/config.sh validate --file /path/to/custom.toml --json
```

Sample output:

```text
Configuration valid.
```

---

## 3. Session Lifecycle (`meeting.sh`)

### `meeting.sh init`

Start a new isolated roundtable session with fresh native CLI session IDs.

```bash
./scripts/meeting.sh init \
  --repo /path/to/repo \
  --title "Add rate limiter" \
  --agenda "Design and implement token-bucket middleware" \
  --scope "src/middleware/" \
  --acceptance "Unit tests pass" \
  --mode full --profile balanced --isolation worktree \
  --host agy --participants agy,codex,claude \
  --model codex:gpt-5.4 --effort codex:medium --effort claude:high
```

Select a workflow with `--recipe review|plan|brainstorm` or `--mode full|discuss|plan|review`. Set `--profile fast|balanced|deep`, `--isolation worktree|inplace`, and `--language auto|ko|en` to override the inherited settings. Use `--moderator <PARTICIPANT>` to override the host as moderator. For review-only sessions, set `--reviewer <PARTICIPANT>` and optionally choose `--base HEAD|<REF>|dirty`.

Use `--host-conversation <ID>` at init or resume to bind the host conversation. Other init options include `--model <CLI>:<MODEL>`, `--effort <CLI>:<LEVEL>`, `--excerpt`, `--excerpt-file`, `--id`, `--max-*`, `--token-budget <cli:max[:strict]>`, `--trust-repo-config`, and `--no-repo-config`. See the configuration commands above for persistent defaults.

Sample output:

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "state_dir": "/home/user/.local/state/roundtable/sessions/RT-20261130-101012-a8c4",
  "repo_root": "/path/to/repo",
  "host": "agy",
  "configured_participants": ["agy", "codex", "claude"],
  "moderator": "agy",
  "mode": "full",
  "isolation": "worktree",
  "profile": "balanced",
  "recipe": null,
  "language": "auto",
  "participant_models": {"codex": "gpt-5.4"},
  "participant_efforts": {"codex": "medium", "claude": "high"},
  "baseline_snapshot_id": "28fbe63465132128",
  "phase": "discuss",
  "status": "active",
  "repo_config_applied": [],
  "repo_config_skipped": []
}
```

### `meeting.sh list`

List saved sessions using metadata only (never reads transcript bodies).

```bash
./scripts/meeting.sh list
```

Sample output:

```json
{
  "sessions": [
    {
      "id": "RT-20261130-101012-a8c4",
      "title": "Add rate limiter",
      "repo_root": "/path/to/repo",
      "mode": "full",
      "phase": "discuss",
      "status": "active"
    }
  ]
}
```

### `meeting.sh pause` & `meeting.sh resume`

Pause a session (stopping its active runtime clock) or resume a paused session with the same host.

```bash
./scripts/meeting.sh pause RT-20261130-101012-a8c4 --reason "Waiting for user input"
./scripts/meeting.sh resume RT-20261130-101012-a8c4 --host agy --host-conversation "<CONV_ID>"
```

Sample output (`pause`, excerpt):

```json
{
  "old_phase": "discuss",
  "new_phase": "paused",
  "status": "paused",
  "writer": null
}
```

Sample output (`resume`, excerpt):

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "host": "agy",
  "configured_participants": ["agy", "codex", "claude"],
  "phase": "discuss",
  "status": "active",
  "last_seq": 6
}
```

### `meeting.sh delete`

Permanently delete one session directory (requires `--user-approved`).

```bash
./scripts/meeting.sh delete RT-20261130-101012-a8c4 --user-approved
```

Sample output:

```json
{
  "deleted": "RT-20261130-101012-a8c4",
  "note": "Local roundtable session deleted; CLI-native histories untouched."
}
```

---

## 4. Discussion, Moderation & Sub-CLI Invocation

### `meeting.sh knowledge`

Append a verified repository fact to session-local `knowledge.md` (delivered automatically as `knowledge_delta` on subsequent sub-CLI calls).

```bash
./scripts/meeting.sh knowledge RT-20261130-101012-a8c4 \
  --add "Router entry point: src/app.py:L10-L45" --source agy
```

Sample output:

```json
{
  "knowledge_path": "/home/user/.local/state/roundtable/sessions/RT-20261130-101012-a8c4/knowledge.md",
  "added": [{"k_seq": 1, "source": "agy", "text": "Router entry point: src/app.py:L10-L45"}],
  "total_entries": 1
}
```

### `meeting.sh next-turn`

Compute the next speaker using the dynamic priority queue (user directives -> blocks -> interrupts -> direct questions/challenges -> tool requests -> follow-up).

```bash
./scripts/meeting.sh next-turn RT-20261130-101012-a8c4
```

Sample output:

```json
{
  "next_speaker": "claude",
  "role": "participant",
  "reason": "<queue reason>"
}
```

### `meeting.sh record`

Record a validated transcript entry from the interactive host, user, or system. Pass `--count-call` for host turns.

```bash
./scripts/meeting.sh record RT-20261130-101012-a8c4 \
  --speaker agy --role participant --type PROPOSE \
  --summary "Use token bucket in middleware" \
  --content "Place limiter in src/middleware/rate_limit.py with per-IP keys." \
  --evidence "src/app.py:L10-L45" --count-call
```

Sample output:

```json
{
  "entry": {
    "seq": 2,
    "speaker": "agy",
    "role": "participant",
    "type": "PROPOSE",
    "summary": "Use token bucket in middleware"
  },
  "warnings": []
}
```

### `invoke.sh` / `meeting.sh invoke`

Invoke a configured Codex or Claude sub-CLI with nonce framing, delta delivery, least-privilege flags, and budget enforcement. Host-only (`ROUNDTABLE_SUBCLI=1` is rejected).

```bash
./scripts/invoke.sh RT-20261130-101012-a8c4 \
  --participant codex --role participant --mode read-only \
  --task "Review #2 and propose alternatives"
# Optional single-call overrides and dry-run:
./scripts/meeting.sh invoke RT-20261130-101012-a8c4 \
  --participant claude --role reviewer --mode read-only \
  --snapshot-id 460e87d350d49a4e --model claude-sonnet-4-6 --effort high --dry-run
```

Sample output (`--dry-run`):

```json
{
  "ok": true,
  "dry_run": true,
  "participant": "claude",
  "role": "reviewer",
  "mode": "read-only",
  "model": "claude-sonnet-4-6",
  "effort": "high",
  "work_root": "/path/to/repo"
}
```

### `meeting.sh step`

Use `step --execute` for one turn of the host's discussion loop. It runs the next sub-CLI turn or suggests an action for the host. Without `--execute` it only inspects the session.

```bash
./scripts/meeting.sh step RT-20261130-101012-a8c4
./scripts/meeting.sh step RT-20261130-101012-a8c4 --execute --task "Respond to #2"
```

`executed_turn` describes the turn that step attempted. `next_turn` and `suggested_command` describe the resulting state. The host handles any `REQUEST_TOOL` and executes host actions before stepping again. In a review suggestion, replace `<VERDICT>` with `APPROVE`, `REQUEST_CHANGES`, or `REDESIGN` before running the command.

Use `--task` for a short instruction written by the host and cite transcript entries by `#seq` when referring to external or participant text. Long tasks may be truncated to make room for transcript updates. A response from an invocation reports this in `task_truncated`.

A failed invocation returns exit 2 and an `invocation.error_type` in stdout JSON. A command exception returns exit 1 and an error in stderr JSON. A paused session suggests `status.sh`. Use `status.sh <ID> --watch` from another terminal to follow a long call.

When a CLI fails before its process starts (missing binary, bad interpreter, sandbox denial), the attempt is refunded. `invocation.error_message` and `halt_reason` keep the raw error, and `invocation.remediation_hint` explains what to check. A child that started and then failed is counted and has `remediation_hint: null`.

While a call is recorded in `active_call`, `step --execute` never starts a second call and reports `executed: false`. If the call's process or owning host is still alive, `suggested_command` is `status.sh <ID>`. If the child pid is dead and its `host_pid` is missing, dead, or the current process, the call is stale and `suggested_command` is `meeting.sh recover <ID>`.

For recipe meetings in `discuss`, `closing_recommendation` reports wrap-up guidance; see [Recipe closing guidance](#recipe-closing-guidance). To check these boundaries on a real host, follow the [real-host smoke checklist](#real-host-smoke-checklist).

An inspection can include the following fields.

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "phase": "discuss",
  "status": "active",
  "suggested_command": "./scripts/invoke.sh RT-20261130-101012-a8c4 --participant claude --role participant --mode read-only",
  "executed": false,
  "executed_turn": null,
  "closing_recommendation": null
}
```

### `meeting.sh moderator-check` & `meeting.sh summary`

Evaluate discussion progress/stalls and update `summary.md` with a `#seq` watermark.

```bash
./scripts/meeting.sh moderator-check RT-20261130-101012-a8c4 \
  --by agy --made-progress true --evidence "Agreed on middleware interface (#4)"
./scripts/meeting.sh summary RT-20261130-101012-a8c4 \
  --content "Summary through #4: agreed on token-bucket middleware." --watermark-seq 4
```

Sample output (`moderator-check`, excerpt):

```json
{
  "moderator_checks": 1,
  "no_progress_streak": 0,
  "stalled": false,
  "warnings": []
}
```

Sample output (`summary`):

```json
{
  "summary_path": "/home/user/.local/state/roundtable/sessions/RT-20261130-101012-a8c4/summary.md",
  "watermark_seq": 4
}
```

### `meeting.sh unblock` & `meeting.sh decide`

Resolve an active `BLOCK` and record the moderator's `DECISION` with `implementer`, `reviewer` (`reviewer != implementer`), and `allowed_paths`.

```bash
./scripts/meeting.sh unblock RT-20261130-101012-a8c4 \
  --block-seq 3 --by agy --reason "Added memory cap to design (#4)"

./scripts/meeting.sh decide RT-20261130-101012-a8c4 \
  --by agy --decision-id D-1 \
  --chosen "Token-bucket middleware with bounded LRU map" \
  --rationale "Prevents unbounded memory growth while meeting latency target" \
  --scope "src/middleware/, tests/" \
  --implementer codex --reviewer claude \
  --allowed-path "src/middleware/" --allowed-path "tests/" \
  --risk "Burst traffic may need tuning" --criteria "Unit tests pass"
```

Sample output (`unblock`, excerpt):

```json
{
  "unblocked": {
    "seq": 3,
    "resolved": true,
    "resolved_by": "agy"
  }
}
```

Sample output (`decide`, excerpt):

```json
{
  "decision": {
    "decision_id": "D-1",
    "implementer": "codex",
    "reviewer": "claude",
    "allowed_paths": ["src/middleware/", "tests/"],
    "recorded_seq": 6
  }
}
```

---

## 5. Implementation, Testing, Independent Review & Worktree Apply

### `meeting.sh phase`

Transition between `discuss`, `decide`, `implement`, `review`, `complete`, `paused`, and `aborted` with full safety guards.

```bash
./scripts/meeting.sh phase RT-20261130-101012-a8c4 implement --user-approved
./scripts/meeting.sh phase RT-20261130-101012-a8c4 review
./scripts/meeting.sh phase RT-20261130-101012-a8c4 complete
```

Sample output (`implement`):

```json
{
  "old_phase": "discuss",
  "new_phase": "implement",
  "status": "active",
  "writer": "codex",
  "work_root": "/home/user/.local/state/roundtable/sessions/RT-20261130-101012-a8c4/worktree"
}
```

### `meeting.sh snapshot`

Capture or verify a Git snapshot and meeting-only diff (`baseline`, `pre_impl`, `post_impl`, `review_target`, `check`). Host implementers call `--kind post_impl` after editing files.

```bash
./scripts/meeting.sh snapshot RT-20261130-101012-a8c4 --kind post_impl
```

Sample output:

```json
{
  "kind": "post_impl",
  "work_root": "/path/to/repo",
  "snapshot": {
    "snapshot_id": "460e87d350d49a4e",
    "branch": "main"
  }
}
```

### `meeting.sh run-test` & `meeting.sh record-test`

`run-test` executes the test command directly on the host (no shell by default; pass `--shell` only when needed), checks for tree mutation, and binds observed `exit_code=0` to the exact `snapshot_id` (required for `full`-mode completion).

```bash
./scripts/meeting.sh run-test RT-20261130-101012-a8c4 \
  --command "python3 -B -m unittest discover -s tests -v"
```

Sample output (`run-test`, excerpt):

```json
{
  "test": {
    "command": "python3 -B -m unittest discover -s tests -v",
    "observed": true,
    "exit_code": 0,
    "mutated_tree": false,
    "status": "pass",
    "snapshot_id": "460e87d350d49a4e"
  }
}
```

In a separate non-`full` or manual verification session (for example, `RT-20261130-110500-plan`), `record-test` records an unobserved attestation. Do not run `record-test` after a passing `run-test` on a `full`-mode session, because it replaces `last_test` with `observed: false` and blocks `full`-mode completion.

```bash
./scripts/meeting.sh record-test RT-20261130-110500-plan \
  --command "manual check" --status pass --output "Verified locally"
```

Sample output (`record-test`, excerpt):

```json
{
  "test": {
    "command": "manual check",
    "observed": false,
    "status": "pass",
    "snapshot_id": "460e87d350d49a4e"
  }
}
```

### `meeting.sh record-review`

For the session above where `claude` is the designated reviewer, run the independent reviewer via `invoke.sh`:

```bash
./scripts/invoke.sh RT-20261130-101012-a8c4 \
  --participant claude --role reviewer --mode read-only \
  --snapshot-id 460e87d350d49a4e --task "Review snapshot 460e87d350d49a4e"
```

When the interactive host (`agy`, `codex`, or `claude`) is the designated reviewer in a session (for example, `RT-20261130-110000-host` where `implementer=codex` and `reviewer=agy`), record its verdict directly with `record-review`:

```bash
./scripts/meeting.sh record-review RT-20261130-110000-host \
  --reviewer agy --verdict APPROVE --snapshot-id 460e87d350d49a4e \
  --severity none --summary "All acceptance criteria met" \
  --content "Verified diff, scope, and observed test results."
```

Sample output (`record-review`, excerpt):

```json
{
  "entry": {
    "type": "REVIEW_VERDICT",
    "review": {
      "verdict": "APPROVE",
      "snapshot_id": "460e87d350d49a4e",
      "severity": "none"
    }
  },
  "review": {
    "reviewer": "agy",
    "verdict": "APPROVE",
    "approved_snapshot_id": "460e87d350d49a4e"
  }
}
```

### `meeting.sh apply-worktree` & `meeting.sh cleanup-worktree`

Apply approved isolated worktree changes onto the original repository via lossless temporary-index patch export (requires `phase complete` and explicit `--user-approved`):

```bash
./scripts/meeting.sh apply-worktree RT-20261130-101012-a8c4 --user-approved --cleanup
```

Sample output (`apply-worktree`, excerpt):

```json
{
  "applied": true,
  "repo_root": "/path/to/repo",
  "approved_snapshot_id": "460e87d350d49a4e",
  "touched_paths": ["src/middleware/rate_limit.py", "tests/test_rate_limit.py"],
  "empty_patch": false
}
```

For a separate aborted or unapplied worktree session (for example, `RT-20261130-111000-aborted` after leaving `implement`), remove the isolated worktree without applying its changes:

```bash
./scripts/meeting.sh cleanup-worktree RT-20261130-111000-aborted --user-approved --force-discard
```

Sample output (`cleanup-worktree`, excerpt):

```json
{
  "cleanup": {
    "removed": true,
    "removed_via_git": true,
    "worktree_path": "/home/user/.local/state/roundtable/sessions/RT-20261130-111000-aborted/worktree"
  }
}
```

---

## 6. Monitoring, Viewing & Export (`status.sh`, `view.sh`, `meeting.sh`)

### `status.sh` / `meeting.sh status`

Pure read-only status, live sub-CLI activity, budgets, and token usage. Safe to run from another terminal while a call is in flight.

```bash
./scripts/status.sh --repo /path/to/repo --watch
./scripts/status.sh RT-20261130-101012-a8c4 --json
```

Sample output (`--json` excerpt):

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "host": "agy",
  "phase": "review",
  "status": "active",
  "profile": "balanced",
  "isolation": "worktree",
  "participant_models": {"codex": "gpt-5.4"},
  "participant_efforts": {"codex": "medium", "claude": "high"}
}
```

### `view.sh` / `meeting.sh view`

Read-only viewer for repository session lists, transcripts, summaries, decisions, and reviews.

```bash
./scripts/view.sh --repo /path/to/repo --list
./scripts/view.sh RT-20261130-101012-a8c4 --transcript --tail 5
./scripts/view.sh RT-20261130-101012-a8c4 --summary
./scripts/view.sh RT-20261130-101012-a8c4 --decision
./scripts/view.sh RT-20261130-101012-a8c4 --review
./scripts/view.sh RT-20261130-101012-a8c4 --all --tail 10 --json
```

Sample output (`--list`):

```text
RT-20261130-101012-a8c4  active/review  Add rate limiter
```

### `meeting.sh export`

Write redacted Markdown copies (`transcript.md`, `summary.md`, `decision.md`, `review.md`) into `<repo>/.roundtable/` with a self-ignoring `*` `.gitignore`.

```bash
./scripts/meeting.sh export RT-20261130-101012-a8c4 --to-repo
./scripts/meeting.sh export RT-20261130-101012-a8c4 --to-repo --out .roundtable/archive/demo
```

Sample output:

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "out": "/path/to/repo/.roundtable/sessions/RT-20261130-101012-a8c4",
  "files": ["transcript.md", "summary.md", "decision.md", "review.md"]
}
```

---

## 7. Degrade, Limit Override & Recovery (`meeting.sh`)

### `meeting.sh degrade` & `meeting.sh restore`

Drop a failed sub-CLI into 2-way mode after reporting the exact error and getting user confirmation, or restore it once access recovers.

```bash
./scripts/meeting.sh degrade RT-20261130-101012-a8c4 \
  --drop claude --reason "QUOTA_EXCEEDED" --user-approved
./scripts/meeting.sh restore RT-20261130-101012-a8c4 \
  --participant claude --reason "Quota restored"
```

Sample output (`degrade`, excerpt):

```json
{
  "degraded": "claude",
  "active_participants": ["agy", "codex"]
}
```

Sample output (`restore`, excerpt):

```json
{
  "restored": "claude",
  "active_participants": ["agy", "codex", "claude"]
}
```

### `meeting.sh override-limit`

Adjust one numeric operational limit during a session (requires explicit `--user-approved`).

```bash
./scripts/meeting.sh override-limit RT-20261130-101012-a8c4 \
  --limit max_total_calls --value 50 \
  --reason "Complex schema migration" --user-approved
```

Sample output (`override-limit`, excerpt):

```json
{
  "override": {
    "limit": "max_total_calls",
    "old_value": 36,
    "new_value": 50,
    "reason": "Complex schema migration"
  }
}
```

### `meeting.sh recover` & `meeting.sh replace-session`

Repair a torn JSONL tail, reconcile an interrupted call or worktree apply, or cleanly replace a lost native Codex/Claude session thread.

```bash
./scripts/meeting.sh recover RT-20261130-101012-a8c4
./scripts/meeting.sh replace-session RT-20261130-101012-a8c4 \
  --participant codex --reason "native thread lost"
```

Sample output (`recover`, excerpt):

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "in_progress": false,
  "actions": [],
  "status": "active",
  "last_seq": 6
}
```

Sample output (`replace-session`, excerpt):

```json
{
  "participant": "codex",
  "old_session_id": "01a22be0-ecb6-74d2-93a4-e5e7fe114114",
  "new_generation": 2,
  "recovery_cursor": 4
}
```
