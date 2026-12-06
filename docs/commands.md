# Command Reference

Roundtable runs from the user-space CLI (`roundtable`, installed at `~/.local/bin/roundtable` -> `~/.local/bin/.roundtable/roundtable-<ver>-<sha>.pyz`). Installed skill directories contain only Markdown documentation (zero executable scripts). A source checkout runs the same commands through `roundtable/scripts/roundtable_main.py` and refreshes the development install with `scripts/dev_sync.sh`.

Participants follow the primary language of the meeting agenda and user messages. The examples below show CLI inputs and outputs matching the command parsers.

## Profiles & Budgets

| Profile | Total Calls | Discussion Calls | Moderator Checks | Revisions | No-Progress Limit | Work Time Cap | Call Inactivity Timeout | Prompt Cap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fast` | 18 | 8 | 6 | 2 | 2 | Off | 10 min | 24 KiB |
| `balanced` (default) | 36 | 18 | 10 | 3 | 3 | Off | 10 min | 32 KiB |
| `deep` | 54 | 28 | 15 | 4 | 3 | Off | 10 min | 32 KiB |

Warnings emit once at 80% of each numeric budget. Optional per-sub-CLI token caps (`--token-budget claude:50000` or `[token_budgets.*]`) apply uniformly to all configured participants and block the next call once reported usage reaches the cap. CLI caps use the user configuration for strict accounting. Strict accounting also blocks the next call after an unmeasured call.

`limits.max_call_seconds` sets how long a participant can go without output. Any new bytes on stdout or stderr restart the inactivity timer. Time limits must fit within the platform's `threading.TIMEOUT_MAX`.

Work time includes recorded participant calls and host `run-test` durations, including failed attempts that ran. It excludes idle time and waits for user input. Status reports it as `elapsed_seconds` in JSON and as `work time` in text. Call-count caps, the per-call inactivity limit, and configured token budgets still apply. Accumulated work time does not shorten individual calls.

## Option dispositions

| Disposition | Option or behavior | Reason |
| --- | --- | --- |
| Make default | Status watch timing | Poll every second and emit changes or a 30-second heartbeat. |
| Make default | Read-only transient retries | Retry one transient failure per invocation. |
| Make default | Config write scope | Without a repo selection, config writes apply to the user. |
| Make default | Export destination type | Export always writes under the repository's guarded report directory. |
| Make default | Transcript view | A view without a section displays the transcript. |
| Remove | Singular init and decide reviewer selection | The reviewer list handles one, many, or all eligible reviewers. |
| Remove | Custom session IDs | The runtime generates session IDs. |
| Remove | Persistent export directory, review base, and test timeout | Use the one-run controls on export, init, and test. |
| Remove | Repo config trust opt-in | User config controls the host, roster, and strict accounting. |
| Remove | Token budget suffix | The cap comes from the command or config, and strict accounting comes from user config. |
| Remove | Legacy host conversation field | One host conversation binding is sufficient. |
| Remove | Cumulative work-time cap | Call-count, inactivity, and token limits cover the operational budget. Work time remains visible for reporting. |
| Keep | Reviewer name on a recorded verdict | The verdict must be attributed to the assigned reviewer. |
| Keep | Profiles, recipes, and explicit budget overrides | These cover distinct workflow and resource choices. |
| Keep | Repo bypass, provider settings, and approval and review controls | These preserve configuration ownership, authorization, isolation, and independent review. |

## Approval mode

Set `roundtable config set approval.mode auto` as a user default, or run `roundtable init --approval-mode auto ...` to opt in for one meeting. A loaded repository may require `manual`. See [Approval modes](workflows.md#approval-modes).

Change the mode with `roundtable approval-mode`. Switching to `auto` requires `--user-input-ref` with the sequence of the user's recorded request. A request to switch to `manual` waits for a live write to finish.

```bash
roundtable approval-mode RT-20261130-101012-a8c4 auto --user-input-ref 8
roundtable approval-mode RT-20261130-101012-a8c4 manual
```

Sample output for the first command (excerpt):

```json
{
  "approval_mode": "auto",
  "approval_mode_source": "user_input",
  "changed": true,
  "entry": {
    "type": "APPROVAL",
    "speaker": "system",
    "reply_to": 8,
    "seq": 9
  }
}
```

## Workflow Recipes (`--recipe`)

Built-in Tier 1 recipes bundle common read-only workflows for `roundtable init --recipe <name>` and `roundtable config show --recipe <name>`. Eligible settings follow `CLI flags > --recipe > environment variables > repo .roundtable.toml > user config.toml > profile/defaults`. As an approval safeguard, a repository can require manual approval even when an init flag requests auto.

See [Workflow Details](workflows.md) for meeting handoffs, opening rounds, role selection, and completion gates.

| Recipe | Overrides | Summary |
| --- | --- | --- |
| `review` | `defaults.mode = "review"` | Standalone independent review against `HEAD` by default (includes uncommitted and untracked files in Git; pass `--base <ref>` for a branch diff). |
| `plan` | `defaults.mode = "plan"` | Read-only design and architecture alignment ending in a `DECISION` with proposed `allowed_paths`. |
| `brainstorm` | `defaults.mode = "discuss"`, `defaults.profile = "fast"` | Fast read-only discussion reusing the `fast` 8-call discussion cap for exploring options and trade-offs. |

### Recipe closing guidance

During the `discuss` phase of a recipe meeting, `roundtable step` adds a read-only `closing_recommendation` object when applicable. It never changes the session; the host decides whether to run the suggested commands.

| `stage` | Trigger | `should_close` |
| --- | --- | --- |
| `deferred` | A trigger below fired, but an unresolved `BLOCK`, an unanswered targeted `QUESTION`, or an in-flight call remains, or the session changed while it was being read (step again). `deferred_reason`, `unresolved_blocks`, and `unresolved_questions` list what to settle first. | `false` |
| `ready_to_close` | All active participants signalled `AGREE`/`PASS`/`CONSENSUS` since the last substantive entry, the stall limit was reached, or a discussion/call/time budget is exhausted. | `true` |
| `wrap_up_soon` | Any discussion/call/time budget reached 80%. | `false` |

Priority is `deferred > ready_to_close > wrap_up_soon`. Record a user's answer with `roundtable record <ID> --speaker user --role user --type USER_INPUT --reply-to <QUESTION_SEQ> ...`. See [Closing and handoff rules](workflows.md#read-only-endings-and-handoffs).

The object also carries `template_sections` (the closing summary or decision outline), `suggested_closing_commands`, and `handoff_hint`:

| Recipe | `template_sections` | Closing commands |
| --- | --- | --- |
| `brainstorm` | `options`, `trade_offs`, `priorities`, `validation_questions` | `roundtable summary`, then `roundtable phase <ID> complete` |
| `plan` | `chosen_option`, `rationale`, `scope`, `allowed_paths`, `acceptance_criteria` | `roundtable decide` with `--decision-id`, `--chosen`, `--rationale`, `--scope`, `--allowed-path`, `--criteria`, then `roundtable phase <ID> complete` |
| `review` | None | No closing recommendation is produced, even when `--mode discuss` overrides the recipe mode. |

After an unapproved full-mode decision, `step` suppresses `closing_recommendation` and reports the implementation gate. See [Approval modes](workflows.md#approval-modes) and [Read-only endings and handoffs](workflows.md#read-only-endings-and-handoffs).

---

## 1. Environment & Installation

Check the environment with the installed CLI on every platform: [`roundtable verify --self`](#roundtable-verify) for the runtime and skills, and `roundtable verify --host-access` for provider-free host access (repository, state, temp, CLI executables and homes, TCP sockets). Both refuse CLI and Git binaries inside the target repository without running them (INV-1). Confirm login, quota, and provider reachability with the first call of a disposable meeting (see the checklist below).

#### Check access from the host sandbox

Install or update the runtime in a user terminal. In each actual host session, run these commands using its sandboxed shell tool:

```bash
roundtable capabilities --json
roundtable verify --self --repo "$PWD"
```

Use `"$HOME/.local/bin/roundtable"` when the shell's `PATH` omits the launcher. For a disposable test installation, confirm the host can execute the launcher and write to the project state directory, and that it rejects writes to the launcher and its archive directory. Separately check one sub-CLI call with the relevant login, state access, and network permissions.

| Host | Sandbox settings to check |
| --- | --- |
| Antigravity CLI | Enable the terminal sandbox and confirm read access to the launcher, archive, and pinned Python. The preset and path grants determine whether a shell command asks for approval. [Antigravity terminal sandbox](https://antigravity.google/docs/sandbox?tab=cli) |
| Codex | Check the active permission profile so Roundtable state and child CLI state are accessible. [Codex permissions](https://learn.chatgpt.com/docs/permissions) |
| Claude Code | Enable the Bash sandbox. On Linux, check for `bubblewrap` and `socat`. Auto-allow controls approvals for sandboxed commands. `failIfUnavailable` and `allowUnsandboxedCommands` control what happens when sandboxing is unavailable or a command fails. [Claude Code sandboxing](https://code.claude.com/docs/en/sandboxing) |

#### Real-host smoke checklist

Before relying on a new host, sandbox, or CLI version, run this checklist on a disposable meeting in the real host:

1. **Environment**: From the host shell, `roundtable verify --self --repo <REPO>` passes and `roundtable verify --host-access --repo <REPO> --participants <LIST> --json` reports no confirmed failures. Treat its `unverified` list (login, quota, provider reachability) as covered only by the next step, and only for participants that pass it.
2. **First call for every participant**: `init` a throwaway `brainstorm` meeting with the same `--participants <LIST>` and `--blind-rounds 1`. Run `roundtable step <ID>` without `--execute`, then repeat `roundtable step <ID> --execute` until each listed participant has had one turn. For each participant, confirm `executed: true` and `invocation.ok: true` (the reply passed schema validation), and that `roundtable status <ID>` or `roundtable view <ID>` shows a recorded statement from that participant. Any participant without a recorded first statement has not passed the smoke check.
3. **Resume**: Keep running `roundtable step <ID> --execute` (handling any host/moderator turns via `suggested_command`) until the same sub-CLI speaks again. Confirm the second call resumes that participant's native CLI session instead of starting a new one, and that no `SESSION_NOT_FOUND` or `needs_recovery` is reported.
4. **Launch failure**: Wait until `next_turn` names the sub-CLI under test, then point it at a missing binary (for example `ROUNDTABLE_CODEX_BIN=/nonexistent` when Codex is next) and run `step --execute`. Confirm exit 2, `invocation.error_type: CLI_UNAVAILABLE`, a `remediation_hint`, and unchanged call counters. Restore the binary, run `roundtable resume <ID>`, and step again. Confirm the turn is recorded exactly once.
5. **Interrupted call**: Use a fresh disposable meeting or make sure the current meeting has enough calls left for both checks and any intervening turns.
   - **Clean interrupt**: Press Ctrl-C once during a running `step --execute`. The engine handles the interrupt itself. Confirm `roundtable status <ID>` shows no current call and the next `step` suggests the normal next action, not `recover`.
   - **Stale call**: Interrupt the host and child abruptly in a disposable meeting. Check `step` against the [interrupted-call rules](workflows.md#interrupted-calls), then confirm recovery clears `active_call` without a duplicate transcript entry.
6. **Multi-turn approval continuity**:
   - **Active `full` meeting**: Start with `--approval-mode manual`, record a `DECISION`, and reply to the host prompt with explicit approval. On Codex, also test replies with `$roundtable`. Verify the workflow through independent review in the same session. See [Implementation and completion gates](workflows.md#implementation-and-completion-gates).
   - **Read-only recipe handoff**: Complete a `plan` or `brainstorm` meeting and verify the [handoff](workflows.md#read-only-endings-and-handoffs) starts a new `full` meeting with the recorded scope. Test explicit approval in manual and an originally requested handoff in auto.
7. **Cleanup**: `roundtable phase <ID> complete` (or `delete <ID> --user-approved`) the throwaway meeting.

##### Verified environments

For a live smoke run, record the exact versions of the host and participant CLIs that ran, along with the checks performed and their results.

| Date | Roundtable commit | OS / build | Python | CLI versions | Check | Result |
| --- | --- | --- | --- | --- | --- | --- |
| 2026-12-03 | `23b192f` (0.172.0) · `df2c34f` (0.173.0) | Windows 11 Pro 10.0.26300.9974 (x86-64) | 3.15.2 | Codex CLI 0.172.0 and 0.173.0 | Shell command refusal with the Windows sandbox backend unset | The policy refusal appeared in Codex stderr. [0.172.0 sample](../tests/test_adapters.py#L921) · [0.173.0 capture](../tests/fixtures/codex_windows_blocked_0173/stderr.txt) |
| 2026-12-03 | `e6b705c` | Ubuntu 22.04.5 LTS on WSL2 (x86-64) | 3.10.12 | Mock sub-CLIs | `python3 -B -m unittest discover -s tests -v` | 219 passed, 9 Windows-only skips, 0 failed. |
| 2026-12-03 | `31b5eea` | Windows 11 Pro 10.0.26300.9974 (x86-64) | 3.15.2 | Mock sub-CLIs | `python -B -m unittest discover -s tests` | 228 ran, 12 skipped, 0 failed. |

### Install from source

Clone the Roundtable Agents repository or extract its source ZIP. Run the installer from that directory to build the runtime and install the three host skills.

```bash
python3 -I -B ./roundtable/scripts/roundtable_main.py install
roundtable verify --self
```

Run the same command after updating the source. Installation from an extracted source ZIP works without Git when the source is in a plain folder.

Roundtable requires Python 3.10+ and at least two signed-in official CLIs from `agy`, `codex`, and `claude`. The installer writes a Markdown-only skill for each host:

| Host | Home skill directory | Invoke |
| --- | --- | --- |
| Antigravity (`agy`) | `~/.gemini/config/skills/roundtable` | `/roundtable` after `/skills reload` or in a new conversation |
| Codex CLI | `~/.agents/skills/roundtable` | `$roundtable`. Restart Codex if the skill does not appear |
| Claude Code | `~/.claude/skills/roundtable` | `/roundtable`. Open a new session and check project trust if the skill does not appear |

Meeting state is project-local by default. See [Project-local state](#project-local-state-default-in-git-repositories) to move it, and [Per-CLI environment settings](#per-cli-environment-settings) to give one participant CLI its own environment, such as a separate `CODEX_HOME`.

### Install on Windows

Roundtable runs natively on Windows with Codex, Claude Code, and Antigravity installed for Windows. Install Python 3.10+ from python.org or with `winget install Python.Python.3.12`, then run the installer from PowerShell in the source directory:

```powershell
python -I -B .\roundtable\scripts\roundtable_main.py install
roundtable verify --self
```

- **Launchers**: `%USERPROFILE%\.local\bin\roundtable.cmd` serves PowerShell and cmd.exe (Codex and Antigravity shells). An extensionless `roundtable` sh launcher next to it serves Git Bash, which Claude Code uses on Windows. Both run the same pinned Python and archive. The Claude Code native installer already adds `%USERPROFILE%\.local\bin` to `PATH`. Otherwise add it to your user `PATH` and restart the host.
- **Skills**: the installer writes the same three skill directories under `%USERPROFILE%` (`.claude\skills`, `.agents\skills`, `.gemini\config\skills`).
- **Python selection**: the installer pins the interpreter that ran it. It never pins the Microsoft Store `WindowsApps` alias. Pass `--python C:\path\to\python.exe` to choose another one.
- **Shell syntax**: PowerShell does not accept the trailing `\` line continuations used in this guide. Write each `roundtable` command on one line, and quote arguments with single quotes.
- **Text arguments**: `roundtable.cmd` forwards arguments through cmd.exe, which drops everything after the first newline, and Windows PowerShell 5.1 strips embedded double quotes from native-command arguments. On Windows, always pass multi-line or quoted text through the `--<option>-file` flags described in [Platform policy](#platform-policy-posix-and-windows).

  ```powershell
  Set-Content -Encoding utf8 -Path $env:TEMP\rt-content.txt -Value $text
  roundtable record <ID> --speaker moderator --role moderator --type PROPOSE --summary 'Short summary' --content-file "$env:TEMP\rt-content.txt"
  ```
- **Sub-CLIs**: Roundtable resolves `codex`, `claude`, and `agy` through `PATH` and `PATHEXT` (`.com`, `.exe`, `.bat`, `.cmd`), never the repository directory, and children get `NoDefaultCurrentDirectoryInExePath=1`. Native `.exe` binaries are launched directly. npm `cmd-shim` wrappers are unwrapped to `node.exe <script>`, so JSON arguments never pass through cmd.exe. The script must stay inside the shim's directory, and neither it nor `node.exe` may resolve inside the target repository. Other `.bat`/`.cmd` wrappers are refused when an argument contains cmd.exe metacharacters. Point `cli.<name>_bin` at the real executable in that case.
- **Codex sandbox**: without a Windows sandbox backend, `codex exec` rejects every shell command (`blocked by policy`), so a Codex participant cannot read the repository or run anything. Roundtable never picks a backend for you, because Codex can load one from sources Roundtable cannot see (`config.toml`, trusted project configs, `%ProgramData%\OpenAI\Codex`, or cloud-managed settings), and a command-line override would replace it. Choose one of these once: set `[windows] sandbox = "unelevated"` in the Codex `config.toml` (needs no administrator setup), or run `roundtable config set cli.codex_windows_sandbox unelevated` to have Roundtable pass `-c windows.sandbox=unelevated` to every Codex call. Use `elevated` only after `codex sandbox setup --elevated` has provisioned it. The `-s` policy (`read-only` or `workspace-write`) is unchanged either way. When neither is set, and Codex's own tool-router log on stderr shows a command refused with `rejected: blocked by policy` while no shell command started during the call, the invocation result, successful or failed, carries a `WINDOWS_SANDBOX_UNSET` warning. This warning is a best-effort hint based on Codex's log text (verified against codex-cli 0.172.0 and 0.173.0), not a guarantee: a model answer that only quotes the phrase does not trigger it, and a future Codex log format may stop triggering it. The value must be exactly `unelevated` or `elevated` (surrounding spaces are ignored) in both the user config and `ROUNDTABLE_CODEX_WINDOWS_SANDBOX`. Any other value is rejected by `roundtable config`, and a Codex call fails before launch with the same error, on every platform. The setting is ignored outside native Windows.
- **Git Bash launcher**: `roundtable verify --self` also checks that the extensionless Git Bash launcher selects the same archive and Python as `roundtable.cmd` (`GIT_BASH_LAUNCHER_MISMATCH`). Re-run the installer to repair it.
- **Mechanisms**: the shared policies below are implemented with Windows primitives. Privacy uses the owner SID and a protected DACL, containment uses Job Objects, locks use `msvcrt` in `%LOCALAPPDATA%\roundtable\locks`, and private temp files live in `%LOCALAPPDATA%\roundtable\tmp`. Link checks treat every reparse point (symlink or junction) as a link, because Python's `Path.is_symlink()` is false for junctions. Without `dir_fd`, traversal checks are path-based (`lstat`, open, identity re-check). A same-user process that swaps a junction between those steps is a residual risk that the POSIX descriptor walk does not have.

### Platform policy (POSIX and Windows)

These rules are identical on Linux, macOS, or WSL, and on native Windows. The parenthesised notes name the platform mechanism, which is the only difference. Trust boundaries, sub-CLI argv, and provider policy sources are in [Security](security.md).

- **Text from files**: every text option of `init`, `record`, `record-review`, `summary`, `decide`, `knowledge`, `unblock`, `moderator-check`, `step`, and `invoke` also has a `--<option>-file PATH` form that reads UTF-8 text (`-` reads stdin, 1 MiB limit, CRLF normalised, one trailing newline dropped). It is mutually exclusive with the inline option. Use it for long, multi-line, or quoted text on any platform. On Windows it is required, because cmd.exe and PowerShell 5.1 corrupt such arguments.

  | Command | File flags |
  | --- | --- |
  | `init` | `--agenda-file`, `--scope-file`, `--acceptance-file` (repeatable) |
  | `record` | `--summary-file`, `--content-file` |
  | `record-review` | `--summary-file`, `--content-file`, `--finding-file` (repeatable) |
  | `summary` | `--content-file` |
  | `decide` | `--chosen-file`, `--rationale-file`, `--scope-file`, `--summary-file`, `--dissent-file`, `--criteria-file` (both repeatable) |
  | `knowledge` | `--add-file` |
  | `unblock` | `--reason-file` |
  | `moderator-check` | `--evidence-file`, `--summary-file` |
  | `step`, `invoke` | `--task-file` |
- **Session storage**: See [Session state privacy](security.md#session-state-privacy) for path, access, and repair rules.
- **Test argv**: POSIX uses `shlex` rules and Windows uses CreateProcess quoting. Windows also rejects drive-relative paths such as `C:tool`. See [Host test execution](security.md#host-test-execution).
- **Process containment**: a timeout, output limit, or interruption kills the sub-CLI or test process together with all of its descendants. (POSIX: a new session and process-group signals. Windows: a kill-on-close Job Object assigned before the process starts; if containment cannot be set up, the call fails with `CLI_UNAVAILABLE` instead of running uncontained.)
- **Locks**: a contended blocking lock fails with `LOCK_TIMEOUT` after 30 seconds instead of waiting forever, and callers with shorter budgets keep them (session lock 15 s). (POSIX: `flock`, with shared locks for readers. Windows: `msvcrt` byte-range locks, where every lock is exclusive.)
- **Links**: symbolic links, and on Windows junctions, are rejected at the state root, `sessions`, sessions, skill install targets, export destinations, and repository files that are read for review.
- **Private temp files**: transient files that carry meeting content or trusted inputs (Codex last message, output schema, install hashing) are private from the moment they are created. (POSIX: `mkstemp` 0600 in the system temp directory. Windows: `%LOCALAPPDATA%\roundtable\tmp`, because `%TEMP%` can be shared and `chmod` has no effect.)
- **Thin skills**: installed skill directories must contain only Markdown. The same suffix list (`.sh`, `.py`, `.pyz`, `.cmd`, `.bat`, `.ps1`, `.exe`, `.com`, `.vbs`, `.js`) is flagged on every platform. POSIX additionally flags files with an execute bit.

### Install from a release

Download the release assets `roundtable.pyz` and `roundtable.pyz.sha256` into a directory outside the target repository. Compare the archive with the published SHA-256 before executing it.

```bash
python3 -I -B - <<'PY'
from hashlib import sha256
from pathlib import Path

