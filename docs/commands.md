# Command Reference

Roundtable runs from the user-space CLI (`roundtable`, installed at `~/.local/bin/roundtable` -> `~/.local/bin/.roundtable/roundtable-<ver>-<sha>.pyz`). Installed skill directories contain only Markdown documentation (zero executable scripts). The checkout provides bootstrap and development wrappers under `roundtable/scripts/` and `scripts/dev_sync.sh`.

Participants follow the primary language of the meeting agenda and user messages. The examples below show CLI inputs and outputs matching the command parsers.

## Profiles & Budgets

| Profile | Total Calls | Discussion Calls | Moderator Checks | Revisions | No-Progress Limit | Active Time | Per-Call Timeout | Prompt Cap |
| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | ---: |
| `fast` | 18 | 8 | 6 | 2 | 2 | 15 min | 3 min | 24 KiB |
| `balanced` (default) | 36 | 18 | 10 | 3 | 3 | 45 min | 8 min | 32 KiB |
| `deep` | 54 | 28 | 15 | 4 | 3 | 75 min | 10 min | 32 KiB |

Warnings emit once at 80% of each numeric budget. Optional per-sub-CLI token caps (`--token-budget claude:50000:strict` or `[token_budgets.*]`) apply uniformly to all configured participants and block the next call once reported usage reaches the cap.

## Session approval policy

Meetings use manual approval by default. A user can opt in to bounded approval for the first implementation, extra total time, extra total calls, or any combination of these. Set the grants on `init` for that meeting.

```bash
roundtable init --repo . --title "CSV export" --agenda "Implement CSV export" \
  --host codex --mode full --approval-policy auto \
  --auto-implement-path src/export/ --auto-implement-path tests/export/ \
  --max-total-calls 30 --auto-max-total-calls 50 \
  --max-total-seconds 1800 --auto-max-total-seconds 3600
```

- `--auto-implement-path` is repeatable and requires `full` mode. Specify a file or directory relative to the repository root. Auto implementation requires a clean checkout that matches the checkout at `init`, an independent reviewer, and a decision with nonempty paths within the grant.
- `--auto-max-total-calls` and `--auto-max-total-seconds` must exceed their effective starting limits. Both are cumulative ceilings. The host can request an increase only once the corresponding starting or extended limit is exhausted.
- `decide`, `step`, and `status --json` report `approval_candidates`. In an eligible candidate, `suggested_command` provides the action and its bound. The host chooses whether to proceed, includes its reason, and uses `phase implement --use-preapproval --decision-ref <DECISION_SEQ>` or `override-limit --use-preapproval`. The runtime checks the conditions again under the session lock.
- User input received after a session grant was used to approve implementation holds the next write. The host reviews the new input, records the user's explicit approval as `USER_INPUT`, and runs `roundtable phase <ID> implement --user-approved --approval-ref <USER_INPUT_SEQ>` to release the hold for the same decision.
- If `record` returns `CALL_IN_PROGRESS` during a write invocation, keep the input in the host conversation. Let the invocation return, then record the input as `USER_INPUT` before launching another write. Use the approval command above after the user explicitly approves proceeding.
- Plans with unclear scope or risky side effects go to the user's native choice tool. Host tool policies such as Codex Full Access or Claude Auto govern the tools themselves. The meeting grants come from the user's explicit `init` choices and are recorded with each use.

Opt-in meetings use state schema v5. Runtimes supporting only older schemas cannot open those meetings. Manual meetings retain their existing schema, including v4 when they use parallel rounds.

## Workflow Recipes (`--recipe`)

Built-in Tier 1 recipes bundle common read-only workflows for `roundtable init --recipe <name>` and `roundtable config show --recipe <name>`. Precedence is `CLI flags > --recipe > environment variables > repo .roundtable.toml > user config.toml > profile/defaults`, while preserving all repository trust and budget clamping rules.

See [Workflow Details](workflows.md) for meeting handoffs, opening rounds, role selection, and completion gates.

| Recipe | Overrides | Summary |
| --- | --- | --- |
| `review` | `defaults.mode = "review"` | Standalone independent review against `HEAD` by default (includes uncommitted and untracked files in Git; pass `--base <ref>` for a branch diff). |
| `plan` | `defaults.mode = "plan"` | Read-only design and architecture alignment ending in a `DECISION` with proposed `allowed_paths`. |
| `brainstorm` | `defaults.mode = "discuss"`, `defaults.profile = "fast"` | Fast read-only discussion reusing the `fast` 8-call discussion cap for exploring options and trade-offs. |

### Recipe closing guidance

During the `discuss` phase of a recipe meeting, `roundtable step` adds a read-only `closing_recommendation` object (otherwise `null`). It never changes the session; the host decides whether to run the suggested commands.

