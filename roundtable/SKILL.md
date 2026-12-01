---
name: roundtable
description: >-
  Orchestrate a local multi-agent roundtable on Linux, macOS, or WSL.
  AGY, Codex CLI, or Claude Code CLI hosts two or three participants for dynamic
  discussion, moderation, single-writer implementation, and independent snapshot review.
  Use when the user invokes roundtable or asks to discuss, decide, implement, and
  independently review a repository change in an isolated meeting session.
---

# Roundtable Multi-Agent Skill

The user starts the **interactive host** in AGY, Codex CLI, or Claude Code. The host is an equal participant eligible to implement or independently review. In a two-participant meeting, either the host or the sub-CLI can implement, and the other reviews. The host runs the scripts for other configured participants.

In a Git repository, each meeting defaults to project-local state under `<REPO_ROOT>/.roundtable-tmp/sessions/<roundtable-id>/` (created with private permissions and its own `.gitignore` at meeting initialization). Outside Git, state falls back to `$XDG_STATE_HOME/roundtable` (`~/.local/state/roundtable`). Set `storage.state_dir` in `~/.config/roundtable/config.toml` or export `ROUNDTABLE_STATE_DIR` to store state in an external directory instead (required for `full` mode with `--isolation inplace`). Use worktree isolation for full meetings with project-local state, and keep the same state root for every command in a meeting.

## References (Load on Demand)

- Rules:
  - [discussion.md](./rules/discussion.md) — Dynamic turn order, speech acts, `INTERRUPT`/`BLOCK`, stall checks
  - [consensus.md](./rules/consensus.md) — Decision schema, single-writer handoff, Git diff & independent review gates
  - [authentication.md](./rules/authentication.md) — Existing CLI auth, security boundaries, prompt-injection defense, provider policies
- Role Prompts:
  - [moderator.md](./prompts/moderator.md) · [participant.md](./prompts/participant.md) · [implementer.md](./prompts/implementer.md) · [reviewer.md](./prompts/reviewer.md)
- Scripts (always invoke relative to this skill directory):
  - [meeting.sh](./scripts/meeting.sh) — Session lifecycle, state, turns, snapshots, decisions, `run-test`, `degrade`, `apply-worktree`, `step`, `config`, recovery
  - [config.sh](./scripts/config.sh) — Manage commented TOML user (`~/.config/roundtable/config.toml`) and repo (`<repo>/.roundtable.toml`) configuration
  - [invoke.sh](./scripts/invoke.sh) — Safe non-interactive Codex/Claude CLI runner with delta delivery & limits
  - [status.sh](./scripts/status.sh) — Read-only progress, usage, and live activity with `--watch`
  - [view.sh](./scripts/view.sh) — Read-only repository session list, transcripts, summaries, decisions, and reviews
  - [verify_env.sh](./scripts/verify_env.sh) — Local environment, CLI capability, auth, and `--smoke` live check
  - [sync_skill.sh](./scripts/sync_skill.sh) — Install or update the global or project-local skill from a staged copy, excluding bytecode caches

## Install and Invoke

From the Roundtable Agents checkout, install the skill for all three hosts at once. Choose an installation for your user account or for one project.

```bash
# Install for your user across projects
./roundtable/scripts/sync_skill.sh global

# Or install just for the target project
./roundtable/scripts/sync_skill.sh local /path/to/project
```

The installer uses Bash, Git, and Python 3.10+ to copy the skill locally. With no arguments, it installs into the current directory. Install and sign in to the official CLIs in your roster before running a meeting.

| Host | Home skill directory | Project skill directory | Invoke |
| --- | --- | --- | --- |
| AGY | `~/.gemini/config/skills/roundtable` | `.agents/skills/roundtable` | `/roundtable` after `/skills reload` or in a new conversation |
| Codex CLI | `~/.agents/skills/roundtable` | `.agents/skills/roundtable` | `$roundtable`. Restart Codex if the skill does not appear |
| Claude Code | `~/.claude/skills/roundtable` | `.claude/skills/roundtable` | `/roundtable`. Open a new session and check project trust if the skill does not appear |

Open your chosen host inside the project and invoke the skill. For example, launch Codex in the project and enter `$roundtable Discuss and implement CSV export, then ask Claude to review.`

### Workflow Recipes