archive = Path("roundtable.pyz")
expected = Path("roundtable.pyz.sha256").read_text(encoding="utf-8").split()[0]
if sha256(archive.read_bytes()).hexdigest() != expected:
    raise SystemExit("SHA-256 mismatch")
print("SHA-256 verified")
PY
```

After the comparison succeeds, install the release.

```bash
python3 -I -B ./roundtable.pyz install
roundtable verify --self
```

On Windows PowerShell, compare the digest and install the release with:

```powershell
$expected = (Get-Content .\roundtable.pyz.sha256 -Raw).Split()[0].ToLower()
if ((Get-FileHash .\roundtable.pyz -Algorithm SHA256).Hash.ToLower() -ne $expected) { throw "SHA-256 mismatch" }
python -I -B .\roundtable.pyz install
roundtable verify --self
```

Use the same procedure with the new assets to update. Release builders can create both files from the source checkout.

```bash
python3 -I -B packaging/build_zipapp.py --out-dir dist
```

Installation and self-verification in a plain folder work without Git. Discussion and planning in plain folders also work without it. Git is required for meetings in Git repositories, snapshot verification, and diff-based review.

### Update with an active session

The installer lists all blocking sessions it finds, including open sessions with no running call. Run `roundtable list` to see saved sessions in your current state directory and `roundtable status <ID>` to check whether a call is running. If the installer shows a different state directory, use that directory through `ROUNDTABLE_STATE_DIR` when listing or managing those sessions.

Wait for any running calls to finish. For each session that stays open, run one of the commands printed by the installer.

- To pause the session so you can continue it later, run `roundtable pause RT-20261130-101012-a8c4`.
- To end the session and keep its records, run `roundtable phase RT-20261130-101012-a8c4 aborted`.

If either command reports `RECOVERY_REQUIRED`, run `roundtable recover RT-20261130-101012-a8c4` and retry the command. After all listed blockers are resolved, rerun the installer. Pass `--force` to install immediately without changing session state.

The runtime opens sessions written with its current state schema version. A version mismatch reports `STATE_VERSION_MISMATCH` with the saved and expected versions. `roundtable list` marks the session as incompatible. Finish a session before switching to a runtime with a different state schema, or use the matching runtime to reopen it.

### `scripts/dev_sync.sh` (Repository Development Only)

Refresh the development install directly from the source checkout. The Bash helper runs the Python installer against the checkout. Use `--check` to compare the installed host skills with the source or `--force` to replace an installation while a session is active.

```bash
./scripts/dev_sync.sh --check
./scripts/dev_sync.sh
```

Sample output:

```text
Installed runtime 0.3.0 -> /home/user/.local/bin/roundtable (archive: /home/user/.local/bin/.roundtable/roundtable-0.3.0-0123456789ab.pyz)
Synced thin skill -> /home/user/.gemini/config/skills/roundtable
Synced thin skill -> /home/user/.agents/skills/roundtable
Synced thin skill -> /home/user/.claude/skills/roundtable
Open a new session in your host, or run /skills reload in AGY.
```

---

### `roundtable capabilities`

Report the installed runtime version, `cli_api` contract version, required `state_schema` version, `speech_act_schema` version, and feature flags. Thin skills run this first and fail closed if `cli_api` major does not match.

```bash
roundtable capabilities --json
```

Sample output:

```json
{
  "runtime_version": "0.3.0",
  "cli_api": 1,
  "state_schema": 6,
  "speech_act_schema": 1,
  "features": ["thin-skill", "immutable-zipapp", "capabilities-v1", "runtime-driven-step", "state-schema-gate", "self-verify", "self-rollback", "recipes-tier1", "agy-subcli-parity", "per-cli-environment", "sequential-blind-rounds", "approval-mode"],
  "is_zipapp": true
}
```

### `roundtable verify`

Verify the installed user-space runtime archive manifest, pinned Python 3.10+ interpreter, Markdown-only global skill directories, and warn if project-local `.agents/skills/roundtable` or `.claude/skills/roundtable` copies exist in the target repository.

```bash
roundtable verify --self
roundtable verify --self --repo /path/to/repo --json
roundtable verify --host-access --repo /path/to/repo --participants codex,claude --json
```

`--host-access` is a host-only preflight that makes no provider request, runs no participant or repository program (Git runs with the hardened read-only argv), reads no credential files, and creates no directories and changes no permissions or DACLs, including on Windows. Each entry in `checks` reports `check`, `actor` (`host`), `operation`, `path`, `status` (`ok`, `denied`, `missing`, `error`, `unsupported`, `not_applicable`, `repairable`, `not_probed`), `confidence`, and a safe `errno`/`error` when available. `work_root` is the Git top level the meeting uses. Participant binaries and relative CLI homes are resolved against it, even when started from a subfolder.

| Check | What is exercised | Confidence |
| --- | --- | --- |
| `repo` | open + list the repository directory and POSIX traverse permission | confirmed |
| `repo` (write) | `os.access` only; the worktree is never written | advisory |
| `git` | `git rev-parse --is-inside-work-tree --show-toplevel`. Only a path with no Git boundary is `not_applicable`. Under a boundary, a failure (metadata access denied, `dubious ownership`) is `denied`/`error` with a redacted stderr excerpt | confirmed |
| `state` | strict validation, then create + drop an anonymous temp file in the existing dedicated state directory. A missing directory reports its nearest ancestor without writing. A directory only `init` can repair reports `repairable`. On Windows, a repository-local state directory (or one that could be, because its configured or resolved name is `.roundtable-tmp`) is never validated. Its validator opens a lock file under `%LOCALAPPDATA%\roundtable\locks` with `O_CREAT`, so the check reports `not_probed`. External state roots are validated and write-probed normally | confirmed / advisory |
| `temp` | create + drop an anonymous temp file in the runner's private temp directory. On Windows, a missing directory is `not_probed` and a non-private one is `repairable`; neither is created or repaired | confirmed / advisory |
| `network` | create and close an unconnected TCP socket per family (`AF_INET`, `AF_INET6`). A denial is confirmed only when every available family fails with a permission error (`EPERM`/`EACCES`, or the Winsock `WSAEACCES` on Windows). Partial denials are advisory, including a mix with resource errors such as `EMFILE`, which are reported as `error`. A missing family is `unsupported` | confirmed / advisory |
| `executable` | resolve the participant binary exactly as `invoke` does and check execute access, without running it. `missing` fails only for explicitly listed participants | confirmed / advisory |
| `cli_home` | `os.access` on the effective login/cache home from the child environment: `CLAUDE_CONFIG_DIR`/`~/.claude`, `CODEX_HOME`/`~/.codex`, or AGY `~/.gemini/antigravity-cli` (estimated, so every result for it, including `stat` denials, stays advisory). Values are taken literally, without `~` expansion, and relative values are joined to `work_root`. Contents are never opened | advisory |

`ok` is false only for confirmed `denied`, `missing`, or `error` entries. The host reports every `confidence: "confirmed"` failure with its `path`, `operation`, and `errno`. A confirmed `network` `denied` means the host process cannot create TCP sockets, so the user must allow network for the host; retrying does not help. A participant `TIMEOUT` result may carry `timeout_hint` (see below). Socket results describe only the host process. They do not prove DNS, proxy, TLS, provider reachability, login, quota, or access inside a participant's own sandbox, which are listed under `unverified`. Without `--self`, the output contains only the host-access result. Passing both flags returns `{"ok", "self", "host_access"}`. `verify --self` alone is unchanged.

On `TIMEOUT` or `OUTPUT_LIMIT_EXCEEDED`, Roundtable reads bounded partial stdout for the participant's native session ID and any complete usage report. A valid ID lets the next call resume the session. A call without usable token figures is recorded as unmeasured. The failed call preserves its cursor and commits no speech act. On `TIMEOUT`, Roundtable redacts all captured stderr. An unterminated private key block, cut off by the kill or by the 64 KiB capture cap, is removed from its `BEGIN` marker to the end. Control characters are then removed, and the text is trimmed to its last 2048 characters. It is returned as `stderr_redacted` and written to the private `invoke-error-<participant>` diagnostic log. When stderr matches a known marker, `timeout_hint` (`PERMISSION_DENIED`, `NETWORK_ERROR`, `AUTH_EXPIRED`, `QUOTA_EXCEEDED`) is set and appended to the error message.

### `roundtable install`

Install the current runtime as an immutable versioned zipapp (`~/.local/bin/.roundtable/roundtable-<ver>-<sha>.pyz`), atomically replace `~/.local/bin/roundtable`, and install Markdown-only thin skills (zero executable scripts). Install paths are shared across projects for the current user. With an installed runtime, this command reinstalls its bundled archive and skills. Install a new release from its downloaded archive.

```bash
roundtable install
roundtable install --expected-sha256 <64-hex-sha256>
roundtable install --check
```

### `roundtable self`

Inspect retained immutable runtime archives (`status`) or atomically roll `~/.local/bin/roundtable` back to the previous retained archive (`rollback`). At least two immutable archives are kept so upgrades never disrupt in-flight `invoke` or `status --watch` processes.

```bash
roundtable self status --json
roundtable self rollback
```

### Source Checkout Entry Point (`roundtable/scripts/roundtable_main.py`)

From a source checkout, run any command as `python3 -I -B ./roundtable/scripts/roundtable_main.py <command>` (for example `init`, `invoke`, `status`, `config`, `view`, or `verify`). The entry point is never copied into installed skill directories, and executing a runtime located inside the target repository is refused unless `ROUNDTABLE_DEV=1` is set.

---

## 2. Configuration Commands (`roundtable config`)

`roundtable config <subcommand>` manages user and repository configuration. It is refused when `ROUNDTABLE_SUBCLI=1`.

### Project-local state (default in Git repositories)

See [Session state privacy](security.md#session-state-privacy) for the default state roots and their requirements.

To override back to global/external storage, configure `storage.state_dir` in `~/.config/roundtable/config.toml` or export `ROUNDTABLE_STATE_DIR`:

```bash
roundtable config set storage.state_dir ~/.local/state/roundtable
# Or per-shell:
export ROUNDTABLE_STATE_DIR="$HOME/.local/state/roundtable"
```

Configuration previews leave the filesystem untouched and report `state_dir.writable` in `config show --setup --json`. Git and Roundtable snapshots ignore the project-local directory.

### Per-CLI environment settings

Enter literal `NAME=value` strings in the user config. Roundtable uses the values as written, without shell or `~` expansion. See [Invocation direction and existing logins](security.md#invocation-direction-and-existing-logins).

```toml
[cli]
codex_env = ["CODEX_HOME=D:/workspace/roundtable-codex"]
# claude_env = ["CLAUDE_CONFIG_DIR=/path/to/claude-config"]
# agy_env = ["TZ=UTC"]
```

To set a single assignment from the command line, use `roundtable config set cli.codex_env 'CODEX_HOME=D:/workspace/roundtable-codex'`. Use a TOML string array for multiple assignments. Use `NAME=` to set an empty value, or `roundtable config unset cli.codex_env` to restore inheritance.

Create the Codex directory before using it and sign in through the official CLI with the same `CODEX_HOME`. Use an absolute path so direct login and Roundtable runs use the same directory from any project. Start a fresh meeting when moving to a Codex directory that lacks the previous native sessions. [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables#core-locations) · [Codex credential storage](https://learn.chatgpt.com/docs/auth#credential-storage)

### `config init`

Create a commented TOML template at `~/.config/roundtable/config.toml` (or `<repo>/.roundtable.toml` with `--repo`). Untouched files contribute zero overrides.

```bash
roundtable config init
roundtable config init --repo /path/to/repo --force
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
roundtable config path --repo /path/to/repo
roundtable config path --repo /path/to/repo --json
```

Sample output:

```text
user: /home/user/.config/roundtable/config.toml (exists)
repo: /path/to/repo/.roundtable.toml (missing)
```

### `config show`

Show explicit overrides or the full resolved effective configuration with source labels (`default`, `profile`, `user`, `repo`, `env`, `recipe`, `flag`).

Use `--setup` for a read-only preview of `defaults.blind_rounds`, `defaults.review_policy`, `defaults.profile`, and `defaults.mode`. It defaults to the current project's root and uses the same repository policy as `roundtable init`. Pass `--no-repo-config` to skip the repo layer.

With `--json`, each entry in `settings` has `value`, `source`, `recommended`, `description`, and either `choices` or `min` and `max`. The first three keys are `durable_setup_keys`. Pass `--recipe review|plan|brainstorm` to preview a recipe. `recipe_overrides` lists setup keys changed for that meeting, and `base_settings` shows the recipe-free values and sources for future plain meetings. Check `state_dir.writable` and `warnings` when preparing the meeting.

1. When `first_global_run` is true, there is no user config file. Present the `durable_setup_keys` (`defaults.blind_rounds`, `defaults.review_policy`, `defaults.profile`) with their effective values and sources, `recommended` values, `description`, and choices or range from `settings`. Offer three scopes and explain each with `persistence_note`:
   - **This meeting only:** `init --blind-rounds`, `--review-policy`, `--profile`.
   - **Across repositories:** `roundtable config init` if missing, then `roundtable config set <key> <value>`.
   - **This repository:** `roundtable config init --repo "<REPO_ROOT>"` if missing, then `roundtable config set <key> <value> --repo "<REPO_ROOT>"`.

   Initialize only missing templates and save only selected settings. `defaults.mode` is saved only on an explicit request. With a recipe, present `recipe_overrides` as applying to this meeting only and `base_settings` as the defaults for future plain meetings.
2. When a user config exists and `first_run` is true, confirm inherited settings in one line. `first_run` indicates the project has no saved meetings under the configured state root.
3. Otherwise, skip onboarding for a returning project.

```bash
roundtable config show --effective --sources --repo /path/to/repo
roundtable config show --effective --json
roundtable config show --setup --repo /path/to/repo
roundtable config show --setup --repo /path/to/repo --recipe brainstorm --json
roundtable config show --setup --repo /path/to/repo --no-repo-config --json
```

Sample output:

```text
User config : /home/user/.config/roundtable/config.toml (loaded)
Repo config : /path/to/repo/.roundtable.toml (loaded)
State dir   : /home/user/.local/state/roundtable

