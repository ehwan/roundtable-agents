# Workflow Details

See the [README diagrams](../README.md#how-it-works) for the default workflow and the [command reference](commands.md) for flags and examples.

## Opening rounds and dynamic turns

`defaults.blind_rounds` or `init --blind-rounds N` sets the number of opening rounds. The default is `1`. Choose `0` to start with dynamic discussion or `2` through `4` for multiple blind rounds. With blind rounds enabled, `N` times the configured roster size must be less than `max_discussion_calls`. Standalone review starts in `review` with zero opening rounds.

- The host calls active participants one at a time. Each submits once using transcript and knowledge cutoffs frozen for the round. When the last submission arrives, the barrier advances and later prompts can show the round's submissions. Rounds after the first share a bounded prompt budget across the previous round's submissions. Recovery replays visible entries without the summary or its watermark.
- The barrier defers same-round questions, challenges, interrupts, and tool requests. A participant can respond in a later round once the request is visible. The host and moderator handle their deferred requests after the blind rounds.
- A safety `BLOCK` ends the blind rounds and sends control to the moderator. New `USER_INPUT` ends an unfinished round and resumes dynamic ordering. User-approved degradation removes that participant from the pending roster and preserves any submission already recorded.

### Parallel rounds (opt-in)

To speed up discussion, the host can run whole rounds concurrently with `roundtable step <ID> --execute --parallel-round --briefing-file <PATH>`. A round proceeds in four steps:

1. The host writes a briefing. The first briefing is usually the agenda.
2. Every active participant answers that same briefing at the same time, from one frozen transcript and knowledge view.
3. The runtime commits the replies in roster order.
4. The host summarizes the replies into the next briefing.

The first round replaces a blind opening only if that opening has not started yet.

If a participant fails, the round stays open. `step` then suggests `--parallel-round --retry-round`, which reruns only the missing participants against the same frozen round. A new `USER_INPUT` or another intervening entry discards staged replies and makes a retry stale. A `BLOCK` stops the round. The session is promoted to state schema v4, which older runtimes refuse to open. See the [command reference](commands.md#parallel-discussion-rounds-opt-in).

After the opening rounds, the scheduler prioritizes user directives, unresolved blocks, interrupts, targeted questions or challenges, host tool requests, then general follow-ups. The host mediates tool requests and runs moderator progress checks. Resumed participant calls receive transcript and knowledge deltas through separate cursors that advance on successful calls. See the [discussion rules](../roundtable/rules/discussion.md#dynamic-priority-queue).

## Role selection

The moderator assigns roles when recording a full-mode decision. The implementer and reviewer must be distinct active sub-CLI participants. The interactive host coordinates both roles, including when one assignee uses the same CLI as the host.

| Situation | Assignment |
| --- | --- |
| Three active participants, `cross_implement=prefer` | When the moderator adopts a participant's proposal with `--lead-proposer`, prefer a different participant as implementer. Assigning the proposer to implement records the decision with a non-blocking `CROSS_IMPLEMENT_ADVISORY`. |
| Two active participants | Assign the lead proposer to implement if active and the other participant to review. If the proposer has been degraded, retain the attribution and assign the two active participants. The advisory is disabled. |
| `cross_implement=off` | The host may assign the lead proposer to implement without an advisory. Independent review still applies. |
| Synthesized decision | Omit `--lead-proposer` to record `null`. Choose an active implementer and a separate reviewer. |

## Implementation and completion gates

1. Resolve active `BLOCK` entries and record the moderator's `DECISION`. For manual approval, obtain explicit user approval, record it as `USER_INPUT`, and enter `phase implement --user-approved --approval-ref <seq>`. The runtime validates the reference's entry type and its position after the decision. If the user set a [session approval policy](commands.md#session-approval-policy), the host may use an eligible grant for the first implementation after checking the plan's scope and side effects.
2. Roundtable writes in the invoked Git checkout. Initial entry requires a clean checkout unless the user permits `--allow-dirty`. The runtime acquires a checkout write lock and records the `pre_impl` baseline. Only the designated sub-CLI writes within `allowed_paths`. Meeting state under `.roundtable-tmp/` is outside that scope. Write turns check for external changes and verify session state integrity.
3. The host runs `run-test`. A passing result has exit code `0`, leaves the checkout unchanged, and is recorded against its `snapshot_id`. The host can send failures back to the implementer and rerun the tests. Entering `phase review` releases the write lock and captures the review target. The reviewer sees the diff and observed test results, then submits a verdict bound to the target snapshot.
4. Full-mode `phase complete` requires independent `APPROVE`, a passing host-observed test on that same snapshot, no later checkout drift, and changes within `allowed_paths`. `REQUEST_CHANGES` authorizes one bounded rework pass under `max_revisions` (three in the default `balanced` profile). Retest and review the resulting snapshot. `REDESIGN` returns to discussion for a new decision and approval.

See the [consensus rules](../roundtable/rules/consensus.md#independent-review--completion-gate) for the runtime checks. Follow live progress with `roundtable status --watch` or inspect the saved discussion and verdict with `roundtable view`.

## Multi-reviewer cycles

- With the default `review_policy=single`, the host designates a reviewer with `--reviewer`. To opt in to automatic assignment of all eligible participants, set `defaults.review_policy = "all"` or pass `--review-policy all`. To choose reviewers explicitly, repeat `--reviewer` or pass `--reviewers all` or `--reviewers a,b`. Explicit selections take precedence. In full mode the implementer is excluded.
- The host calls reviewers one at a time on the same snapshot. During the cycle, later reviewers' prompts and knowledge deltas hide peer verdicts. Recovery prompts also omit the summary and its watermark. Only reviewer-role calls can submit verdicts (`REVIEW_ROLE_REQUIRED`).
- Aggregate priority is `REDESIGN > REQUEST_CHANGES > PENDING > APPROVE`. `REDESIGN` closes the cycle early. Otherwise, if changes are requested, the runtime waits for all remaining verdicts and charges one revision for the cycle. Rework receives the cycle's combined findings. Completion requires unanimous `APPROVE` on the current snapshot.
- A cycle with verdicts protects its target against replacement (`REVIEW_CYCLE_OPEN`). Degrading a reviewer preserves any verdict already submitted and removes a pending reviewer from the cycle.

## Read-only endings and handoffs

- `discuss` and `brainstorm` end with a moderator summary. `plan` records a `DECISION` with proposed paths and criteria, then completes. For recipe-based discussion, [`closing_recommendation`](commands.md#recipe-closing-guidance) reports `wrap_up_soon`, `ready_to_close`, or `deferred` with the remaining actions. Follow `handoff_hint` to seed a new `full` meeting with the approved scope or decision when the user wants implementation.
- Standalone `review` uses `HEAD` by default in Git, including uncommitted and untracked changes in the diff. Pass `--base <ref>` to review against another base. With the default single-reviewer policy, designate a reviewer via `--reviewer`. With assigned reviewers, completion requires approval from all of them and an unchanged snapshot. Host testing is optional. If every assigned reviewer was degraded before submitting, reassign a reviewer or explicitly approve completion without review (`REVIEWERS_DEGRADED`).
- Report standalone `REQUEST_CHANGES` or `REDESIGN` to the user. If the user approves follow-up work, open a new `full` meeting. The standalone review stays read-only.
