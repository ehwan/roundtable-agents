# Slimming Backlog

Findings from a read-only Roundtable plan meeting (2026-12-05) that asked where Roundtable spends tokens on nothing, where it is over-engineered, and which features it does not need. Keep this list until each item is done or dropped.

## Key finding

Measured per-call input was 174K-722K tokens (mostly cache reads), while the Roundtable prompt itself was 6-22 KB. Cost is dominated by sub-CLI tool round-trips and resume history, not by prompt text. Trimming prompt text saves about 1-2%. Exploration guidance and avoiding fresh-session restarts matter more.

## Approved (decision D-1, implementation paused)

1. **Exploration guidance.** Tell participants to locate with search first, read only the needed line ranges, and use knowledge (`K#`) facts for navigation while still verifying facts that conclusions or reviews depend on (`constants.py` profile guidance, `prompts.py` discussion guidance).
2. **Resume prompts.** Omit the full role instructions on a resume with the same role and phase. Keep them on first calls, recovery, and role or phase changes. Keep the security banner in every prompt (`prompts.py` role-instruction block).
3. **Schema duplication.** Remove speech-act text that repeats the JSON schema and the response-format footer from `roundtable/prompts/*.md` and `rules/discussion.md`. Keep behavior rules (QUESTION target and reply_to, BLOCK reason and unblock condition, reviewer exact-snapshot check).
4. **Agenda block.** Drop fields already in the header lines or in the first `USER_INPUT`, and use compact JSON. Keep user excerpts and nonce framing.
5. **SKILL.md.** Move first-run setup persistence details and `verify --host-access` verdict details to `docs/commands.md`. Keep trigger conditions, failure actions, consent rules, and the INV-1..INV-6 text in the skill.
6. **Small-budget header.** The compact header for tiny `max_input_bytes` drops the credential and destructive-action rules and the write scope. Make it carry the same mandatory rules or fail before the call.
7. **Removals.** Delete the legacy `knowledge.md` fallback and the `record-test` command. `record-test` cannot satisfy full-mode completion and can overwrite a host-observed test result.

Acceptance: existing tests pass; new tests cover resume prompts and the security banner; record before-and-after UTF-8 byte counts for first-call, resume, and recovery prompts and for the skill text.

## Decided to keep

- Python 3.10 support and the hand-written TOML reader in `config.py`. Deterministic code is not worth churning unless it is tangled.
- Blind opening rounds 2-4.
- `platform_compat.py`, `preflight.py` (`verify --host-access` is opt-in), and cumulative-usage delta handling in `usage.py`.

## Rejected

- Merging the fd-based and path-based install paths in `packaging.py`. The split protects install integrity (INV-1, INV-3).
- Excluding cache reads from token budgets. It would silently allow more calls under the same setting.

## Deferred

- Collapse the five-tier review digest ladder in `prompts.py` to three tiers.
- Split `invoke_participant` in `engine.py` (about 660 lines). Maintainability only; no line savings.
- Per-CLI internal turn caps (for example Claude `--max-turns`). Check each CLI's flags first, and confirm a valid JSON reply still comes back when the cap is hit.
- Limit what settings and skills a sub-CLI loads at startup. Measure first.
- Start a fresh session instead of resuming in long meetings, reusing the recovery prompt path.
- Remember a per-repository test command in user config, so the host does not rediscover it every meeting. Keep it out of repository config (INV-1).
- When a participant prompt hits `max_input_bytes` and the transcript is truncated, the prompt must still include the decision under review. A reviewer once approved without seeing D-2.
- A reviewer whose review missed scope cannot re-review within the same cycle (`DUPLICATE_REVIEW_IN_CYCLE`). Allow a corrected re-review or open a new cycle.

## Moved to the timeout fix

The timeout rework (inactivity timeout for participant calls, no default `run-test` timeout, keeping output on timeout, and work-time budget off by default) is handled together with the timeout session-loss fixes on branch `fix/timeout-resume`.
