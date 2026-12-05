# Workflow Details

See the [README diagrams](../README.md#how-it-works) for the default workflow and the [command reference](commands.md) for flags and examples.

## Opening rounds and dynamic turns

`defaults.blind_rounds` or `init --blind-rounds N` sets the number of opening rounds. The default is `1`. Choose `0` to start with dynamic discussion or `2` through `4` for multiple blind rounds. With blind rounds enabled, `N` times the configured roster size must be less than `max_discussion_calls`. Standalone review starts in `review` with zero opening rounds.

- The host calls active participants one at a time. Each submits once using transcript and knowledge cutoffs frozen for the round. When the last submission arrives, the barrier advances and later prompts can show the round's submissions. Rounds after the first share a bounded prompt budget across the previous round's submissions. The first round includes host knowledge recorded before the first call is reserved. Recovery replays visible entries without the summary or its watermark.
- The barrier defers same-round questions, challenges, interrupts, and tool requests. A participant can respond in a later round once the request is visible. The host and moderator handle their deferred requests after the blind rounds.
- A safety `BLOCK` ends the blind rounds and sends control to the moderator. New `USER_INPUT` ends an unfinished round and resumes dynamic ordering. User-approved degradation removes that participant from the pending roster and preserves any submission already recorded. Summary writes resume after the blind opening ends.

### Dynamic priority queue

After the opening rounds, `roundtable next-turn` (and `step`) selects the next speaker in this order:

1. Pending `USER_INPUT` directives targeting a participant.
2. Unresolved `BLOCK` items, routed to the moderator or user.
3. `INTERRUPT` requests, handled at the next safe turn boundary. An interrupt never terminates an in-flight call or injects text mid-stream.
4. Direct `QUESTION` or `CHALLENGE` entries targeting a participant.
5. `REQUEST_TOOL` requests routed to the host.
6. Participants who have not signalled `PASS`/`CONSENSUS` since the last substantive change, least recently spoken first.

Queue items are deduplicated by `(speaker, kind, ref_seq)`. A participant who has spoken twice in a row is skipped for lower-priority requests. User directives, blocks, interrupts, and direct questions or challenges override that limit. The host mediates tool requests and runs moderator progress checks.

### Delta delivery

- Each participant tracks `native_session_id`, `session_generation`, `cursor`, and `knowledge_cursor`.
- The first call sends the agenda, scope, acceptance criteria, role instructions, profile guidance, and session knowledge.
- Resumed calls send only entries with `cursor < seq <= upper_seq`, excluding the participant's own entries in the same generation, plus new `knowledge_delta` entries. Both cursors advance only after a successful call.
- Full role instructions are sent again on recovery and whenever the role or phase changes. A resume with the same role and phase gets a one-line reminder instead. Every prompt carries the full security banner and write scope, and any role instructions it needs are never shortened. First and recovery calls also carry the agenda block, with scope and acceptance criteria first. If a tiny `max_input_bytes` cannot fit them, the call fails with `PROMPT_BUDGET_EXCEEDED` before it starts. Replacing a native session clears the record of delivered instructions.
- Each rendered prompt stays within `max_input_bytes` (32 KiB in `balanced`).
- If a native session is lost (`SESSION_NOT_FOUND`), `roundtable replace-session` increments `session_generation` and rehydrates from the agenda, `summary.md`, `decision.md`, knowledge entries, and the post-summary delta, keeping the roundtable ID.

## Interrupted calls

While a child process or its owning host is live, inspect the call with `status`. A call is stale when its child is gone and its `host_pid` is missing, exited, or belongs to the process checking the reservation. Run `recover` to reconcile a stale call; it does not finish a live call or launch a replacement. For a lost native session, follow [Delta delivery](#delta-delivery).

## Role selection

The moderator assigns roles when recording a full-mode decision. The implementer and reviewer must be distinct active sub-CLI participants. The interactive host coordinates both roles, including when one assignee uses the same CLI as the host.

| Situation | Assignment |
| --- | --- |
| Adopted proposal (`--lead-proposer`) | Any active participant may implement, including the proposer. Independent review by a different participant is the enforced gate. |
| Two active participants | Assign the lead proposer to implement if active and the other participant to review. If the proposer has been degraded, retain the attribution and assign the two active participants. |
| Synthesized decision | Omit `--lead-proposer` to record `null`. Choose an active implementer and a separate reviewer. |

## Approval modes

The default is `manual`. Set `mode = "auto"` in the user config's `[approval]` table. `init --approval-mode` overrides the user default for one meeting. A loaded repository config may require manual. Environment variables, recipes, and provider tool permissions cannot enable auto.

In auto, `step --execute` authorizes a current decision with restricted `allowed_paths`, a clean Git checkout on first entry, an available independent reviewer, and no unresolved blocks, questions, or pending user instructions. For a later decision, expanding the approved paths requires explicit approval. For new input within scope, the host records its disposition with `record --reply-to <USER_INPUT_SEQ>` or records an updated decision before the next write. Stop or switch to manual on request. Record new input after the live write finishes. A request to switch to manual waits for that boundary and revokes any prior automatic implementation approval.

Auto extends exhausted total calls, total active seconds, and discussion calls by half their starting limits, rounded up, to at most twice their starting limits. It does not clear unrelated pauses. Degradation, dirty checkout, drift, scope violations, state tampering, missing independent review, and irreversible actions remain gated. Automatic actions record the authorization source and decision in the transcript.

## Implementation and completion gates

1. Resolve active `BLOCK` entries and record the moderator's `DECISION` with restricted paths and an available independent reviewer. In manual, record user approval as `USER_INPUT` and enter `phase implement --user-approved --approval-ref <seq>`. In auto, run `step --execute` to authorize the decision under the session lock.
2. Roundtable writes in the invoked Git checkout. Initial entry requires a clean checkout unless the user permits `--allow-dirty`. The runtime acquires a checkout write lock and records the `pre_impl` baseline. Only the designated sub-CLI writes within `allowed_paths`. Meeting state under `.roundtable-tmp/` is outside that scope. Write turns check for external changes and verify session state integrity.
3. The host runs `run-test`. A passing result has exit code `0`, leaves the checkout unchanged, and is recorded against its `snapshot_id`. A failed test can return to the implementer within the current pass. Entering `phase review` releases the write lock and captures the review target. The reviewer sees the diff and observed test results, then submits a verdict bound to the target snapshot. During implementation or review, `REQUEST_TOOL` returns the turn to the host until the host replies to that request's sequence.
4. Full-mode `phase complete` requires independent `APPROVE`, a passing host-observed test on that same snapshot, no later checkout drift, and changes within `allowed_paths`. A closed `REQUEST_CHANGES` cycle or a fresh host-observed failure on the approved, unchanged snapshot authorizes one rework pass within `max_revisions`. Test rework references and consumes the corresponding `TEST_RESULT`. Retest and review the resulting snapshot. `REDESIGN` returns to discussion for a new decision. In auto, step to apply rework, redesign, or completion when eligible.

Runtime checks behind these gates:

- **Snapshots.** Snapshots use read-only index fingerprints (`git --no-optional-locks ls-files -s -z`, never `git write-tree`) and descriptor-relative `O_NOFOLLOW`/`O_NONBLOCK` traversal, so symlink targets are never read into diffs or backups.
- **Drift and integrity.** Before each write turn and before completion, the current snapshot is compared with the relevant recorded snapshot. After inspecting partial writes or drift, record a fresh `USER_INPUT` for any drift override and pass `--allow-drift-override --user-approved --approval-ref <SEQ>`. The input must follow the current decision, latest implementation approval, and latest recorded pause. Write turns also verify immutable session files and `state.json`, pausing with `SESSION_STATE_TAMPERED` on unexpected changes.
- **Scope.** Configured and requested `allowed_paths` rules are validated before the decision is committed and before the writer starts. Literal POSIX filenames and dotfiles are preserved, and `.roundtable-tmp` is forbidden. Scope is enforced on every write turn, on the `post_impl` and `review_target` snapshots, at `phase review`, and at `phase complete`. Out-of-scope edits halt the session and report the paths without automatic rollback. Git `HEAD` movement during implementation is itself a scope violation, even if a later commit restores the tree.
- **Review entry.** Leaving `implement` checks that no writer process is running, releases the write lock, captures the `review_target` snapshot, and writes `implementation-report.md`.
- **Completion.** Every designated reviewer of the current cycle approved `approved_snapshot_id` for the current `decision_id`, the current snapshot equals it with all changes inside `allowed_paths`, and a host `run-test` on that snapshot recorded `observed=true`, `exit_code=0`, `status="pass"`, and `mutated_tree=false`.

Follow live progress with `roundtable status --watch` or inspect the saved discussion and verdict with `roundtable view`.

## Multi-reviewer cycles

A review cycle opens when an implementation pass enters review or with the first verdict for a decision. The runtime tracks the decision sequence, snapshot ID, and cycle number. The stored verdict history is authoritative.

- With the default `review_policy=single`, the host designates a reviewer with `--reviewer`. With `all` and no explicit selection, standalone review assigns the active roster, and a full-mode decision with an implementer assigns the remaining eligible participants. To opt in to automatic assignment of all eligible participants, set `defaults.review_policy = "all"` or pass `--review-policy all`. To choose reviewers explicitly, repeat `--reviewer` or pass `--reviewers all` or `--reviewers a,b`. Explicit selections take precedence. In full mode the implementer is excluded.
- The host calls reviewers one at a time on the same snapshot. During the cycle, pending reviewers cannot see peer verdicts in prompts or knowledge deltas, even if invoked in another role. Recovery prompts also omit the summary and its watermark. Only reviewer-role calls can submit verdicts (`REVIEW_ROLE_REQUIRED`).
- Aggregate priority is `REDESIGN > REQUEST_CHANGES > PENDING > APPROVE`. `REDESIGN` closes the cycle early. Otherwise the runtime waits for all remaining verdicts. In full mode, `REQUEST_CHANGES` charges one revision per closed cycle and rework receives the combined findings. Full-mode completion requires unanimous `APPROVE` on the current snapshot.
- A cycle with verdicts rejects a replacement review target through `snapshot --kind review_target` or `phase review` (`REVIEW_CYCLE_OPEN`). A new `decide` also requires a `REDESIGN` verdict or `--user-approved`. Degrading a reviewer preserves any submitted verdict and removes a pending reviewer from the cycle. If no reviewer remains, control returns to the user.

## Read-only endings and handoffs

- `discuss` and `brainstorm` end with a moderator summary. `plan` records a `DECISION` with proposed paths and criteria. See [Recipe closing output](commands.md#recipe-closing-guidance).
- Before closing, resolve outstanding blocks and get each targeted question answered. Count a reply only if it comes after the question, from its addressee, and references the question with `reply_to`. Use `USER_INPUT` for an answer from the user.
- Use `handoff_hint` to seed a new `full` meeting with the recorded scope or decision. In auto, keep auto enabled for a follow-up already included in the original request. Ask for approval for new work or a manual handoff.
- Standalone `review` uses `HEAD` by default in Git, including uncommitted and untracked changes in the diff. Pass `--base <ref>` to review against another base. With the default single-reviewer policy, designate a reviewer via `--reviewer`. With assigned reviewers, completion requires a closed cycle and an unchanged review snapshot. The result retains `APPROVE`, `REQUEST_CHANGES`, or `REDESIGN`. Host testing is optional. If every assigned reviewer was degraded before submitting, reassign a reviewer or explicitly approve completion without review (`REVIEWERS_DEGRADED`).
- Report standalone `REQUEST_CHANGES` or `REDESIGN` findings. Any implementation follow-up starts in a new `full` meeting.