defaults.profile                   = "balanced"                   [user]
defaults.review_policy             = "all"                        [repo]
models.codex                       = "gpt-5.4"                    [user]
effort.codex                       = "medium"                     [user]
effort.claude                      = "high"                       [user]
```

### `config get`

Read one configuration key by dotted name. Pass `--no-repo-config` to resolve it without the repo layer.

```bash
roundtable config get models.codex
roundtable config get limits.max_total_calls --effective --json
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

Validate and update one key in place while preserving all comments and formatting. The user config is the default for `config init`, `set`, and `unset`. `--repo [<path>]` selects `<repo>/.roundtable.toml` for future plain meetings in that repository. Recipes (`review`, `plan`, `brainstorm`) are invocation-only. During first-meeting setup, persist `defaults.mode` only on an explicit request for future plain meetings.

```bash
roundtable config set models.codex gpt-5.4
roundtable config set effort.claude high
roundtable config set defaults.review_policy all --repo /path/to/repo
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
roundtable config unset models.codex
roundtable config unset defaults.review_policy --repo /path/to/repo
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

Keys this runtime does not know (removed or newer options) never fail loading. `config show`, `config validate`, and `init` ignore them and report `UNKNOWN_CONFIG_KEY: <key> in <file> ...` in `warnings` (`config_warnings` for `init`; stderr in text mode). Repository policy violations, secrets, and invalid values remain errors, and `config set` still rejects unknown keys.

```bash
roundtable config validate --repo /path/to/repo
roundtable config validate --file /path/to/custom.toml --json
```

Sample output:

```text
Configuration valid.
```

---

## 3. Session Lifecycle (`roundtable`)

### `roundtable init`

Start a new isolated roundtable session with fresh native CLI session IDs.

```bash
roundtable init \
  --repo /path/to/repo \
  --title "Add rate limiter" \
  --agenda "Design and implement token-bucket middleware" \
  --scope "src/middleware/" \
  --acceptance "Unit tests pass" \
  --mode full --profile balanced \
  --host agy --participants agy,codex,claude \
  --model codex:gpt-5.4 --effort codex:medium --effort claude:high
