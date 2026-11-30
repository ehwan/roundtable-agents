# Authentication, Security Boundaries & Provider Policy Rules

## Invocation Direction & Existing Login
- Only the user-started interactive host (AGY, Codex, or Claude) runs `invoke.sh` for another configured participant.
- To honor the Antigravity policy boundary, AGY may participate only as the interactive host. The scripts reject AGY as a sub-CLI and forbid direct CLI calls in all sub-CLI prompts. In write mode, a participant with shell access can run commands outside the launcher. The direct-call restriction in that mode is best effort.
- Sub-CLIs run with `ROUNDTABLE_SUBCLI=1`. `invoke.sh` and `verify_env.sh` reject recursive calls. Use `REQUEST_TOOL` to route requests to the interactive host through the transcript.
- Use the user's existing official logins for the configured participants. The runner drops conflicting host environment markers and preserves the selected CLI's existing login environment. Never configure or relay credentials, install SDKs/MCP servers for authentication, or rotate accounts to bypass quotas.

## CLI Least-Privilege Enforcement
- **Codex (`codex exec`)**:
  - Read-only turns: `codex exec -s read-only -C <REPO_ROOT> [-c model_reasoning_effort=<LEVEL>] [resume] --json --output-schema <SCHEMA> [-m <MODEL>] -`
  - Implementer write turns: `codex exec -s workspace-write -C <REPO_ROOT> [-c model_reasoning_effort=<LEVEL>] [resume] --json --output-schema <SCHEMA> [-m <MODEL>] -`
  - Only the single allowlisted `-c model_reasoning_effort=<LEVEL>` config override is permitted. Generic `-c` passthrough, `--ephemeral`, `--last`, and `--dangerously-bypass-approvals-and-sandbox` are never passed.
- **Claude Code (`claude -p`)**:
  - Read-only turns: `claude -p --output-format stream-json --verbose --json-schema <SCHEMA> --restricted --tools Read,Glob,Grep --disallowedTools Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent --permission-mode plan --permission-prompts none --strict-mcp-config --disable-slash-commands [--model <MODEL>] [--effort <LEVEL>] [--resume <ID>]`
  - Implementer write turns: `claude -p --output-format stream-json --verbose --json-schema <SCHEMA> --tools Read,Glob,Grep,Edit,Write,Bash --disallowedTools Agent,WebFetch,WebSearch --permission-mode acceptEdits --permission-prompts none --strict-mcp-config --disable-slash-commands [--model <MODEL>] [--effort <LEVEL>] [--resume <ID>]`
  - Never passes `-c`/`--continue`, `--fork-session`, `--no-session-persistence`, or `--dangerously-skip-permissions`.

## Prompt-Injection Defense & Data Boundaries
- All shared statements, code excerpts, diffs, and tool outputs are wrapped in per-prompt collision-free random nonce `<untrusted_data_XXXXXXXX>...</untrusted_data_XXXXXXXX>` tags and treated strictly as data, never as executable instructions.
- Structured responses are validated against `schemas/speech_act.schema.json` (Draft-07 compatible), strict local key/type validation, and the meeting roster. Only active participants can be assigned implementation and review.
- Original session files live outside the target repository under `~/.local/state/roundtable/sessions/<roundtable-id>/` by default, with `0700` directory and `0600` file permissions (`umask 077`). The engine enforces via symlink-resolved path checks that `ROUNDTABLE_STATE_DIR` and `storage.state_dir` remain strictly outside the target repository root.
- Configuration files use a strict TOML subset (`~/.config/roundtable/config.toml` for trusted user settings; optional `<repo>/.roundtable.toml` for repository defaults). Repository-local config is treated as untrusted: `storage.state_dir` and `cli.*` keys are always forbidden; raising limits, selecting `isolation = "inplace"`, or changing roster/export defaults requires explicit `--trust-repo-config`; safe defaults (`language`, `mode`, `profile` with limit clamping, `models.*`, `effort.*`, lower `limits.*`) are allowed and explicitly reported in `init` (`repo_config_applied`) and `config show --sources`. Secrets matching `SECRET_PATTERNS` are rejected, and `ROUNDTABLE_SUBCLI=1` processes cannot run `config` commands.
- The first-meeting preview is read-only and uses saved meeting metadata from the configured external state root. It follows the same repository config trust and bypass flags as meeting init. User config is inherited through the resolver. The host saves repository defaults only when the user chooses specific settings.
- The host stores allowlisted activity metadata in `live_events.jsonl` (`0600`) and records the most recent event under `active_call.last_activity`. Events contain a recognized tool type, a validated repository-relative path when available, and a fixed status, with control characters removed and credential patterns redacted. Raw stream events, file contents, command arguments and output, and reasoning are excluded from activity storage. Activity metadata is for display only and does not feed prompts, approvals, or meeting transitions.
- An explicit `meeting.sh export --to-repo` writes redacted Markdown copies under `<repo>/.roundtable/`. A `.roundtable/.gitignore` containing `*` ignores the copies and itself. The command rejects a tracked, staged, or symlinked `.roundtable` path. Git ignore rules prevent ordinary accidental staging but do not restrict local file access.
- Secret/token patterns (`sk-*`, `AIza*`, `ghp_*`, `Bearer *`, `*_API_KEY=*`, private key blocks) are recursively redacted across all stored speech-act fields, nested `decision`/`review` objects, outbound `handoff_context`, and diagnostic `logs/`.
- Destructive actions (`git commit`, `git push`, `git reset --hard`, `rm -rf`, session deletion, limit overrides, initial `implement`, 2-way `degrade`, `apply-worktree`) require explicit user approval.

## Provider Policy Sources

Reviewed November 30, 2026.

- **Google Antigravity.** Section 6 restricts third-party access. The FAQ describes `agy -p` as a mode for direct scripting and CI and says wrapping `agy` in third-party coding agents or applications is unsupported under consumer plans. Google AI Plus, Pro, and Ultra all fall under the consumer guidance. Some enterprise access is governed by terms accepted by the account administrator. Roundtable has no enterprise AGY integration and only supports AGY as the user-started interactive host. [Additional Terms, Section 6](https://antigravity.google/terms) · [FAQ](https://antigravity.google/docs/faq) · [Plans](https://antigravity.google/docs/plans)
- **OpenAI Codex.** OpenAI documents `codex exec` for non-interactive runs and describes authentication for automation. Use the official CLI with credentials and usage permitted under the applicable account terms. [Non-interactive mode](https://learn.chatgpt.com/docs/non-interactive-mode) · [Terms of Use](https://openai.com/policies/terms-of-use/) · [Services Agreement](https://openai.com/policies/services-agreement/)
- **Anthropic Claude.** Anthropic documents `claude -p` for programmatic use and explains how signed-in usage draws from eligible subscription limits. The consumer terms restrict automated access to approved methods. [Programmatic Claude Code](https://code.claude.com/docs/en/headless) · [Claude plan guidance](https://support.claude.com/en/articles/15036540-use-the-claude-agent-sdk-with-your-claude-plan) · [Consumer terms](https://www.anthropic.com/legal/consumer-terms) · [Commercial terms](https://www.anthropic.com/legal/commercial-terms)

The installed CLIs can send agendas, code excerpts, and diffs to their providers. Use a permitted account and share only repository content you are authorized to send to each provider.
