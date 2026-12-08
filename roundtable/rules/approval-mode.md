# Approval Mode

Load this file when the meeting uses `approval.mode = "auto"`, when the user asks to switch approval mode, or when `step` returns `automatic_action`.

## Modes

`manual` is the default. A user can enable `approval.mode = "auto"` in user config or set `init --approval-mode auto` for one meeting. A loaded repository config can require `manual`. Check that the `capabilities` block of `config show --setup --json` (or `roundtable capabilities --json`) lists `approval-mode`.

## Auto mode

- Use `step --execute` for routine implementation within the recorded decision, bounded rework, budget increases, and eligible completion. Those gates do not require INV-6. Read `automatic_action` and step again after a successful transition.
- Step adds half the starting limit to an exhausted call budget, up to twice the starting limit. Beyond that ceiling, use `override-limit --user-approved` only after explicit confirmation through INV-6.
- In the implementation step, step to enter implementation. For a completed read-only meeting whose original request includes implementation, open the follow-up directly with `roundtable init ... --mode full --approval-mode auto`. Ask before expanding the request.
- Follow a recipe `handoff_hint` within the original request. On `ready_to_close`, run `suggested_closing_commands`.

## Switching mid-meeting

- Pause or switch to `roundtable approval-mode <ID> manual` when the user asks to stop.
- Enable auto mid-meeting only after recording the user's request as `USER_INPUT` and passing `approval-mode <ID> auto --user-input-ref <SEQ>`.
- When a write is running, wait for it to return and record any new user instructions before the next write. Resolve them against the decision before proceeding.

## Gates that still need the user

Ask through INV-6 for degradation, dirty checkout or drift overrides, scope expansion, irreversible actions, and budget increases beyond the automatic ceiling. Stop on out-of-scope edits, session tampering, unresolved blocks, or missing independent review. Report the gate and its reason.
