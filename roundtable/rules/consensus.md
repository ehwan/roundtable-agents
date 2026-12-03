# Consensus, Single-Writer Implementation & Independent Review Rules

## Decision Rules
- Unanimity is **not** required.
- A valid `DECISION` recorded by the interactive host/moderator via `roundtable decide` must include:
  - `decision_id`, `chosen_option`, `rationale`, `residual_risks`, `dissents`, `scope`, `allowed_paths`, `acceptance_criteria`, `implementer`, and `reviewer`.
- Set the optional `lead_proposer` with `--lead-proposer` when adopting one configured participant's proposal. A participant who has since been degraded remains eligible for attribution. Omit the flag for a synthesized decision, which records `null`.
- Unresolved `BLOCK` items prevent entering `phase implement` unless resolved via `roundtable unblock` or explicitly overridden with `--user-approved`.
- `reviewer` MUST differ from `implementer` (`reviewer != implementer`). Both MUST be active sub-CLI participants; the interactive host/moderator orchestrates the gates and runs tests, while one sub-CLI implements and another independently reviews.
- With three or more active participants and `cross_implement=prefer` (the default), prefer a different active participant as implementer when a lead proposer is recorded. If the lead proposer is also the implementer, `decide` records the decision and returns the non-blocking `CROSS_IMPLEMENT_ADVISORY` warning. The `off` setting disables the advisory.
- With two active participants, prioritize independent review for `phase complete`. Assign the active lead proposer to implement and the other participant to review. If the lead proposer is degraded, retain the attribution and assign implementation and review to the two active participants. The advisory is suppressed when only two participants are active.

## Single-Writer & Git Baseline Protection
1. **Read-Only Until Approved Implementation**: During `discuss`, `decide`, and `review`, project code is read-only. Initial transition to `phase implement` requires explicit `--user-approved` (optional `--approval-ref #seq`).
   An approval reference to an eligible `USER_INPUT` attributes approval to the user. The host flag alone attributes the approval record to the configured host. The runtime checks that `--approval-ref` points to a `USER_INPUT` entry recorded after the `DECISION`, while the host must confirm that the entry actually expresses approval. After user approval, the host must stay inside the Roundtable workflow (`phase implement` -> `run-test` -> `phase review` -> independent review -> `phase complete`) — or start a new `full`-mode meeting for a completed read-only proposal — rather than editing files solo unless the user explicitly opts out.
2. **Checkout Boundary & Clean-Tree Entry Guard**: Roundtable runs directly in the invoked checkout (`work_root == repo_root`); workspace isolation and final merge/PR belong to the host or user. Initial entry into `phase implement` rejects a dirty Git checkout (`DIRTY_WORKING_TREE`) unless the user explicitly passes `--allow-dirty`.
3. **Never Alter User Git State**: Scripts and participants must NEVER auto-stage (`git add` on live repo), auto-commit, push, `git reset`, or revert pre-existing user changes.
4. **Meeting-Only Diff & Symlink Safety**: Snapshots use strictly read-only index fingerprints (`git --no-optional-locks ls-files -s -z`, never `git write-tree`) and descriptor-relative `O_NOFOLLOW`/`O_NONBLOCK` traversal so symlink targets are never read into diffs or backups.
5. **External Drift Detection & State Integrity**: Before any write turn and before final completion, the current snapshot is compared against `last_known_snapshot` (or `approved_snapshot_id`). Drift overrides require explicit `--allow-drift-override`, kept separate from routine implementation approval. Write turns also verify immutable session files and `state.json` integrity before committing, pausing with `SESSION_STATE_TAMPERED` if modified unexpectedly.
6. **Scoped Writes**: Configured and requested `allowed_paths` rules are validated before decision commit and before writer spawn (preserving literal POSIX filenames and dotfiles and forbidding `.roundtable-tmp`), and enforced on every write turn, `post_impl`/`review_target` snapshot, `phase review`, and `phase complete`. Out-of-scope edits halt the session and report the violating paths without automatic rollback.

## Independent Review & Completion Gate
- Leaving `implement` for `review` verifies no writer subprocess is running, releases the worktree write lock, captures `review_target` `snapshot_id`, and writes `implementation-report.md`.
- Each designated reviewer in `state.reviewers` must be independent of the implementer. They inspect the meeting diff, files in `work_root`, and observed test results, then issue `APPROVE`, `REQUEST_CHANGES`, or `REDESIGN` bound strictly to `snapshot_id`.
- `REQUEST_CHANGES` increments `revisions_used` (default max `3`) and authorizes one rework pass (`rework_pending=true`). Re-entering `implement` after review requires an unconsumed `REQUEST_CHANGES` within `max_revisions`.
- `phase complete` (in `full` mode) succeeds ONLY when:
  1. Every designated independent reviewer for the current review cycle issued `APPROVE` on `approved_snapshot_id` for the current `decision_id`.
  2. Current `work_root` `snapshot_id == approved_snapshot_id` (no post-review drift) and all changed files stay within `allowed_paths`.
  3. Host-executed `roundtable run-test` recorded `observed=true`, `exit_code=0`, `status="pass"`, and `mutated_tree=false` on the same current `snapshot_id`. Manual `record-test` attestations alone cannot satisfy full-mode completion.