```

Select a workflow with `--recipe review|plan|brainstorm` or `--mode full|discuss|plan|review`. Set `--profile fast|balanced|deep` to override the inherited profile. The interactive host acts as the session orchestrator and moderator (`moderator`). All configured `--participants` run as isolated sub-CLIs, and the host can be outside that roster. In review mode, optionally choose `--base HEAD|<REF>|dirty`.

Use `--blind-rounds N` to override `defaults.blind_rounds`. See [Opening rounds](workflows.md#opening-rounds-and-dynamic-turns) for defaults and the call budget constraint.

Use `--review-policy single|all` to override `defaults.review_policy` or `--approval-mode manual|auto` to select the meeting's approval mode. In standalone review, use the same reviewer flags as [`decide`](#roundtable-unblock--roundtable-decide). The JSON response reports `review_policy`, `reviewers_source`, `approval_mode`, and `approval_mode_source`.

Use `--host-conversation <ID>` at init or resume to bind the host conversation. Other init options include `--model <CLI>:<MODEL>`, `--effort <CLI>:<LEVEL>`, `--excerpt`, `--excerpt-file`, `--max-*`, `--token-budget <cli:max_tokens>`, and `--no-repo-config`. See the configuration commands above for persistent defaults.

Sample output:

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "state_dir": "/home/user/.local/state/roundtable/sessions/RT-20261130-101012-a8c4",
  "repo_root": "/path/to/repo",
  "host": "agy",
  "configured_participants": ["agy", "codex", "claude"],
  "moderator": "moderator",
  "mode": "full",
  "profile": "balanced",
  "recipe": null,
  "review_policy": "single",
  "reviewers": [],
  "reviewers_source": "none",
  "participant_models": {"codex": "gpt-5.4"},
  "participant_efforts": {"codex": "medium", "claude": "high"},
  "baseline_snapshot_id": "28fbe63465132128",
  "phase": "discuss",
  "status": "active",
  "repo_config_applied": [],
  "config_warnings": []
}
```

