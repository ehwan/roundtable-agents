# Agent Development Guidelines

This repository hosts the `roundtable` Agent Skill source (`roundtable/`) and its automated test suite (`tests/`). Follow these repository maintenance rules on every change.

## Provider Policy Review

For every change, check whether it affects provider access, authentication, data sharing, quota handling, or permissions. For affected providers, verify the current official terms and product documentation for the exact CLI mode, access method, and account plan. Record the sources in the [provider policy sources](docs/security.md#provider-policy-sources). If coverage is unclear, ask the user through the interactive host before enabling the path.

Keep provider logins separate, preserve provider quota and permission controls, and invoke only unmodified official CLIs (`agy`, `codex`, `claude`) through their documented non-interactive interfaces. Following Google's December 1, 2026 Antigravity policy update, `agy` participates symmetrically as either host or sub-CLI; never extract/relay OAuth tokens, bypass the runtime, pool accounts, or repurpose a CLI as a raw model proxy. [Google Antigravity FAQ](https://antigravity.google/docs/faq)

## Configuration Schema Rule

Whenever you add, rename, or change any user-customizable setting or policy option in Roundtable, you MUST update all of the following in the same change:

1. **Schema definition**: Register the option in `CONFIG_SCHEMA` inside `roundtable/scripts/roundtable_rt/config.py` with its key, value type, default value, allowed choices/bounds, clear description, environment variable mapping (if any), and `repo_policy` (`safe`, `manual_only`, or `forbidden`).
2. **Commented template**: Give the option a clear description and example. `roundtable config init` renders the commented template directly from `CONFIG_SCHEMA` (`render_config_template`); there is no checked-in copy to regenerate.
3. **CLI & precedence wiring**: Use `default=None` in `argparse` for config-backed flags so layered precedence works (CLI flags, recipe, environment, repository config, user config, then profile and defaults). A repository can only require manual approval, including when an init flag requests auto. Reject secrets. Repository config cannot set `storage.state_dir`, `cli.*`, `defaults.host`, `defaults.participants`, or `token_budgets.*.strict`. Within a repository, allow live state only in the guarded `.roundtable-tmp/` directory (default in Git repositories; external overrides remain configurable via `storage.state_dir` or `ROUNDTABLE_STATE_DIR`).
4. **Tests & docs**: Add or update config schema/template drift and behavior tests in `tests/test_config.py`, and document the new option in `docs/`. Mention it in `roundtable/SKILL.md` or `roundtable/rules/` only when hosts must act on it. Update `README.md` only when the option changes the default flow (see Progressive disclosure below).

## Backward Compatibility

For every change, consider existing callers, saved meetings, and plausible future extensions. Review the impact on the skill workflow, documented CLI commands and flags, structured output and exit codes, configuration keys and precedence, and persisted session data.

Prefer stable defaults and remove superseded options when the task calls for it. Unknown config keys warn and are ignored. Reject incompatible state with a clear schema error. The runtime opens only its current state schema version. When changing it, document the version mismatch and the behavior of retained runtimes. Preserve approval, isolation, and review guarantees.

Test rejection of older and newer state schemas. Cover recovery within the current schema and runtime archive rollback where applicable.

## Cross-Platform Parity (Windows and Unix)

When changing a specification, CLI contract, or feature, keep user-visible behavior as consistent as possible across supported Windows and Unix platforms (Linux, macOS, WSL). Preserve matching commands, flags, structured outputs, exit codes, and core workflows; keep platform-specific implementations (such as launchers, path handling, or permission checks) internal behind shared policies.

Verify affected behavior on both platforms when feasible, cover shared contracts in cross-platform tests (such as `tests/test_shared_policy.py` and `tests/test_platform_compat.py`), and document unavoidable platform differences and their reasons.

Every code and test change MUST work on both POSIX (Linux, macOS, WSL with Bash) and native Windows (PowerShell). Do not assume one platform's semantics. Common traps:

- **Errors**: Windows socket calls raise a plain `OSError` with Winsock codes (`WSAEACCES` = 10013, not `EACCES` = 13), and `errno.errorcode` names them `WSAE*`. Do not rely on `PermissionError` alone.
- **Permissions**: POSIX mode bits and `os.access` do not describe Windows ACLs. Windows has no execute bit or `chmod`-based denial.
- **Paths and processes**: Handle drive letters, `\` and `/` separators, case-insensitive paths, `%LOCALAPPDATA%`/`USERPROFILE` versus `HOME`/`XDG_*`, `.exe`/`.cmd` launchers, and the absence of POSIX signals and `fork`.
- **Tests**: Do not hard-code one platform's errno names, paths, shell syntax, or directory state. Derive expectations from the running platform (for example `errno.errorcode[errno.EAFNOSUPPORT]`), and gate platform-only cases with `skipIf`/`skipUnless` plus a reason.

## Documentation & README Maintenance Rule

All public repository files (`README.md`, `AGENT.md`, `docs/`, `roundtable/SKILL.md`, `roundtable/rules/`, `roundtable/prompts/`, and helper scripts) MUST be written in concise, clear English. Runtime meeting artifacts and outputs follow the primary language of the agenda and user messages.

Whenever you add, modify, or remove features, commands, flags, workflows, configuration keys, or security policies, you MUST update the documentation in the same change.

### What Makes a Good `README.md` (Required Standards)

Treat `README.md` as a **concise abstract and landing page** modeled after top high-star open-source repositories — never turn it into an exhaustive reference manual:

1. **5-second above-the-fold clarity**: Open with the project name, a single-sentence value proposition, quick navigation links, and a visual diagram (`docs/assets/roundtable-overview.svg`) that shows what the tool does at a glance.
2. **Short sentences & scannable structure**: Keep paragraphs to 1–2 short lines. Use bold-lead bullet points for key features and compact tables instead of long prose walls.
3. **Show, don't just tell**: Use concise Mermaid diagrams for the meeting lifecycle and main stages, plus one short usage example with sample output.
4. **Progressive disclosure**: Keep the README focused on the default flow. Put workflow variants and gate details in [Workflow Details](docs/workflows.md), command usage in [Command Reference](docs/commands.md), security mechanisms and provider sources in [Security](docs/security.md), host-facing policy rules in `roundtable/rules/`, and option descriptions in `CONFIG_SCHEMA` (rendered by `roundtable config init`).
5. **Accurate policy framing**: Keep provider policy links accurate and linked to [Google Antigravity Additional Terms, Section 6](https://antigravity.google/terms).

### Required Doc Sync Checklist

1. **README.md**: Update the highlights, visual/workflow diagram, quick start, or at-a-glance command table when user-facing capabilities change — without bloating the abstract.
2. **Command reference (`docs/commands.md`)**: Ensure every CLI subcommand in `roundtable/scripts/roundtable_rt/cli.py` is documented with concrete examples and realistic sample outputs.
3. **Skill sync**: When `roundtable/` changes, refresh the global developer install via `./scripts/dev_sync.sh` when no active session blocks sync. Keep `roundtable/SKILL.md` and `roundtable/rules/` limited to what hosts must do; move mechanism detail to `docs/`. Review wording in skill, rule, prompt, and doc files by hand; tests do not pin prose.

## Developer Notes (`.dev-notes/`)

`.dev-notes/` is a hidden folder for development-only material: design write-ups, case studies, and annotated meeting excerpts that help maintainers but are not product documentation. It is committed and public, so the public-file rules above apply: concise English, no personal data (names, emails, account IDs, machine paths, usernames), and synthetic secrets only. It is not part of the installed skill or runtime archive, and user-facing behaviour must never depend on it. When a change makes a note misleading, update or remove the note. Its [README](.dev-notes/README.md) indexes the contents.

## Unit Testing & Regression Rule

All features, security boundaries, and core library modules MUST remain covered by automated, hermetic tests. Follow these rules on every change:

1. **New features require unit tests**: Whenever you add a new feature, command, option, or module behavior, add focused unit tests in the same change at the lowest practical layer (`tests/test_unit_<module>.py`, `tests/test_config.py`; reserve `tests/test_acceptance.py` for end-to-end cross-module workflows).
2. **Spec changes update tests**: When a feature's specification intentionally changes, update the affected tests in the same change to assert the new contract cleanly.
3. **Bug fixes require regression tests**: Every bug fix MUST include a regression test that would fail before the fix and passes after.
4. **Security boundaries test both sides**: Changes to access controls, path scopes, redaction, or trust boundaries MUST verify both allowed and rejected cases.
5. **Never weaken tests to get green**: Do not delete, skip, or loosen assertions just to make a test run pass unless an intentional specification change is documented in the same change.
6. **Deterministic tests only**: Tests assert the behavior of code, never the wording of `roundtable/SKILL.md`, `roundtable/rules/`, `roundtable/prompts/`, or `docs/` (no phrase-presence, language, or doc-to-parser checks); inject short fixture text where code consumes prose. A test outcome must not depend on timing, sleeps, wall-clock elapsed time, polling deadlines, real agent CLIs, or the network: drive timeouts and clocks through patched seams (for example `time.monotonic`, `cli_runner._stream_process`) and synchronize child processes with explicit handshakes. Local processes such as `git`, the Python launcher, or `tests/mock_cli.py` are allowed when their outcome is deterministic.
7. **Hermetic test hygiene**: Inherit from `tests/_support.py` (`HermeticUnitTestCase`), isolate `HOME`/`XDG_*`/`ROUNDTABLE_STATE_DIR`/`ROUNDTABLE_CONFIG`/`GIT_CONFIG_GLOBAL=/dev/null`/fake `PATH` binaries, use synthetic secrets only, make zero external API calls, and leave zero bytecode (`__pycache__`) or checkout mutations behind.
8. **Mandatory verification gate**: Before completing any task, run the full test suite from the repository root and confirm `exit_code=0`. Run it on both POSIX and native Windows when feasible; if one platform cannot be run, say so in the change description.
   ```bash
   PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
   ```
   ```powershell
   $env:PYTHONDONTWRITEBYTECODE = '1'; python -B -m unittest discover -s tests -v
   ```