| `stage` | Trigger | `should_close` |
| --- | --- | --- |
| `deferred` | A trigger below fired, but an unresolved `BLOCK`, an unanswered targeted `QUESTION`, or an in-flight call remains, or the session changed while it was being read (step again). `deferred_reason`, `unresolved_blocks`, and `unresolved_questions` list what to settle first. | `false` |
| `ready_to_close` | All active participants signalled `AGREE`/`PASS`/`CONSENSUS` since the last substantive entry, the stall limit was reached, or a discussion/call/time budget is exhausted. | `true` |
| `wrap_up_soon` | Any discussion/call/time budget reached 80%. | `false` |

Priority is `deferred > ready_to_close > wrap_up_soon`. A `QUESTION` counts as answered only when its addressee records an entry after the question whose `reply_to` is the question's `#seq`. Entries recorded before the question and a `PASS` without `reply_to` do not answer it. A question addressed to the user is answered only by a later `USER_INPUT`, so a user `PASS` leaves it open. Record the answer with `roundtable record <ID> --speaker user --role user --type USER_INPUT --reply-to <QUESTION_SEQ> ...`. Clear a `BLOCK` with `roundtable unblock`.

The object also carries `template_sections` (the closing summary or decision outline), `suggested_closing_commands`, and `handoff_hint`:

| Recipe | `template_sections` | Closing commands |
| --- | --- | --- |
| `brainstorm` | `options`, `trade_offs`, `priorities`, `validation_questions` | `roundtable summary`, then `roundtable phase <ID> complete` |
| `plan` | `chosen_option`, `rationale`, `scope`, `allowed_paths`, `acceptance_criteria` | `roundtable decide` with `--decision-id`, `--chosen`, `--rationale`, `--scope`, `--allowed-path`, `--criteria`, then `roundtable phase <ID> complete` |
| `review` | `verdict`, `snapshot_id`, `findings`, `unverified_scope` | Metadata only. No closing recommendation is produced, even when `--mode discuss` overrides the recipe mode. Review sessions close through `record-review` outside the `discuss` phase. |