### `roundtable list`

List saved sessions using metadata only (never reads transcript bodies).

```bash
roundtable list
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

### `roundtable pause` & `roundtable resume`

Pause a session or resume a paused session with the same host. Use `--host-conversation` to bind a conversation for any host. Replacing an existing conversation binding requires `--force-rebind`.

```bash
roundtable pause RT-20261130-101012-a8c4 --reason "Waiting for user input"
roundtable resume RT-20261130-101012-a8c4 --host agy --host-conversation "<CONV_ID>"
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

### `roundtable delete`

Permanently delete one session directory (requires `--user-approved`).

```bash
roundtable delete RT-20261130-101012-a8c4 --user-approved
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

See [Opening rounds and dynamic turns](workflows.md#opening-rounds-and-dynamic-turns) for the turn order and [Session state privacy](security.md#session-state-privacy) for filesystem isolation.

### `roundtable knowledge`

Append a verified repository fact to session-local `knowledge.md` (delivered automatically as `knowledge_delta` on subsequent sub-CLI calls).

```bash
roundtable knowledge RT-20261130-101012-a8c4 \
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

### `roundtable next-turn`

Show the next speaker and their role. See [Dynamic priority queue](workflows.md#dynamic-priority-queue).

```bash
roundtable next-turn RT-20261130-101012-a8c4
```

Sample output:

```json
{
  "next_speaker": "claude",
  "role": "participant",
  "reason": "<queue reason>"
}
```

### `roundtable record`

Record a validated transcript entry from the interactive host/moderator, user, or system.

```bash
roundtable record RT-20261130-101012-a8c4 \
  --speaker moderator --role moderator --type PROPOSE \
  --summary "Use token bucket in middleware" \
  --content "Place limiter in src/middleware/rate_limit.py with per-IP keys." \
  --evidence "src/app.py:L10-L45"
```

Sample output:

```json
{
  "entry": {
    "seq": 2,
    "speaker": "moderator",
    "role": "moderator",
    "type": "PROPOSE",
    "summary": "Use token bucket in middleware"
  },
  "warnings": []
}
```

### `roundtable invoke`

Invoke a configured AGY, Codex, or Claude sub-CLI with nonce framing, delta delivery, least-privilege flags, and budget enforcement. Host-only (`ROUNDTABLE_SUBCLI=1` is rejected).

```bash
roundtable invoke RT-20261130-101012-a8c4 \
  --participant codex --role participant --mode read-only \
  --task "Review #2 and propose alternatives"
# Optional single-call overrides and dry-run:
roundtable invoke RT-20261130-101012-a8c4 \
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

### `roundtable step`

`step <ID>` inspects the session. Add `--execute` to run one participant turn or apply one eligible automatic action.

```bash
roundtable step RT-20261130-101012-a8c4
roundtable step RT-20261130-101012-a8c4 --execute --task "Respond to #2"
```

Step emits compact JSON with the participant reply and a status summary focused on scheduling and budgets. `executed_turn` describes the attempted turn. `next_turn` and `suggested_command` describe the resulting state. The host handles `REQUEST_TOOL` in discussion, implementation, and review by recording a host reply with `--reply-to <REQUEST_SEQ>`. The host also handles moderator actions before stepping again.

In a plain discussion, a summary covering the latest entry lets the moderator close once blocks and questions are resolved. Standalone review closes with the current cycle's verdict. After full-mode approval, step suggests completion when the required host test already passed on the reviewed snapshot, a test when evidence is missing, or bounded implementation rework for a fresh host-observed failure.

While paused, `suggested_command` prioritizes stale call recovery and eligible automatic budget extensions, then defaults to `roundtable status <ID>`. Both `step` and `status --json` return `halt_action` with a `code`, a recovery `command` (which can be null), and `needs_user`. Report the failure and use `resume` after availability returns. Offer degradation only if `invocation.can_degrade` is true and the user approves. For partial writes or drift during implementation, inspect the diff with `roundtable snapshot <ID> --kind check`. If the user explicitly approves the changes, record that approval as a fresh `USER_INPUT` and use its sequence number in the suggested phase command. The command checks the approved paths before accepting the current snapshot. Stop and report when an edit is out of scope or session state was tampered with. Limits beyond automatic adjustment suggest `override-limit` for user approval. Check the resulting status even when step exits 0.

For example, a partial write can return this action.

```json
{
  "code": "PARTIAL_WRITE_AFTER_FAILURE",
  "command": "roundtable phase RT-20261130-101012-a8c4 implement --user-approved --allow-drift-override --approval-ref <USER_INPUT_SEQ>",
  "needs_user": true,
  "guidance": "Inspect the diff with `roundtable snapshot RT-20261130-101012-a8c4 --kind check`. If the user explicitly approves the changes, record the approval as a new USER_INPUT and use its sequence number in the recovery command."
}
```

Use `--task` for a short instruction written by the host and cite transcript entries by `#seq` when referring to external or participant text. Long tasks may be truncated to make room for transcript updates. A response from an invocation reports this in `task_truncated`.

A failed invocation returns exit 2 and an `invocation.error_type` in stdout JSON. A command exception returns exit 1 and an error in stderr JSON. Use `roundtable status <ID> --watch` from another terminal to follow a long call.

When a CLI fails before its process starts (missing binary, bad interpreter, sandbox denial), the attempt is refunded. `invocation.error_message` and `halt_reason` keep the raw error, and `invocation.remediation_hint` explains what to check. A child that started and then failed is counted and has `remediation_hint: null`.

While a call is recorded in `active_call`, `step --execute` returns `executed: false` and suggests how to inspect or recover the call. See [Interrupted calls](workflows.md#interrupted-calls).

At a pending manual implementation gate, `awaiting_user_approval: true` and `next_turn` identify the user action. An applied automatic gate instead returns `automatic_action` with `executed: true` and `invocation: null`. A held gate can return `automatic_action.action: "blocked"` with a reason. See [Approval modes](workflows.md#approval-modes).

For recipe meetings in `discuss`, `closing_recommendation` reports wrap-up guidance; see [Recipe closing guidance](#recipe-closing-guidance). To check these boundaries on a real host, follow the [real-host smoke checklist](#real-host-smoke-checklist).

An inspection can include the following fields.

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "phase": "discuss",
  "status": "active",
  "awaiting_user_approval": false,
  "suggested_command": "roundtable invoke RT-20261130-101012-a8c4 --participant claude --role participant --mode read-only",
  "executed": false,
  "executed_turn": null,
  "automatic_action": null
}
```

### `roundtable moderator-check` & `roundtable summary`

Evaluate discussion progress/stalls and update `summary.md` with a `#seq` watermark.

```bash
roundtable moderator-check RT-20261130-101012-a8c4 \
  --made-progress true --evidence "Agreed on middleware interface (#4)"
roundtable summary RT-20261130-101012-a8c4 \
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

### `roundtable unblock` & `roundtable decide`

Resolve an active `BLOCK` and record the moderator's `DECISION` with `implementer`, `reviewer` (`reviewer != implementer`), and `allowed_paths`.

See [Role selection](workflows.md#role-selection) and [Multi-reviewer cycles](workflows.md#multi-reviewer-cycles) for assignment policies and verdict handling.

Pass `--lead-proposer <PARTICIPANT>` to record whose proposal was adopted. Omit it for a synthesized decision, which displays `lead_proposer: null` in JSON and `none` in `decision.md`.

```bash
roundtable unblock RT-20261130-101012-a8c4 \
  --block-seq 3 --by moderator --reason "Added memory cap to design (#4)"

roundtable decide RT-20261130-101012-a8c4 \
  --decision-id D-1 \
  --chosen "Token-bucket middleware with bounded LRU map" \
  --rationale "Prevents unbounded memory growth while meeting latency target" \
  --scope "src/middleware/, tests/" \
  --lead-proposer agy --implementer codex --reviewers claude \
  --allowed-path "src/middleware/" --allowed-path "tests/" \
  --risk "Burst traffic may need tuning" --criteria "Unit tests pass"
```

To select reviewers explicitly, pass `--reviewers a,b` or `--reviewers all`. In `decide`, `--reviewers all` requires an implementer and at least one eligible reviewer.

The returned `decision.reviewers_source` indicates an explicit choice (`cli`), policy assignment (`policy`), or no assignment (`none`). See [Multi-reviewer cycles](workflows.md#multi-reviewer-cycles) for defaults and precedence.

```bash
roundtable decide RT-20261130-101012-a8c4 --decision-id D-1 \
  --chosen "..." --rationale "..." --scope "src/" \
  --implementer codex --reviewers claude,agy --allowed-path "src/"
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
    "lead_proposer": "agy",
    "implementer": "codex",
    "reviewers": ["claude"],
    "allowed_paths": ["src/middleware/", "tests/"],
    "recorded_seq": 6
  },
  "warnings": [],
  "awaiting_user_approval": true,
  "suggested_command": "roundtable phase RT-20261130-101012-a8c4 implement --user-approved --approval-ref <USER_INPUT_SEQ>"
}
```

---

## 5. Implementation, Testing, and Independent Review

### `roundtable phase`

Transition between `discuss`, `decide`, `implement`, `review`, `complete`, `paused`, and `aborted`. Manual implementation uses `--user-approved --approval-ref <USER_INPUT_SEQ>`. Both approval modes reject an unresolved block (`UNRESOLVED_BLOCK`), an unrestricted scope (`SCOPE_REQUIRED` in manual and `AUTO_SCOPE_REQUIRED` in auto), or a missing available independent reviewer (`INDEPENDENT_REVIEW_MISSING`). Record a user release with `unblock --by user`.

Use `--allow-dirty` for an explicitly accepted dirty checkout. For in-scope drift, record the user's explicit approval and pass `--allow-drift-override --user-approved --approval-ref <USER_INPUT_SEQ>`. A successful review closeout includes `verdict`. See [Implementation and completion gates](workflows.md#implementation-and-completion-gates).

```bash
roundtable phase RT-20261130-101012-a8c4 implement --user-approved --approval-ref 8
roundtable phase RT-20261130-101012-a8c4 review
roundtable phase RT-20261130-101012-a8c4 complete
```

Sample output (`implement`):

```json
{
  "old_phase": "discuss",
  "new_phase": "implement",
  "status": "active",
  "writer": "codex",
  "work_root": "/path/to/repo"
}
```

### `roundtable snapshot`

Capture or verify a Git snapshot and meeting-only diff (`baseline`, `pre_impl`, `post_impl`, `review_target`, `check`). Host implementers call `--kind post_impl` after editing files.

```bash
roundtable snapshot RT-20261130-101012-a8c4 --kind post_impl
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

### `roundtable run-test`

`run-test` takes a required `--command`, an optional `--timeout` in seconds, and an explicit `--shell` opt-in. It records a host-observed test for a snapshot. See [Host test execution](security.md#host-test-execution) and [Implementation and completion gates](workflows.md#implementation-and-completion-gates).

`run-test` has no deadline by default. Use `--timeout` for one run. Standard output reports the test excerpt once in `test.output_excerpt` and returns the transcript entry sequence as `entry_seq`. A timed-out test records the tails of stdout and stderr in the excerpt.

```bash
roundtable run-test RT-20261130-101012-a8c4 \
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
  },
  "entry_seq": 15
}
```

### `roundtable record-review`

For the session above where `claude` is the designated reviewer, run the independent reviewer via `roundtable invoke`:

```bash
roundtable invoke RT-20261130-101012-a8c4 \
  --participant claude --role reviewer --mode read-only \
  --snapshot-id 460e87d350d49a4e --task "Review snapshot 460e87d350d49a4e"
```

To record a structured review verdict directly against a snapshot (for example, in tests or manual overrides for a designated participant reviewer):

```bash
roundtable record-review RT-20261130-101012-a8c4 \
  --reviewer claude --verdict APPROVE --snapshot-id 460e87d350d49a4e \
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
    "reviewers": ["claude"],
    "verdict": "APPROVE",
    "approved_snapshot_id": "460e87d350d49a4e"
  }
}
```

---

## 6. Monitoring, Viewing & Export (`roundtable`)

### `roundtable status`

Pure read-only status, live sub-CLI activity, budgets, and token usage. Safe to run from another terminal while a call is in flight. Watch mode polls every second and prints the first snapshot, substantive changes, and a heartbeat after 30 seconds without output.

```bash
roundtable status --repo /path/to/repo --watch
roundtable status RT-20261130-101012-a8c4 --json
```

Sample output (`--json` excerpt):

```json
{
  "session_id": "RT-20261130-101012-a8c4",
  "host": "agy",
  "phase": "review",
  "status": "active",
  "profile": "balanced",
  "participant_models": {"codex": "gpt-5.4"},
  "participant_efforts": {"codex": "medium", "claude": "high"}
}
```

### `roundtable view`

Read-only viewer for repository session lists, transcripts, summaries, decisions, and reviews.

```bash
roundtable view --repo /path/to/repo --list
roundtable view RT-20261130-101012-a8c4 --tail 5
roundtable view RT-20261130-101012-a8c4 --summary
roundtable view RT-20261130-101012-a8c4 --decision
roundtable view RT-20261130-101012-a8c4 --review
roundtable view RT-20261130-101012-a8c4 --all --tail 10 --json
```

Sample output (`--list`):

```text
RT-20261130-101012-a8c4  active/review  Add rate limiter
```

### `roundtable export`

Write redacted Markdown copies (`transcript.md`, `summary.md`, `decision.md`, `review.md`) into `<repo>/.roundtable/` with a self-ignoring `*` `.gitignore`. The default destination is `.roundtable/sessions/<ID>/`. Pass `--out` to choose a different subdirectory of `.roundtable/` for one export.

```bash
roundtable export RT-20261130-101012-a8c4
roundtable export RT-20261130-101012-a8c4 --out .roundtable/archive/demo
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

## 7. Degrade, Limit Override & Recovery (`roundtable`)

### `roundtable degrade` & `roundtable restore`

Drop a failed sub-CLI into 2-way mode after reporting the exact error and getting user confirmation, or restore it once access recovers.

```bash
roundtable degrade RT-20261130-101012-a8c4 \
  --drop claude --reason "QUOTA_EXCEEDED" --user-approved
roundtable restore RT-20261130-101012-a8c4 \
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

### `roundtable override-limit`

Adjust one numeric operational limit during a session with `--user-approved`. See [Approval modes](workflows.md#approval-modes) for automatic limits.

```bash
roundtable override-limit RT-20261130-101012-a8c4 \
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

### `roundtable recover` & `roundtable replace-session`

`recover` repairs torn JSONL or reconciles an interrupted call. `replace-session` replaces a lost native session thread. See [Interrupted calls](workflows.md#interrupted-calls) and [Delta delivery](workflows.md#delta-delivery).

If a write pauses with `SESSION_STATE_TAMPERED`, inspect the `session-tampered-*` diagnostics and ask the user how to proceed before resuming writes.

```bash
roundtable recover RT-20261130-101012-a8c4
roundtable replace-session RT-20261130-101012-a8c4 \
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