Invoke a built-in Tier 1 recipe directly after the skill name (`/roundtable <recipe> ...` in AGY or Claude Code; `$roundtable <recipe> ...` in Codex) and pass `--recipe <recipe>` to both `config.sh show --setup` and `meeting.sh init`. Pass only the flags the recipe or user explicitly selects so layered configuration and recipe defaults apply (`CLI flags > --recipe > env > repo .roundtable.toml > user config.toml > profile/defaults`).

| Recipe | Applied settings | Intended workflow |
| --- | --- | --- |
| `review` | `mode=review` | Standalone independent review. Git repositories compare against `HEAD` by default (which already includes uncommitted edits and untracked files); pass `--base <ref>` for a committed branch diff. Assign a participant who did not author the changes with `--reviewer <PARTICIPANT>`. For red-team audits (security, concurrency, failure modes, rollback risk), include that checklist in the review task. |
| `plan` | `mode=plan` | Read-only design and architecture alignment ending in a `DECISION` with rationale, proposed `allowed_paths`, and acceptance criteria. When material ambiguities would change the decision, the host relays clarifying questions to the user before recording `DECISION`. |
| `brainstorm` | `mode=discuss`, `profile=fast` | Fast read-only discussion reusing the `fast` 8-call discussion budget to compare options, trade-offs, and validation questions concisely. |

**Recipe closing.** In the `discuss` phase of a `brainstorm` or `plan` meeting, `step` returns a read-only `closing_recommendation` (`null` when there is nothing to report). The `review` recipe never returns one, even with `--mode discuss`. Act on its `stage`:

