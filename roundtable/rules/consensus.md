# Consensus, Single-Writer Implementation & Independent Review Rules

Runtime mechanics (snapshot fingerprints, drift checks, multi-reviewer aggregation) are described in [workflow details](https://github.com/ehwan/roundtable-agents/blob/main/docs/workflows.md#implementation-and-completion-gates).

## Decision Rules
- Unanimity is **not** required. The host/moderator records a `DECISION` with `roundtable decide`: `decision_id`, `chosen_option`, `rationale`, `residual_risks`, `dissents` (preserve minority objections faithfully), `scope`, `allowed_paths`, `acceptance_criteria`, `implementer`, and reviewer(s).
- Pass `--lead-proposer` when adopting one participant's proposal, even if that participant was later degraded. Omit it for a synthesized decision.
- `reviewer != implementer`. Both must be active sub-CLI participants. The host orchestrates gates and runs tests but never implements or reviews itself. With two active participants, the active lead proposer implements and the other participant reviews.
- An unresolved `BLOCK` prevents `phase implement` until `roundtable unblock` resolves it or the user explicitly overrides it.

## Single Writer
1. **Read-only until approved.** In manual, enter `phase implement --user-approved --approval-ref <USER_INPUT_SEQ>` after the user approves the current decision. In auto, `step --execute` checks the current decision, restricted paths, checkout, independent reviewer, and outstanding issues before opening a write turn.
2. **Stay in Roundtable.** After user approval, keep to `phase implement` -> `run-test` -> `phase review` -> independent review -> `phase complete`, or start a new `full`-mode meeting for a completed read-only proposal, instead of editing files solo, unless the user explicitly opts out.
3. **Checkout boundary.** Roundtable writes in the invoked checkout. Workspace isolation and the final merge or PR belong to the host or user. Initial `phase implement` rejects a dirty checkout (`DIRTY_WORKING_TREE`) unless the user allows `--allow-dirty`.
4. **Never alter user Git state.** Nobody auto-stages, commits, pushes, resets, or reverts pre-existing user changes.
5. **Scope and drift.** Only the designated implementer writes, within `allowed_paths` (`.roundtable-tmp` is always forbidden). Out-of-scope edits, Git `HEAD` movement, external drift, or tampered session state (`SESSION_STATE_TAMPERED`) pause the session without automatic rollback. Drift overrides need explicit `--allow-drift-override`. For a tampered session, inspect the `session-tampered-*` diagnostics and ask the user how to proceed.
6. **Input during a write.** Hold user instructions in the host conversation until the write returns. Record them as `USER_INPUT` before the next write. In auto, address the input with a host reply or new decision. Obtain explicit approval for any expanded scope.

## Independent Review & Completion Gate
- `phase review` stops writing, releases the write lock, and captures the review target `snapshot_id`.
- Each designated reviewer independently inspects the diff, surrounding files, and observed test results, then issues `APPROVE`, `REQUEST_CHANGES`, or `REDESIGN` bound to that exact `snapshot_id`.
- `REQUEST_CHANGES` authorizes one rework pass within `max_revisions`. `REDESIGN` returns to discussion.
- Full-mode `phase complete` succeeds only when every designated reviewer approved the current snapshot for the current decision, the checkout still matches that snapshot within `allowed_paths`, and a host-executed `roundtable run-test` passed (`exit_code=0`, tree unchanged) on that same snapshot. Manual `record-test` attestations alone never satisfy completion.