If `--mode full` overrides the recipe mode, record `decide` with `--implementer`/`--reviewer` first. Apply the [session approval policy](#session-approval-policy) before entering implementation. For manual approval, record the user's confirmation as `USER_INPUT` after `decide` and pass its sequence via `phase <ID> implement --user-approved --approval-ref <USER_INPUT_SEQ>`. Once an unapproved full-mode decision is recorded, `step` suppresses `closing_recommendation` and reports the implementation gate. Follow `handoff_hint` to carry a completed read-only result into the next meeting.

---

## 1. Environment & Installation Wrappers

### `verify_env.sh`

Check local tools, CLI capability flags, state directory validity, write access, auth status, and optional live `--smoke` checks for sub-CLIs. The source diagnostic starts Python 3.10+ from `/usr/bin`, `/usr/local/bin`, or `/opt/homebrew/bin` after resolving its path against the repository boundary. Live smoke checks reuse the Git and CLI executable paths approved for the target repository.

```bash
./roundtable/scripts/verify_env.sh --host agy --participants agy,codex,claude --repo /path/to/repo
./roundtable/scripts/verify_env.sh --host codex --no-auth
./roundtable/scripts/verify_env.sh --host agy --smoke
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

`verify_env.sh --smoke` sends one schema-checked call to each sub-CLI in a temporary Git repository. Before relying on a new host, sandbox, or CLI version, also run this checklist on a disposable meeting in the real host:

1. **Environment**: `./roundtable/scripts/verify_env.sh --host <HOST> --participants <LIST> --repo <REPO> --smoke` reports `[OK]` for every tool, auth check, and smoke call.
2. **First call**: `init` a throwaway `brainstorm` meeting and run `roundtable step <ID>` without `--execute`, then run `roundtable step <ID> --execute` and confirm `executed: true`, `invocation.ok: true`, and that `roundtable status <ID>` shows the recorded statement.
3. **Resume**: Keep running `roundtable step <ID> --execute` (handling any host/moderator turns via `suggested_command`) until the same sub-CLI speaks again. Confirm the second call resumes that participant's native CLI session instead of starting a new one, and that no `SESSION_NOT_FOUND` or `needs_recovery` is reported.
4. **Launch failure**: Wait until `next_turn` names the sub-CLI under test, then point it at a missing binary (for example `ROUNDTABLE_CODEX_BIN=/nonexistent` when Codex is next) and run `step --execute`. Confirm exit 2, `invocation.error_type: CLI_UNAVAILABLE`, a `remediation_hint`, and unchanged call counters. Restore the binary, run `roundtable resume <ID>`, and step again. Confirm the turn is recorded exactly once.
5. **Interrupted call**: Use a fresh disposable meeting or make sure the current meeting has enough calls left for both checks and any intervening turns.
   - **Clean interrupt**: Press Ctrl-C once during a running `step --execute`. The engine handles the interrupt itself. Confirm `roundtable status <ID>` shows no current call and the next `step` suggests the normal next action, not `recover`.
   - **Stale call**: Terminate both the host command and the child CLI abruptly (for example `kill -9` both PIDs, or close the terminal) so the `active_call` record is left behind. Confirm `step` reports `executed: false` and suggests `roundtable recover <ID>` only after both the child `pid` and the `host_pid` are gone. Before that, it suggests `roundtable status <ID>`. Run `recover` and confirm `active_call` is cleared without a duplicate transcript entry.
6. **Multi-turn approval continuity**:
   - **Active `full` meeting**: Record a `DECISION`, present the approval prompt naming the session ID and next `roundtable phase <ID> implement --user-approved --approval-ref <USER_INPUT_SEQ>` command, then reply with a plain approval (without the skill name) — and on Codex, also test replying with `$roundtable`. Confirm the host records `USER_INPUT`, enters `phase implement`, runs `run-test`, and reaches independent review in the same session rather than editing solo.
   - **Read-only recipe handoff**: Complete a `plan` or `brainstorm` meeting, then approve proceeding with the proposal. Confirm the host starts a new `full`-mode (or `--recipe plan`) Roundtable meeting seeded with the approved scope rather than bypassing Roundtable.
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
- **Codex sandbox**: without a Windows sandbox backend, `codex exec` rejects every shell command (`blocked by policy`), so a Codex participant cannot read the repository or run anything. Roundtable never picks a backend for you, because Codex can load one from sources Roundtable cannot see (`config.toml`, trusted project configs, `%ProgramData%\OpenAI\Codex`, or cloud-managed settings), and a command-line override would replace it. Choose one of these once: set `[windows] sandbox = "unelevated"` in the Codex `config.toml` (needs no administrator setup), or run `roundtable config set cli.codex_windows_sandbox unelevated --user` to have Roundtable pass `-c windows.sandbox=unelevated` to every Codex call. Use `elevated` only after `codex sandbox setup --elevated` has provisioned it. The `-s` policy (`read-only` or `workspace-write`) is unchanged either way. When neither is set, and Codex's own tool-router log on stderr shows a command refused with `rejected: blocked by policy` while no shell command started during the call, the invocation result, successful or failed, carries a `WINDOWS_SANDBOX_UNSET` warning. This warning is a best-effort hint based on Codex's log text (verified against codex-cli 0.172.0 and 0.173.0), not a guarantee: a model answer that only quotes the phrase does not trigger it, and a future Codex log format may stop triggering it. The value must be exactly `unelevated` or `elevated` (surrounding spaces are ignored) in both the user config and `ROUNDTABLE_CODEX_WINDOWS_SANDBOX`. Any other value is rejected by `roundtable config`, and a Codex call fails before launch with the same error, on every platform. The setting is ignored outside native Windows.
- **Git Bash launcher**: `roundtable verify --self` also checks that the extensionless Git Bash launcher selects the same archive and Python as `roundtable.cmd` (`GIT_BASH_LAUNCHER_MISMATCH`). Re-run the installer to repair it.
- **Mechanisms**: the shared policies below are implemented with Windows primitives. Privacy uses the owner SID and a protected DACL, containment uses Job Objects, locks use `msvcrt` in `%LOCALAPPDATA%\roundtable\locks`, and private temp files live in `%LOCALAPPDATA%\roundtable\tmp`. Link checks treat every reparse point (symlink or junction) as a link, because Python's `Path.is_symlink()` is false for junctions. Without `dir_fd`, traversal checks are path-based (`lstat`, open, identity re-check). A same-user process that swaps a junction between those steps is a residual risk that the POSIX descriptor walk does not have.

### Platform policy (POSIX and Windows)

These rules are identical on Linux, macOS, or WSL, and on native Windows. The parenthesised notes name the platform mechanism, which is the only difference.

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
- **State privacy**: every state root, whether the repository's `.roundtable-tmp`, the default XDG/home location, or a `storage.state_dir` or `ROUNDTABLE_STATE_DIR` override, must be a real directory that is private to you. Its `sessions` and `locks` directories must be private too. (POSIX: owned by you, no group or other permission bits. Windows: owned by you, with a protected DACL that grants access only to you, `SYSTEM`, and `Administrators`, and children that only inherit from it.) `roundtable init` creates a missing root privately. It repairs an existing root and everything inside it only when the root is Roundtable's own (a valid ignore marker, or nothing but `sessions`/`locks`) and owned by you. On Windows, a root owned by `Administrators`, which is what an elevated shell leaves, can also be repaired. Every other command fails closed with `UNSAFE_REPO_STATE_DIR` or `UNSAFE_STATE_DIR`, and ordinary writes never change permissions.
- **Session access**: every command resolves sessions through one non-mutating check, including read-only `status`, `view`, `list`, and each `status --watch` refresh. The check refuses a configured (unresolved) state root that is a link or not private, and a link or non-private directory at `sessions` or the session directory. It is never cached, so a long-running watch notices changes. Listings classify entries with `lstat` and never follow a linked session directory. A non-private session appears only as `unsafe` and is not read.
- **Tests (`run-test`)**: the command is split into argv (POSIX `shlex` rules; Windows CreateProcess quoting rules). A bare program name resolves only from absolute `PATH` entries, never the repository or a relative entry. An explicit path resolves relative to the work root and is launched exactly as written. Paths containing `..` are refused (`UNSAFE_RELATIVE_BINARY`), so name an external executable by its direct absolute path. In argv mode the program can never come from inside the repository (`TEST_COMMAND_IN_REPO`), so a repository `pytest.bat`, a repository test script, or a repository `.venv` interpreter is refused. Pass `--shell` to run a repository script through the system shell on purpose. (Windows also rejects drive-relative paths such as `C:tool`.)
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

Report the installed runtime version, `cli_api` contract version, supported `state_schema` range, `speech_act_schema` version, and feature flags. Thin skills run this first and fail closed if `cli_api` major does not match.

```bash
roundtable capabilities --json
```

Sample output:

```json
{
  "runtime_version": "0.3.0",
  "cli_api": 1,
  "state_schema": { "min": 3, "max": 5 },
  "speech_act_schema": 1,
  "features": ["thin-skill", "immutable-zipapp", "capabilities-v1", "runtime-driven-step", "state-schema-gate", "self-verify", "self-rollback", "recipes-tier1", "agy-subcli-parity", "per-cli-environment", "session-preapproval"],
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

`ok` is false only for confirmed `denied`, `missing`, or `error` entries. Socket results describe only the host process. They do not prove DNS, proxy, TLS, provider reachability, login, quota, or access inside a participant's own sandbox, which are listed under `unverified`. Without `--self`, the output contains only the host-access result. Passing both flags returns `{"ok", "self", "host_access"}`. `verify --self` alone is unchanged.

When a participant call hits `TIMEOUT`, the error type stays `TIMEOUT` and partial stdout is discarded. The stderr captured before the process tree was killed is redacted over the whole capture. An unterminated private key block, cut off by the kill or by the 64 KiB capture cap, is removed from its `BEGIN` marker to the end. Control characters are then removed, and the text is trimmed to its last 2048 characters. It is returned as `stderr_redacted` and written to the private `invoke-error-<participant>` diagnostic log. When stderr matches a known marker, `timeout_hint` (`PERMISSION_DENIED`, `NETWORK_ERROR`, `AUTH_EXPIRED`, `QUOTA_EXCEEDED`) is set and appended to the error message. Attempt accounting, refunds, and cursor preservation are unchanged.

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

### Source Checkout Wrappers (`roundtable/scripts/*.sh`)

For source checkout workflows, `meeting.sh`, `config.sh`, `invoke.sh`, `status.sh`, `view.sh`, and `verify_env.sh` remain in `roundtable/scripts/` as isolated `python3 -I -B` shims. They are never copied into installed skill directories, and executing a runtime located inside the target repository is refused unless `ROUNDTABLE_DEV=1` is set.

---

## 2. Configuration Commands (`roundtable config`)

`roundtable config <subcommand>` manages user and repository configuration. It is refused when `ROUNDTABLE_SUBCLI=1`.

### Project-local state (default in Git repositories)

Inside a Git repository, Roundtable defaults to `<repo>/.roundtable-tmp` for live session state and locks when neither `ROUNDTABLE_STATE_DIR` nor user `storage.state_dir` is set. Outside Git, state falls back to `$XDG_STATE_HOME/roundtable` or `~/.local/state/roundtable`.

To override back to global/external storage, configure `storage.state_dir` in `~/.config/roundtable/config.toml` or export `ROUNDTABLE_STATE_DIR`:

```bash
roundtable config set storage.state_dir ~/.local/state/roundtable
# Or per-shell:
export ROUNDTABLE_STATE_DIR="$HOME/.local/state/roundtable"
```

Roundtable creates `<repo>/.roundtable-tmp` with private permissions (`0700`) and its own `.gitignore` (`*`) on meeting initialization. Git and Roundtable snapshots ignore the directory. Setup previews leave the filesystem untouched and report `state_dir.writable` in `--setup --json`.

Project-local state supports discussion, planning, review, and full meetings. `.roundtable-tmp` is forbidden in `allowed_paths`, and write turns verify immutable session artifacts before committing. Git cleanup with `git clean -x` can remove ignored state.

### Per-CLI environment settings

Set `cli.agy_env`, `cli.codex_env`, or `cli.claude_env` in the Roundtable user config at `~/.config/roundtable/config.toml`. Each list contains literal `NAME=value` strings (Roundtable passes values as-is without `~` or shell expansion). Roundtable overlays them on the inherited environment for that CLI's subprocess. The interactive host and commands started outside Roundtable keep their own environment.

```toml
[cli]
codex_env = ["CODEX_HOME=D:/workspace/codex_auth"]
# claude_env = ["CLAUDE_CONFIG_DIR=/path/to/claude-config"]
# agy_env = ["TZ=UTC"]
```

To set a single assignment from the command line, use `roundtable config set cli.codex_env 'CODEX_HOME=D:/workspace/codex_auth'`. Use a TOML string array for multiple assignments. An empty value such as `NAME=` sets an empty environment value. Omit the key or use `roundtable config unset cli.codex_env` to restore inheritance. Roundtable rejects duplicate names, protected runtime variables, and credential-like names or values. These keys are available in the user config only.

Create the Codex directory before using it and sign in through the official CLI with the same `CODEX_HOME`. Use an absolute path so direct login and Roundtable runs use the same directory from any project. Start a fresh meeting when moving to a Codex directory that lacks the previous native sessions. [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables#core-locations) · [Codex credential storage](https://learn.chatgpt.com/docs/auth#credential-storage)

### `config init`

Create a commented TOML template at `~/.config/roundtable/config.toml` (or `<repo>/.roundtable.toml` with `--repo`). Untouched files contribute zero overrides.

```bash
roundtable config init --user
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

Use `--setup` for a read-only preview of `defaults.blind_rounds`, `defaults.cross_implement`, `defaults.review_policy`, `defaults.profile`, and `defaults.mode`. It defaults to the current project's root and uses the same repository trust rules as `roundtable init`. Pass `--no-repo-config` to skip the repo layer or `--trust-repo-config` to opt into allowed trusted overrides.

With `--json`, each entry in `settings` has `value`, `source`, `recommended`, `description`, and either `choices` or `min` and `max`. The first four keys are `durable_setup_keys`. Pass `--recipe review|plan|brainstorm` to preview a recipe. `recipe_overrides` lists setup keys changed for that meeting, and `base_settings` shows the recipe-free values and sources for future plain meetings. Check `state_dir.writable` and `repo_skipped` when preparing the meeting.

1. When `first_global_run` is true, there is no user config file. Show the four recommended durable settings and their descriptions. Use `init` flags for this meeting, `config init --user` and `config set <key> <value> --user` for future plain meetings across repositories, or `config init --repo <path>` and `config set <key> <value> --repo <path>` for future plain meetings in this repository. Initialize only missing templates and save only selected settings. `persistence_note` explains the save scopes.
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

Validate and update one key in place while preserving all comments and formatting. `--user` selects the user config, which is also the default for `config init`, `set`, and `unset`. `--repo [<path>]` selects `<repo>/.roundtable.toml` for future plain meetings in that repository. These flags are mutually exclusive. Recipes (`review`, `plan`, `brainstorm`) are invocation-only. During first-meeting setup, persist `defaults.mode` only on an explicit request for future plain meetings.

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
roundtable config unset models.codex --user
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

Set `--blind-rounds N` to override `defaults.blind_rounds` for this meeting. The default is one round and the range is 0 to 4. With a positive count, the number of rounds multiplied by the configured roster size must be strictly below `max_discussion_calls`. Review mode disables blind discussion rounds.

Use `--cross-implement off|prefer` to override `defaults.cross_implement` for this session. The default is `prefer`. Set it in user or repository configuration for future sessions.

Use `--review-policy single|all` to override `defaults.review_policy` for this session. With `single` (the default), designate an independent reviewer using `--reviewer`. With `all`, a standalone review assigns all configured participants if reviewer flags are omitted. Explicit `--reviewer` and `--reviewers` choices take precedence. The JSON result includes `review_policy` and `reviewers_source` (`cli`, `policy`, or `none`).

Use `--host-conversation <ID>` at init or resume to bind the host conversation. Other init options include `--model <CLI>:<MODEL>`, `--effort <CLI>:<LEVEL>`, `--excerpt`, `--excerpt-file`, `--id`, `--max-*`, `--token-budget <cli:max[:strict]>`, `--trust-repo-config`, and `--no-repo-config`. See the configuration commands above for persistent defaults.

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
  "cross_implement": "prefer",
  "review_policy": "single",
  "reviewers": [],
  "reviewers_source": "none",
  "participant_models": {"codex": "gpt-5.4"},
  "participant_efforts": {"codex": "medium", "claude": "high"},
  "baseline_snapshot_id": "28fbe63465132128",
  "phase": "discuss",
  "status": "active",
  "repo_config_applied": [],
  "repo_config_skipped": []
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

Pause a session (stopping its active runtime clock) or resume a paused session with the same host. Use `--host-conversation` to bind a conversation for any host. Replacing an existing conversation binding requires `--force-rebind`.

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

During a blind opening round, `step` selects active participants who have yet to submit. Participants receive transcript and knowledge only through the round's starting cutoffs. The first round also includes host knowledge saved before the first call is reserved. A safety block or user intervention ends blind discussion immediately, and summary writes are available after blind discussion ends.

The default `.roundtable-tmp/` location is inside the workspace. The prompt prohibits reading it, and the delivery barrier governs runtime prompts. For filesystem isolation, use a `storage.state_dir` or `ROUNDTABLE_STATE_DIR` outside the repository that the participant sandbox cannot read.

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

Compute the next speaker using the dynamic priority queue (user directives -> blocks -> interrupts -> direct questions/challenges -> tool requests -> follow-up).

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

Use `step --execute` for one turn of the host's discussion loop. It runs the next sub-CLI turn or suggests an action for the host. Without `--execute` it only inspects the session.

```bash
roundtable step RT-20261130-101012-a8c4
roundtable step RT-20261130-101012-a8c4 --execute --task "Respond to #2"
```

`executed_turn` describes the turn that step attempted. `next_turn` and `suggested_command` describe the resulting state. The interactive host handles any `REQUEST_TOOL` (`next_speaker: "host"`) and moderator actions (`next_speaker: "moderator"`) before stepping again.

Use `--task` for a short instruction written by the host and cite transcript entries by `#seq` when referring to external or participant text. Long tasks may be truncated to make room for transcript updates. A response from an invocation reports this in `task_truncated`.

A failed invocation returns exit 2 and an `invocation.error_type` in stdout JSON. A command exception returns exit 1 and an error in stderr JSON. A paused session suggests `roundtable status`. Use `roundtable status <ID> --watch` from another terminal to follow a long call.

When a CLI fails before its process starts (missing binary, bad interpreter, sandbox denial), the attempt is refunded. `invocation.error_message` and `halt_reason` keep the raw error, and `invocation.remediation_hint` explains what to check. A child that started and then failed is counted and has `remediation_hint: null`.

While a call is recorded in `active_call`, `step --execute` never starts a second call and reports `executed: false`. If the call's process or owning host is still alive, `suggested_command` is `roundtable status <ID>`. If the child pid is dead and its `host_pid` is missing, dead, or the current process, the call is stale and `suggested_command` is `roundtable recover <ID>`.

When an active `full`-mode meeting has an unapproved `DECISION` (with an active `implementer`, no unresolved `BLOCK`, and no newer priority-1 `USER_DIRECTIVE`), `step` reports `awaiting_user_approval: true`, routes `next_turn` to `user`, skips participant execution on `--execute` (`executed: false`), and sets `suggested_command` to `roundtable phase <ID> implement --user-approved --approval-ref <USER_INPUT_SEQ>`.

For recipe meetings in `discuss`, `closing_recommendation` reports wrap-up guidance; see [Recipe closing guidance](#recipe-closing-guidance). To check these boundaries on a real host, follow the [real-host smoke checklist](#real-host-smoke-checklist).

#### Parallel discussion rounds (opt-in)

```bash
roundtable step RT-20261130-101012-a8c4 --execute --parallel-round --briefing-file round1.md
roundtable step RT-20261130-101012-a8c4 --execute --parallel-round --retry-round
```

`--parallel-round` runs one read-only discussion round. Every active participant gets the same moderator briefing (`--briefing` or `--briefing-file`, `-` for stdin), and the calls run concurrently. One command runs one round. Between rounds, the host summarizes the committed replies into the next briefing. Sequential `step` stays the default.

- **Gates.** A round starts only in an active `discuss` phase outside `review` mode. There must be no running or stale call, no unresolved `BLOCK`, no queued host or user action, and no pending approval, convergence, or stall turn. The first parallel round replaces a sequential blind opening only if that opening has not started. A rejected round returns `parallel_round.rejected: true` with an `error_type` (exit 1) before anything is reserved or launched. Examples: `BRIEFING_REQUIRED`, `BRIEFING_DOES_NOT_FIT`, `BATCH_EXCEEDS_BUDGET`, `MEETING_GATE`, `PENDING_HOST_ACTION`.
- **Frozen view.** At reservation, the round freezes the briefing (after secret redaction) and the transcript and knowledge cutoffs. Every prompt must carry the whole briefing within `max_input_bytes`. Replies from the same round stay hidden until the round commits. Each participant keeps its own native session, model, effort, and cursors.
- **Budget.** The round reserves every member's call and discussion budget at once, or nothing. Members share one per-call timeout bounded by the remaining meeting time.
- **Commit.** After every member finishes, replies commit in roster order, not arrival order. Any entry recorded after the cutoff, such as `USER_INPUT` or a host action, discards all staged replies. A committed `BLOCK` discards the replies that would commit after it. Every launched call is counted once, discarded replies included, and their native sessions are marked for recovery. A call that never launched is refunded.
- **Partial rounds.** When a member fails, its cursor stays where it was and the round stays `open`. `--retry-round` reruns only the missing members, using the same briefing and cutoffs. If anything was recorded after the cutoff, the retry is refused with `ROUND_STALE`, which closes the round. Starting a new round with a new briefing closes an open round as `superseded`.
- **Exit codes.** 0 when every member commits, 2 for a partial or failed round, 1 for a rejected request.
- **Leaving the round.** A real sequential `invoke` or `step --execute` closes an open round (`sequential_call`), even if that call fails, so `--retry-round` cannot reuse a native session that may have seen newer context. An unanswered user-addressed `QUESTION` blocks new rounds and retries until a `USER_INPUT --reply-to` answers it. A parallel reply consumes a queued request only if the request's full text reached the participant. That means either the reply's own prompt carried it, or an earlier round delivered it to the same native session (later rounds no longer repeat it in the delta). An eligible `reply_to` chooses which request is consumed. A truncated snippet or an omitted entry stays pending. A replaced or recovered native session does not inherit earlier deliveries.
- **Crashes.** If a host dies mid-round, host commands that add transcript entries (such as `record`, `decide`, `degrade`, and `restore`) refuse with `RECOVERY_REQUIRED` until `roundtable recover <ID>` replays committed effects such as a `BLOCK`. Recovery refunds a slot only if no launch intent was saved. A slot that recorded intent but no PID is charged as an interrupted launch. On POSIX, each member starts as an isolated Python stub, which execs the provider CLI only after its PID is saved and the round deadline is confirmed. If the host dies first, the stub exits without starting the CLI. Recovery also waits while any process in a saved process group is still running, even after the group leader has exited. On Windows, the kill-on-close Job Object provides this containment.
- **Isolation.** `step` and `next-turn` are host-only, like `status` and `view`, because their output can show same-round replies. The runtime does not sandbox the filesystem. A participant that can read the state directory can still read peer replies, so configure an external `storage.state_dir` that the participant sandbox cannot access.
- **State.** The first reserved round promotes a v3 session to v4. A v5 pre-approval session keeps v5. While a round runs, `status` shows its slots, and phase changes, `invoke`, and tests are refused. Ctrl-C stops every member, discards their replies, and settles their charges. After a crash, `roundtable recover <ID>` reconciles each slot by invocation ID and never relaunches one.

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
  "closing_recommendation": null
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

Pass `--lead-proposer <PARTICIPANT>` when adopting one participant's proposal. The participant must belong to the session roster and may have been degraded since proposing the option. Omit the flag for a synthesized decision. The JSON field `lead_proposer` will be `null` and `decision.md` will display `none`.

- With three or more active participants and `cross_implement=prefer`, prefer an implementer other than the lead proposer. If they are the same participant, `decide` records the decision and returns a string beginning with `CROSS_IMPLEMENT_ADVISORY:` in `warnings`.
- With two active participants, prioritize independent review for `phase complete`. Assign the lead proposer to implement if active, and the other participant to review. If the lead proposer is degraded, keep the attribution and assign implementation and review to the two active participants.

`warnings` is an empty list whenever the advisory does not apply, including when the policy is `off` or only two participants are active.

```bash
roundtable unblock RT-20261130-101012-a8c4 \
  --block-seq 3 --by moderator --reason "Added memory cap to design (#4)"

roundtable decide RT-20261130-101012-a8c4 \
  --decision-id D-1 \
  --chosen "Token-bucket middleware with bounded LRU map" \
  --rationale "Prevents unbounded memory growth while meeting latency target" \
  --scope "src/middleware/, tests/" \
  --lead-proposer agy --implementer codex --reviewer claude \
  --allowed-path "src/middleware/" --allowed-path "tests/" \
  --risk "Burst traffic may need tuning" --criteria "Unit tests pass"
```

Repeat `--reviewer`, or pass `--reviewers all` (every active participant except the implementer) or `--reviewers a,b`. Duplicates, the implementer, and degraded participants are rejected. `init --mode review` accepts the same options.

With `review_policy=all` and an implementer set, omit reviewer flags to assign all eligible reviewers automatically. The policy leaves the list empty when no one is eligible. Explicit flags take precedence, and explicit `--reviewers all` requires an implementer and at least one eligible reviewer for `decide`. The returned `decision.reviewers_source` indicates an explicit choice (`cli`), policy assignment (`policy`), or absence of an assignment (`none`).

```bash
roundtable decide RT-20261130-101012-a8c4 --decision-id D-1 \
  --chosen "..." --rationale "..." --scope "src/" \
  --implementer codex --reviewer claude --reviewer agy --allowed-path "src/"
```

Multi-reviewer review cycles (state schema v3):

- A cycle opens on `implement -> review` (or the first review entry for a decision). It is keyed by
  `(decision.recorded_seq, snapshot_id, review_cycle)`; history is the single source of truth.
- Reviewers are scheduled one at a time (sequential blind review). Peer verdicts from the same
  open cycle are hidden from later reviewers' prompts and knowledge deltas.
- Aggregate priority is `REDESIGN > REQUEST_CHANGES > PENDING > APPROVE`. REDESIGN closes the
  cycle early. REQUEST_CHANGES is charged to `revisions_used` once per cycle, after every reviewer
  has submitted, and the implementer handoff carries every finding of that cycle.
- `phase complete` requires APPROVE from every designated reviewer on the same snapshot, with the
  worktree still at that snapshot. Full mode also requires a passing host-observed `run-test` on
  that snapshot. Standalone `--mode review` sessions with designated reviewers need unanimous
  approval and an unchanged snapshot, but no `run-test`, because they never edit code. If every
  designated reviewer of a standalone review was degraded before submitting, `phase complete`
  fails with `REVIEWERS_DEGRADED` unless `--user-approved` is passed.
- Only `role=reviewer` invocations may submit a review verdict (`REVIEW_ROLE_REQUIRED`). Blind
  filtering applies to every reviewer still pending in the open cycle, whatever role they are
  invoked with. Recovery prompts in that state skip the summary and its watermark.
- `snapshot --kind review_target`, `phase review` re-entry on a different snapshot, and `decide`
  fail with `REVIEW_CYCLE_OPEN` while the current cycle holds verdicts (`decide` is allowed after
  REDESIGN, or with `--user-approved`).
- Degrading a reviewer keeps any verdict they already submitted and removes them only if they
  had not submitted. If no reviewer remains, the next turn falls back to the user.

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

Transition between `discuss`, `decide`, `implement`, `review`, `complete`, `paused`, and `aborted` with full safety guards. Initial `implement` entry operates directly in the invoked checkout and requires `--user-approved` or an eligible session grant via `--use-preapproval --decision-ref <DECISION_SEQ>` with a reason. A dirty checkout requires explicit approval and `--allow-dirty`.

```bash
roundtable phase RT-20261130-101012-a8c4 implement --user-approved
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

### `roundtable run-test` & `roundtable record-test`

`run-test` executes the test command directly on the host (no shell by default), checks for tree mutation, and binds observed `exit_code=0` to the exact `snapshot_id` (required for `full`-mode completion). In argv mode the program resolves from absolute `PATH` entries or an explicit path, and it is refused when it lies inside the repository (`TEST_COMMAND_IN_REPO`). This applies to a repository `.venv` interpreter and to a repository test script. Pass `--shell` to run such a repository command on purpose. The rules are the same on every platform (see [Platform policy](#platform-policy-posix-and-windows)).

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
  }
}
```

In a separate non-`full` or manual verification session (for example, `RT-20261130-110500-plan`), `record-test` records an unobserved attestation. Do not run `record-test` after a passing `run-test` on a `full`-mode session, because it replaces `last_test` with `observed: false` and blocks `full`-mode completion.

```bash
roundtable record-test RT-20261130-110500-plan \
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

Pure read-only status, live sub-CLI activity, budgets, and token usage. Safe to run from another terminal while a call is in flight.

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
roundtable view RT-20261130-101012-a8c4 --transcript --tail 5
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

Write redacted Markdown copies (`transcript.md`, `summary.md`, `decision.md`, `review.md`) into `<repo>/.roundtable/` with a self-ignoring `*` `.gitignore`.

```bash
roundtable export RT-20261130-101012-a8c4 --to-repo
roundtable export RT-20261130-101012-a8c4 --to-repo --out .roundtable/archive/demo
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

Adjust one numeric operational limit during a session. Pass `--user-approved` for explicit confirmation. For a meeting with an eligible total-time or total-call grant, pass `--use-preapproval` and the reason for extending the budget. The requested value must exceed current usage and fit within the initial grant. Any other pause reasons remain in effect.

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

Repair a torn JSONL tail, reconcile an interrupted call, or cleanly replace a lost native sub-CLI session thread.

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