- `wrap_up_soon`: a budget reached 80%. Steer remaining turns toward the `template_sections`.
- `ready_to_close` (`should_close: true`): participants converged, the discussion stalled, or a budget ran out. With the user's agreement, run `suggested_closing_commands`: `brainstorm` writes a `summary` covering `options`, `trade_offs`, `priorities`, and `validation_questions`, then completes; `plan` records a `decide` with scope, `--allowed-path`, and `--criteria`, then completes. If `--mode full` overrode the recipe, the commands lead into `decide` and `phase implement --user-approved` instead.
- `deferred`: never close yet. Resolve each `unresolved_blocks` entry with `unblock`, and have each `unresolved_questions` addressee reply with `--reply-to <QUESTION_SEQ>` (relay user-addressed questions and record the user's answer as a later `USER_INPUT --reply-to <QUESTION_SEQ>`; a user `PASS` does not answer). Wait for or `recover` any in-flight call, and step again if the session changed mid-read.

Relay `handoff_hint` to the user when offering a follow-up `plan` or full-mode meeting.

Before a first live run, check your chosen CLIs, login status, and state storage with `./roundtable/scripts/verify_env.sh --host codex --participants codex,claude --repo /path/to/project` from the checkout. For a new host, sandbox, or CLI version, add `--smoke` and run the [real-host smoke checklist](https://github.com/ehwan/roundtable-agents/blob/main/docs/commands.md#real-host-smoke-checklist): first call, native-session resume, refunded launch failure and resume, and `recover` after an interrupted call. The installer stages and verifies the package before replacement. It refuses to replace an installation while the configured state directory contains an active meeting or live call unless you explicitly use `--force`.

## Core Invariants

1. **Host-Only Invocation**. Only the interactive host runs `invoke.sh`, for a configured Codex or Claude sub-CLI. To honor the Antigravity policy boundary, sessions hosted by Codex or Claude exclude AGY and the runner rejects AGY as a sub-CLI. See the [provider policy sources](./rules/authentication.md#provider-policy-sources) for Google's consumer-plan guidance and the documented Codex and Claude CLI modes. All sub-CLIs are forbidden to run `agy`, `codex`, or `claude` directly or through another script. This is a best-effort restriction on direct shell commands in write mode. The host mediates `REQUEST_TOOL`.
2. **Strict Session Isolation**: New meetings start with a new roundtable ID and fresh Codex/Claude sessions. Never read prior meetings' transcripts, summaries, knowledge, or CLI session IDs unless the user explicitly passes an excerpt.
3. **Isolated Single Writer & Independent Review**: Project code is read-only until `phase implement --user-approved`. Full-mode defaults to an isolated session `git worktree` (`--isolation worktree`, overrideable with `--isolation inplace`); original dirty files stay untouched until the user approves `apply-worktree`. Only the designated implementer may write (scoped to `allowed_paths`). The designated reviewer (`reviewer != implementer`) must approve the exact latest `snapshot_id`, and full-mode completion requires a host-executed `run-test` pass (`exit_code=0`) on that exact snapshot.
4. **Operational, Degrade & Approval Boundaries**: Respect profile/call/time/revision/stall/token budgets. If Codex or Claude fails, **always report the exact error to the user first** and ask before running `degrade --drop <cli> --user-approved` to continue 2-way. Never auto-commit, push, revert user edits, or run destructive commands without explicit user approval.

## Workflow

### 0. First-Meeting Setup

Before starting a new meeting, run the read-only setup preview with the same repository configuration and recipe flags you will use for `init`:

```bash
./scripts/config.sh show --setup --repo "<REPO_ROOT>" [--recipe review|plan|brainstorm] --json
```

If `first_run` is true, show the user the profile, mode, language, and isolation settings for this meeting (`settings`) with their sources and available choices. When a recipe (`review`, `plan`, or `brainstorm`) is active, state clearly that its `recipe_overrides` apply **to this meeting only**, and also show `base_settings` as what **future plain meetings** inherit. Explain that unset isolation uses a worktree for full Git sessions. Mention any skipped repository settings and whether an existing user config is loaded. First use is based on saved meeting metadata for the repository under the configured state root. Check `state_dir.writable` in the preview JSON; if the configured state root is not writable, report the exact path and error to the user instead of escalating out of a sandbox for setup preview. If a previous meeting exists, continue directly unless the user asks to review settings.

Offer to continue with inherited settings, change settings for this meeting through `init` flags, or save selected repository defaults. Respect choices the user already made. User config is inherited automatically. Before creating `.roundtable.toml` or running `config.sh set ... --repo`, **always warn the user** that saved repository settings apply to **all future plain meetings in this repository** (not just the current session), matching `persistence_note`. If the user elects to save defaults, create a missing project template with `config.sh init --repo "<REPO_ROOT>"` and persist **only** the exact key/value pairs the user explicitly selected for future meetings with `config.sh set <key> <value> --repo "<REPO_ROOT>"`. Offer `defaults.profile` and `defaults.language` (`durable_setup_keys`) as routine durable setup choices; only persist `defaults.mode` or `defaults.isolation` when the user explicitly asks to change the default for future plain meetings (under existing repository trust rules). Never copy `recipe`-sourced or `env`-sourced preview values into `.roundtable.toml` unless the user explicitly asks to make them the repository baseline. Recipes (`review`, `plan`, `brainstorm`) are invocation-only and are never stored as config keys.

Use `config.sh show --effective --sources --repo "<REPO_ROOT>"` to inspect all options. If the preview reports invalid config, show the error and resolve the configuration choice before starting. Pass `--no-repo-config` to both the preview and `init` when the user elects to bypass repository config.

### 1. Start or Resume a Meeting

- **Start a new meeting** from the installed skill directory and pass the target repository:
  ```bash
  ./scripts/meeting.sh init \
    --repo "<REPO_ROOT>" \
    --title "<SHORT_TITLE>" \
    --agenda "<AGENDA>" \
    --host "<HOST>"
  ```
  - Add `--scope` and `--acceptance` when the meeting has explicit boundaries and success criteria. For a built-in recipe, pass `--recipe` to setup and init as described under Workflow Recipes.
  - Replace `<HOST>` with `agy`, `codex`, or `claude`. Always pass `--host codex` from Codex and `--host claude` from Claude Code. AGY defaults to all three participants. Codex and Claude default to `codex,claude`. Choose `--participants agy,codex` or `--participants agy,claude` when the other sub-CLI is unavailable. Each configured CLI needs working access.
  - See the [init command reference](https://github.com/ehwan/roundtable-agents/blob/main/docs/commands.md#meetingsh-init) in `docs/commands.md` for optional flags and examples.
- **List saved meetings** (metadata only; does not read meeting bodies):
  ```bash
  ./scripts/meeting.sh list
  ```
- **Resume a closed meeting** (explicit user selection):
  ```bash
  ./scripts/meeting.sh resume <ROUNDTABLE_ID>
  ```

### 2. Run Dynamic Discussion

1. Inspect the relevant repository files for the current agenda and store verified facts in session-local knowledge (delivered automatically as `knowledge_delta` on `resume` turns):
   ```bash
   ./scripts/meeting.sh knowledge <ID> --add "Entry point: src/app.py:L10-L45" --source "<HOST>"
   ```
2. Run one turn at a time with `step --execute`. Omit `--execute` to inspect the next turn.
   ```bash
   ./scripts/meeting.sh step <ID> --execute
   ```
   - For `step` and `invoke.sh`, use `--task` only for a short instruction written by the host, such as `--task "Respond to #42"`. Refer to external or participant text by transcript `#seq`. Keep that text in the transcript and out of `--task`, which is a trusted instruction field. Long tasks may be truncated to preserve space for transcript updates.
3. Read `executed_turn` and `invocation` to see which turn was attempted and how it ended. Use `next_turn` and `suggested_command` for the next action. Handle any `REQUEST_TOOL` as the interactive host before continuing. When the host is next, use `record --count-call`, `snapshot --kind post_impl`, or `record-review` as appropriate. Replace `<VERDICT>` with `APPROVE`, `REQUEST_CHANGES`, or `REDESIGN` before running the review command. Repeat step 2 after the host action.
4. On exit 2, read `invocation.error_type` in stdout JSON. On exit 1, read the command error in stderr JSON. For a paused session, inspect `status.sh <ID>` and resume after resolving the reported cause. After an interrupted call, use `meeting.sh recover <ID>`; `step` suggests it once the recorded call's process and owning host are both gone, and otherwise suggests `status.sh <ID>` without starting a duplicate call. When a CLI could not start at all, show the user `invocation.remediation_hint` together with the raw `invocation.error_message`. Follow a long call from another terminal with `status.sh <ID> --watch`.
   - If a CLI fails (`invocation.can_degrade: true`), **report the exact error to the user and ask for confirmation** before running:
     ```bash
     ./scripts/meeting.sh degrade <ID> --drop <codex|claude> --reason "<ERR>" --user-approved
     ```
   - A two-participant meeting pauses on auth, quota, or CLI availability failures. Report the error and resume with `meeting.sh resume <ID>` after access is restored. Keep both participants.
5. Periodically run moderator stall checks (`--made-progress true|false` with concrete evidence) and update `summary.md` as needed:
   ```bash
   ./scripts/meeting.sh moderator-check <ID> --by "<MODERATOR>" --made-progress true --evidence "Resolved schema trade-off (#6)"
   ./scripts/meeting.sh summary <ID> --content "<SUMMARY_WITH_SEQ_REFS>"
   ```

### 3. Decide, Implement, Test, Independently Review, and Apply

1. Resolve any active `BLOCK` first (`meeting.sh unblock <ID> --block-seq <N> --by <WHO> --reason "<REASON>"`), then record the moderator's `DECISION`:
   ```bash
   ./scripts/meeting.sh decide <ID> \
     --by "<MODERATOR>" --decision-id D-1 \
     --chosen "<OPTION>" --rationale "<WHY>" --scope "<SCOPE>" \
     --implementer "<IMPL>" --reviewer "<REV>" \
     --allowed-path "src/" --dissent "<ANY_DISSENT>"
   ```
2. **Obtain explicit user confirmation**, then enter single-writer implementation (creates isolated session `git worktree` by default, acquires lock, and saves `pre_impl` baseline):
   ```bash
   ./scripts/meeting.sh phase <ID> implement --user-approved [--approval-ref <USER_INPUT_SEQ>]
   ```
   - For a sub-CLI implementer, run `./scripts/invoke.sh <ID> --participant <IMPL> --role implementer --mode write --task "<TASK>"`.
   - For a host implementer, edit the allowed paths in the `work_root` returned by `phase implement` and run `./scripts/meeting.sh snapshot <ID> --kind post_impl`.
3. Execute tests directly on the host (`run-test` runs argv without shell by default, checks for tree mutation, and binds observed `exit_code=0` to `snapshot_id`):
   ```bash
   ./scripts/meeting.sh run-test <ID> --command "<TEST_CMD>"
   ```
4. Release write lock and capture the review target snapshot:
   ```bash
   ./scripts/meeting.sh phase <ID> review
   ```
5. Run the independent reviewer (`reviewer != implementer`) in read-only mode against the exact `snapshot_id`:
   - For a sub-CLI reviewer, run `./scripts/invoke.sh <ID> --participant <REV> --role reviewer --mode read-only --task "Review snapshot"`.
   - For a host reviewer, inspect the meeting diff and files in `work_root`, then run `./scripts/meeting.sh record-review <ID> ...`.
6. Verdict handling:
   - `REQUEST_CHANGES`: return to `phase implement` (authorized per unconsumed `REQUEST_CHANGES`, up to `max_revisions`), re-test with `run-test`, and re-review the new `snapshot_id`.
   - `REDESIGN`: return to `phase discuss`.
   - `APPROVE`: verify designated reviewer approval + observed `run-test` pass on the exact snapshot, then finalize:
     ```bash
     ./scripts/meeting.sh phase <ID> complete
     ```
7. **Apply isolated worktree changes** (in `worktree` isolation mode, only after explicit user approval):
   ```bash
   ./scripts/meeting.sh apply-worktree <ID> --user-approved --cleanup
   ```

### 4. Status, Pause, Limits, and Recovery

- **Check live status** from another terminal:
  ```bash
  ./scripts/status.sh --repo <REPO_ROOT> --watch
  ```
  `status.sh [ID] [--watch] [--interval SEC] [--json]` reports the host, current call, next turn, last recorded statement, and budgets. After conversation compaction, use `status.sh <ID>` to recover meeting context. Use `meeting.sh recover <ID>` after an interrupted command and check for any live call before retrying.
- **Check host permissions** with `verify_env.sh --host <HOST>` and the same `--participants` passed to init. Project-local `.roundtable-tmp` keeps Roundtable state inside the workspace, while invoking sub-CLIs still needs host access to child CLI binaries and state (`~/.codex`, `~/.claude`, `~/.local/share/claude`) plus outbound network. In AGY, the default terminal sandbox hides home paths and blocks outbound network (and `BypassSandbox` may be denied by policy hooks); use AGY's `Request Review` preset or allow the required paths and API domains when running sub-CLIs. Codex `workspace-write` protects `.git`, so worktree creation and cleanup can require a policy-approved execution path. In a Claude Code sandbox allow the same required paths and network. Run long calls in the background and poll status, or allow sufficient host tool timeout for the call and finalization.
- **Track usage** by counting host turns with `--count-call`. Host conversation tokens are unmeasured. Sub-CLI token budgets check previously reported usage before the next call. `strict` blocks the next call after an unmeasured result. The prompt byte cap covers text transmitted by Roundtable.
- **Read the meeting record**:
  ```bash
  ./scripts/view.sh --repo <REPO_ROOT> --list
  ./scripts/view.sh <ID> --all --tail 10
  ```
  Select `--transcript`, `--summary`, `--decision`, `--review`, or `--all`. Use `--json` for structured output. Both viewers are read-only. Without an ID, they use the current repository or `--repo`, preferring its latest active session and falling back to its latest saved session. In `--all`, `--tail` limits transcript entries.
- **Export a Markdown copy when the user explicitly requests it**:
  ```bash
  ./scripts/meeting.sh export <ID> --to-repo
  ```
  The command writes redacted documents to `<REPO_ROOT>/.roundtable/sessions/<ID>/`. Use `--out .roundtable/<DIR>` to choose another destination under `.roundtable/`. A self-ignoring `.roundtable/.gitignore` protects against accidental staging. The original session stays in its configured state directory.
- **Pause / resume**: `./scripts/meeting.sh pause <ID> --reason "<REASON>"` (stops active runtime clock).
- **Adjust limits** (only after explicit user confirmation):
  ```bash
  ./scripts/meeting.sh override-limit <ID> --limit max_total_calls --value 50 --reason "<USER_REASON>" --user-approved
  ```
- **Crash or session recovery**:
  ```bash
  ./scripts/meeting.sh recover <ID>
  ./scripts/meeting.sh replace-session <ID> --participant codex --reason "native thread lost"
  ```
- Notify the user concisely on phase transitions, 80% budget warnings, blocks/drift pauses, and final completion.
