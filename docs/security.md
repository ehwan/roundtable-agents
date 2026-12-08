# Security Boundaries and CLI Invocation

This page holds the mechanism detail behind the installed [authentication rules](../roundtable/rules/authentication.md). The rules file states what hosts must do. This page records how the runtime enforces it. Platform-specific mechanisms are listed under [Platform policy](commands.md#platform-policy-posix-and-windows).

## Runtime trust boundary

- **INV-1 (no repository executables).** Roundtable runs only from the user-space CLI (`~/.local/bin/roundtable` -> immutable `~/.local/bin/.roundtable/roundtable-<ver>-<sha>.pyz`). Installed skills contain only Markdown, with no script or launcher files of any platform. The only repository commands Roundtable runs are the host's own test commands, and only through the explicit `run-test --shell` opt-in.
- **INV-2 (self-location fail-closed).** The runtime checks its own resolved path against the target `repo_root` and refuses to run (`RUNTIME_IN_REPO_FORBIDDEN`) from inside the target repository. Contributors may opt in with `ROUNDTABLE_DEV=1`.
- **INV-3 (integrity and drift).** Installers verify externally supplied SHA-256 digests (`--expected-sha256` / `--sha256-file`) before switching the launcher. The launcher selects the committed installation record. `roundtable verify --self` checks the launcher body, the archive digest and manifest, the current interpreter, and thin-skill hygiene. It treats executable paths read from metadata as data and warns about local skill shadowing.
- **Python and subprocess isolation.** The installed launcher pins an absolute Python 3.10+ path. It and the source entry point (`roundtable/scripts/roundtable_main.py`) run with `-I -B`, which ignores the current directory, `PYTHONPATH`, `PYTHONSTARTUP`, and user site-packages. Child CLIs (`agy`, `codex`, `claude`) and `git` are resolved from absolute `PATH` entries before entering the repository. Relative entries and binaries inside the target repository are rejected (`UNSAFE_BINARY_IN_REPO`). `roundtable verify --host-access` applies the same resolution without running the binary.
- **Git hardening.** Every Git subprocess passes `-c core.hooksPath=/dev/null -c core.fsmonitor=false -c diff.external= -c core.pager=cat`. Diff calls add `--no-ext-diff --no-textconv`.
- **Residual risks.**
  - Host-side project skill discovery (`.agents/skills/*`, `.claude/skills/*`, `AGENTS.md`, `CLAUDE.md`) and sub-CLI project skill loading follow each host's project-trust model. Roundtable cannot block them alone.
  - Git checkout, clean, and smudge filters in untrusted repositories are outside full-mode guarantees until separately audited.
  - On Windows, link and junction checks are path-based without `dir_fd` (`lstat`, open, identity re-check). A same-user process that swaps a junction between those steps is not covered. Administrators and `SYSTEM` can read session state by design.

### Host test execution

`run-test` defaults to argv mode. A bare executable resolves only from absolute `PATH` entries. An explicit relative path resolves from the working-checkout root. Paths containing `..` fail with `UNSAFE_RELATIVE_BINARY`. A repository executable, including a local virtual environment or test script, fails with `TEST_COMMAND_IN_REPO`. The host can explicitly run a repository test script with `--shell`.

## Invocation direction and existing logins

- Only the user-started interactive host runs `roundtable invoke`. Any of AGY, Codex, or Claude may be the host, and any two or three may be sub-CLI participants, including the host's own CLI.
- Sub-CLIs run with `ROUNDTABLE_SUBCLI=1`. `invoke`, `verify`, `config`, `install`, `self`, `status`, `view`, `export`, `step`, `next-turn`, and `approval-mode` reject that environment. The host can see all submissions through session output, so participants receive the filtered prompts and route requests through `REQUEST_TOOL`. Every sub-CLI prompt forbids direct CLI calls. In write mode, a participant with shell access can still run commands, so that restriction is best effort.
- The runner drops conflicting host markers (`CLAUDECODE`, `CLAUDE_CODE_ENTRYPOINT`, `CODEX_THREAD_ID`, `CODEX_SANDBOX*`, `ANTIGRAVITY_*`) and keeps the selected CLI's existing login environment.
- The trusted user config can set `cli.agy_env`, `cli.codex_env`, and `cli.claude_env` as `NAME=value` lists. Each list overlays the environment of its own sub-CLI and of its diagnostic launches. The host environment is unaffected. Repository config cannot set these keys. Duplicate names are rejected. Credential-like names and values, stripped host markers, Roundtable markers, and protected search and runtime variables are rejected.

## CLI least-privilege argv

### Antigravity (`agy`)

- Read-only turns: `agy --input-format stream-json --output-format stream-json --json-schema <SCHEMA> --settings <READONLY_SETTINGS> --disable-slash-commands --sandbox [--model <MODEL>] [--effort <LEVEL>] [--conversation <ID>]`. `<READONLY_SETTINGS>` sets `agentMode=""`, `toolPermission="request-review"`, `allowNonWorkspaceAccess=false`, `enableTerminalSandbox=true`, `disableSlashCommands=true`, and denies `write_file(*)`, `command(*)`, `read_url(*)`, `execute_url(*)`, and `mcp(*)`.
- Implementer write turns: the same argv plus `--mode accept-edits`, with `<WRITE_SETTINGS>` setting `agentMode="accept-edits"`, `toolPermission="proceed-in-sandbox"`, `allowNonWorkspaceAccess=false`, `enableTerminalSandbox=true`, `disableSlashCommands=true`, and denying `read_url(*)`, `execute_url(*)`, and `mcp(*)`.
- Never passed: `--dangerously-skip-permissions`, `-c`/`--continue`, `--add-dir`, `--remote-agent`, `--remote-control`.

### Codex (`codex exec`)

- Read-only turns: `codex exec -s read-only -C <REPO_ROOT> [-c model_reasoning_effort=<LEVEL>] [-c windows.sandbox=<BACKEND>] [resume] --json --output-schema <SCHEMA> [-m <MODEL>] -`
- Implementer write turns: the same argv with `-s workspace-write`.
- Only two config overrides are allowed: `-c model_reasoning_effort=<LEVEL>`, and on native Windows `-c windows.sandbox=<BACKEND>` (`unelevated` or `elevated`) when the user sets `cli.codex_windows_sandbox`. Roundtable never picks a sandbox backend itself. See [Install on Windows](commands.md#install-on-windows) for the `WINDOWS_SANDBOX_UNSET` warning.
- Never passed: generic `-c` passthrough, `--ephemeral`, `--last`, `--dangerously-bypass-approvals-and-sandbox`.

### Claude Code (`claude -p`)

- Read-only turns: `claude -p --output-format stream-json --verbose --json-schema <SCHEMA> --restricted --tools Read,Glob,Grep --disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent --permission-mode plan --permission-prompts none --strict-mcp-config --disable-slash-commands --setting-sources user --no-chrome [--model <MODEL>] [--effort <LEVEL>] [--resume <ID>]`
- Implementer write turns: `claude -p --output-format stream-json --verbose --json-schema <SCHEMA> --tools Read,Glob,Grep,Edit,Write,Bash --disallowedTools Agent,WebFetch,WebSearch --permission-mode acceptEdits --permission-prompts none --strict-mcp-config --disable-slash-commands --setting-sources user --no-chrome [--model <MODEL>] [--effort <LEVEL>] [--resume <ID>]`
- `--setting-sources user` loads only the user's own settings, so repository `project`/`local` settings cannot inject hooks, permissions, or ambient context; OAuth login is unaffected. `--no-chrome` keeps browser-extension tools out of the session.
- Never passed: `-c`/`--continue`, `--fork-session`, `--no-session-persistence`, `--dangerously-skip-permissions`, `--bare` (it disables OAuth login).

## Prompt-injection defense and data boundaries

- Shared statements, code excerpts, diffs, and tool output are wrapped in per-prompt random-nonce `<untrusted_data_XXXXXXXX>` tags and treated as data, never as instructions.
- Responses are validated against `schemas/speech_act.schema.json` (Draft-07 compatible, strict v1 that rejects unknown fields), local key and type checks, and the meeting roster. Only active participants can be assigned implementation and review.
- Configuration uses a strict TOML subset: `~/.config/roundtable/config.toml` for trusted user settings and optional `<repo>/.roundtable.toml` for repository defaults.
  - Repository config is untrusted. It cannot set `storage.state_dir` or `cli.*`. It can require manual approval even when an init flag requests auto. A repository file cannot enable auto through the user config path.
  - Repository config rejects `defaults.host`, `defaults.participants`, and `token_budgets.*.strict`. The host and roster control which providers may receive meeting content. Strict token accounting controls whether calls can continue after missing usage reports.
  - Other allowed repository settings, including numeric limits, timeouts, and token caps, follow ordinary precedence. `init` reports applied repository keys in `repo_config_applied`, and `config show --sources` reports their sources.
  - Unknown keys are reported as `UNKNOWN_CONFIG_KEY` warnings and ignored. Values matching `SECRET_PATTERNS` are rejected.
- The first-meeting preview is read-only. It uses saved meeting metadata from the configured state root and the same repository trust and bypass flags as `init`.
- Allowlisted activity metadata goes to `live_events.jsonl` (`0600`) and `active_call.last_activity`: a recognized tool type, a validated repository-relative path when available, and a fixed status, with control characters removed and credentials redacted. Raw stream events, file contents, command arguments and output, and reasoning are never stored. Activity metadata is for display only and never feeds prompts, approvals, or transitions.
- `roundtable export` writes redacted Markdown copies under `<repo>/.roundtable/`, protected by a self-ignoring `.roundtable/.gitignore`. It rejects a tracked, staged, or symlinked `.roundtable` path. Ignore rules prevent accidental staging but do not restrict local file access.
- Secret patterns (`sk-*`, `AIza*`, `ghp_*`, `Bearer *`, `*_API_KEY=*`, private key blocks) are redacted recursively across stored speech-act fields, nested `decision`/`review` objects, outbound `handoff_context`, and diagnostic `logs/`.

### Session state privacy

- In Git, live state and locks default to `<repo>/.roundtable-tmp/`, including `sessions/<roundtable-id>/`. Outside Git, the default is `$XDG_STATE_HOME/roundtable` or `~/.local/state/roundtable`. Set `storage.state_dir` in user config or use `ROUNDTABLE_STATE_DIR` to change the location.
- The root and its `sessions` and `locks` directories must be real, private directories. POSIX uses owner-only permissions (`0700` directories and `0600` files). Windows uses an owner SID and a protected DACL for the owner, `SYSTEM`, and `Administrators`, with inherited child permissions. In a project-local directory, Roundtable rejects tracked or staged contents and requires its own `.gitignore` containing `*`. Git cleanup that includes ignored files can remove local state.
- `init` creates a missing root and can repair an owned Roundtable tree with a valid ignore marker or with only `sessions` and `locks` directories. On Windows, a root owned by `Administrators` from an elevated shell also qualifies. Other commands fail closed with `UNSAFE_REPO_STATE_DIR` or `UNSAFE_STATE_DIR`. The access check is read-only and runs again on each `status --watch` refresh. Listings mark unsafe sessions without opening them.
- Project-local state is outside `allowed_paths`. The runtime checks immutable state artifacts across write turns (`SESSION_STATE_TAMPERED`). Blind prompts prohibit browsing live session files. To enforce filesystem isolation, use an external state root and deny participants read access to it in their sandbox.

## Provider policy sources

Reviewed December 1, 2026.

For terminal execution boundaries, see the provider documentation for [Antigravity](https://antigravity.google/docs/sandbox?tab=cli), [Codex](https://learn.chatgpt.com/docs/permissions), and [Claude Code](https://code.claude.com/docs/en/sandboxing).

- **Google Antigravity.** Section 6 of the Additional Terms and the FAQ explicitly permit running the unmodified Antigravity harness through supported interfaces, including calling it as a tool or subagent from another harness and running `agy` in headless mode. They prohibit OAuth token extraction outside the official runtime, bypassing or modifying the runtime, repurposing the harness as a raw model proxy for an external agent loop or inference backend, and sharing, pooling, or reselling entitlements. Roundtable invokes the unmodified official `agy` CLI with the user's own local login as a full participant (updated following Google's December 1, 2026 policy revision). [Additional Terms, Section 6](https://antigravity.google/terms) · [FAQ](https://antigravity.google/docs/faq) · [Headless mode](https://antigravity.google/docs/cli/headless)
- **OpenAI Codex.** OpenAI documents `codex exec` for non-interactive runs and describes authentication for automation. Use the official CLI with credentials and usage permitted under the applicable account terms. [Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Terms of Use](https://openai.com/policies/terms-of-use/) · [Services Agreement](https://openai.com/policies/services-agreement/)
- **Anthropic Claude.** Anthropic documents `claude -p` for programmatic use and explains how signed-in usage draws from eligible subscription limits. The consumer terms restrict automated access to approved methods. [Programmatic Claude Code](https://code.claude.com/docs/en/headless) · [Claude plan guidance](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan) · [Consumer terms](https://www.anthropic.com/legal/consumer-terms) · [Commercial terms](https://www.anthropic.com/legal/commercial-terms)

The per-CLI environment lists use the same official entry points and existing sign-in flows. Codex documents `CODEX_HOME` for choosing a CLI state directory, and Claude Code documents `CLAUDE_CONFIG_DIR` for locating its user settings and sessions. [Codex environment variables](https://learn.chatgpt.com/docs/config-file/environment-variables#core-locations) · [Codex credential storage](https://learn.chatgpt.com/docs/auth#credential-storage) · [Claude Code settings](https://code.claude.com/docs/en/settings#settings-files-and-who-they-affect) · [Antigravity CLI authentication](https://antigravity.google/docs/install?tab=cli)
