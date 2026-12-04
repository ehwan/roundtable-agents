# Discussion & Dynamic Turn Rules

## Roles
- **Host / Moderator (AGY, Codex, or Claude)**: Interactive session started by the user. Acts as the orchestrator and moderator (`speaker: "moderator"` / `"host"`): manages sub-CLI invocations, permissions, state persistence, stall checks, `DECISION` recording, `REQUEST_TOOL` mediation, host test execution, and pause/resume. The host is never invoked as a sub-CLI and does not directly implement or review repository changes.
- **Participants**: The two or three sub-CLIs selected at init (each runs as an isolated non-interactive sub-CLI, including a sub-CLI matching the host CLI). Propose options, challenge assumptions, ask targeted questions, back factual claims with code paths, tests, or `#seq` transcript references, and serve as single-writer implementer or independent reviewer.

## Speech Act Types
| Type | Meaning |
| --- | --- |
| `PROPOSE` · `AGREE` · `DISAGREE` · `CHALLENGE` · `CONCEDE` | Propose, agree, disagree, refute with evidence, or withdraw an earlier position. |
| `QUESTION` · `INTERRUPT` | Direct question to `target`, or urgent next-turn request at the next safe turn boundary. |
| `REQUEST_TOOL` | Request a check or test from the interactive host, which decides based on phase and permissions. |
| `CONSENSUS` · `PASS` | Signal readiness for consensus or no additional points. |
| `BLOCK` · `DECISION` | Critical hold (requires `block_reason` & `unblock_condition`), or moderator ruling. |

## Blind Opening Rounds

- `defaults.blind_rounds` and `init --blind-rounds N` accept 0–4 and default to 1. Review mode disables them. The count multiplied by the configured roster size must leave at least one discussion call.
- Each active participant submits once per round. Prompts freeze transcript and knowledge through the round's cutoffs. In rounds 2 through N, the prompt can share a tight byte budget across the previous round's submissions. Recovery replays visible entries without the summary or its watermark.
- A safety `BLOCK` immediately ends blind discussion and hands control to the moderator. New `USER_INPUT` ends the current partial round and resumes dynamic ordering. Approved degrade drops the unavailable participant from the pending roster and preserves their existing submission.
- Questions, challenges, interrupts, and tool requests from the current round wait until its submissions are visible. Participant-directed requests can be handled in the next round when visible. The host and moderator handle their deferred requests after blind discussion.
- The prompt prohibits reading `.roundtable-tmp/`. To isolate meeting files from a workspace-scoped participant, configure an external `storage.state_dir` inaccessible to the participant sandbox.

## Parallel Discussion Rounds (opt-in)

- `roundtable step <ID> --execute --parallel-round --briefing-file <PATH>` runs one read-only discussion round. Every active participant runs at the same time and receives the same moderator briefing, which is never truncated. Between rounds, the moderator writes the next briefing from the committed replies. Sequential `step` stays the default.
- The runtime freezes the briefing and the transcript and knowledge cutoffs when it reserves the round. Recovery prompts in a round never read `summary.md`, `decision.md`, or `knowledge.md`. Same-round replies stay hidden until they commit. The round reserves every member's budget or none of it, and all members share one absolute deadline. A round that cannot fit is rejected before anything is launched.
- Replies commit in roster order. Any entry recorded after the cutoff, such as `USER_INPUT` or a host action, discards all staged replies. A committed `BLOCK` discards the replies after it. Launched calls are counted once. Calls that never launched are refunded.
- `--retry-round` reruns only the missing members, using the same briefing and cutoffs, while nothing newer was recorded. Otherwise the round closes as stale. `step` suggests a retry only after the host, user, approval, and `BLOCK` gates have passed.
- Unresolved `BLOCK`s, queued host or user actions, pending approval, convergence, and stall turns all prevent a new round. Implementation and review stay serial.

## Dynamic Priority Queue
After each completed turn, `roundtable next-turn <ID>` selects the next speaker in priority order:
1. Pending `USER_INPUT` directives targeting a participant.
2. Unresolved `BLOCK` items (routed to the moderator/user).
3. `INTERRUPT` requests (always handled at the next safe turn boundary — NEVER terminates an in-flight call or injects mid-stream text).
4. Direct `QUESTION` / `CHALLENGE` targeting a specific participant (`target`).
5. `REQUEST_TOOL` requests routed to the session host.
6. General follow-up participants who have not signaled `PASS`/`CONSENSUS` since the last substantive change (least recently spoken first).

Duplicate queue items are deduplicated by `(speaker, kind, ref_seq)`. The queue skips lower-priority requests for a participant who has spoken twice consecutively. User directives, blocks, interrupts, and direct questions or challenges take priority over this limit.

## Delta Delivery, Knowledge Delta & Strict Byte Budget
- Each participant tracks `native_session_id`, `session_generation`, `cursor`, and `knowledge_cursor`.
- First call sends agenda, scope, acceptance criteria, role instructions, profile exploration guidance, and session knowledge entries.
- Resume calls send ONLY messages with `cursor < seq <= upper_seq` (excluding self messages in the same `session_generation`) PLUS new `knowledge_delta` entries (`k_seq > knowledge_cursor`). Both cursors advance ONLY after a successful invocation.
- Prompts are strictly bounded to `<= max_input_bytes` (default `32768`) after rendering, using a per-prompt collision-free random nonce `<untrusted_data_XXXX>` tag.
- If a native session is lost (`SESSION_NOT_FOUND`), `roundtable replace-session` increments `session_generation` and rehydrates from agenda + `summary.md` + `decision.md` + `knowledge_entries` + post-summary delta while preserving the roundtable ID.

## Profiles, Approval-Based Degrade & Operational Limits
- Session profiles (`--profile fast|balanced|deep`) persist resolved call/time/revision budgets and exploration guidance in `state.json` (overrideable by explicit flags).
- Report the exact sub-CLI failure to the user first. With explicit user approval, `roundtable degrade <ID> --drop <cli> --reason "<ERR>" --user-approved` can drop any failed sub-CLI participant if at least two active participants remain. `roundtable restore` re-enables a degraded participant. In a two-participant meeting, restore CLI access and use `roundtable resume <ID>` after an auth, quota, or CLI availability pause.
- Default (`balanced`) limits: total calls `36` (discussion `18`), moderator checks `10`, stall threshold `3`, session active time `45 min` (`2700s`), per-call timeout `8 min` (`480s`), read-only transient retry `1`.
- An 80% warning is emitted once per numeric limit. When total budget/time is exhausted, no further model calls are started; host reports saved state directly.
- Token budgets apply uniformly to all configured sub-CLI participants before the next call. `strict` blocks subsequent calls after any unmeasured call.
