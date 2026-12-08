# Status, Diagnostics, and Recovery

Load this file after context compaction, when a participant call fails or times out, when a meeting is paused or interrupted, on a new host or sandbox, or when the user asks for status, export, or recovery.

## Status after compaction

- `roundtable status [<ID>] [--watch] [--json]` reports the current call, next turn, last statement, and budgets.
- After context compaction, run `roundtable status <ID>` and `roundtable view <ID> --tail 10` for recent context. Use `view <ID> --summary`, `--decision`, or `--review` for the relevant record, and `view --repo <REPO_ROOT> --list` to find the meeting.

## Interruption and session loss

- `roundtable pause <ID> --reason "<REASON>"` stops the active clock.
- `roundtable recover <ID>` repairs an interrupted command. Use `roundtable status <ID> --watch` for a running call.
- `roundtable replace-session <ID> --participant <CLI> --reason "<WHY>"` replaces a lost native session.
- Participant calls time out after 600 seconds with no stdout or stderr by default. Any output resets the timer. Work time is uncapped by default.
- Use `override-limit --user-approved` for an exhausted budget only after explicit confirmation through INV-6.

## Host access checks

On a new host or sandbox, or after a participant `TIMEOUT`, run `roundtable verify --host-access --repo "<REPO_ROOT>" --participants <LIST> --json` from the shell that launches participants, before any charged call.

- Report every confirmed failure. For a confirmed `network` denial, ask the user to allow network for the host instead of retrying.
- Socket checks do not prove provider reachability, login, or quota. Treat `advisory` entries and the `unverified` list as not checked, not as passed.
- [Verdict details](https://github.com/ehwan/roundtable-agents/blob/main/docs/commands.md#roundtable-verify)

## Export

Run `roundtable export <ID>` only when the user asks. It writes redacted copies under `<REPO_ROOT>/.roundtable/sessions/<ID>/`.
