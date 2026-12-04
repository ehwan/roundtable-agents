# Discussion & Dynamic Turn Rules

Scheduling, delivery, and budget mechanics are described in [workflow details](https://github.com/ehwan/roundtable-agents/blob/main/docs/workflows.md#opening-rounds-and-dynamic-turns). Check the effective limits with `roundtable config show --effective`.

## Roles
- **Host / Moderator (AGY, Codex, or Claude):** the user's interactive session. It runs sub-CLI calls, mediates `REQUEST_TOOL`, runs host tests, checks progress, records `DECISION`s, and pauses or resumes. It is never invoked as a sub-CLI and never implements or reviews repository changes.
- **Participants:** the two or three sub-CLIs selected at `init`, each isolated and non-interactive. They propose, challenge, ask targeted questions, back claims with file paths, tests, or `#seq` references, and serve as implementer or independent reviewer.

## Speech Act Types
| Type | Meaning |
| --- | --- |
| `PROPOSE` · `AGREE` · `DISAGREE` · `CHALLENGE` · `CONCEDE` | Propose, agree, disagree, refute with evidence, or withdraw an earlier position. |
| `QUESTION` · `INTERRUPT` | Direct question to `target`, or urgent request handled at the next safe turn boundary (never mid-call). |
| `REQUEST_TOOL` | Ask the host for a check or test. The host decides based on phase and permissions. |
| `CONSENSUS` · `PASS` | Ready for consensus, or nothing to add. |
| `BLOCK` · `DECISION` | Critical hold (requires `block_reason` and `unblock_condition`), or moderator ruling. |

## Turn Order
- **Blind opening rounds** (`defaults.blind_rounds`, 0–4, default 1; none in review mode): each active participant submits once per round without seeing same-round submissions. A safety `BLOCK` or new `USER_INPUT` ends them early.
- **Dynamic order:** `step` and `next-turn` choose the next speaker: user directives, unresolved `BLOCK`s, `INTERRUPT`s, targeted `QUESTION`/`CHALLENGE`, host `REQUEST_TOOL`s, then participants who have not signalled `PASS`/`CONSENSUS`.
- Resumed calls receive only new transcript entries and `knowledge_delta`. Prompts are capped at the profile's `max_input_bytes`.

## Limits & Degrade
- Profiles (`fast`, `balanced`, `deep`) set call, time, revision, stall, and prompt budgets. An 80% warning is emitted once per limit. When a budget is exhausted, no further calls start until the user approves `override-limit` or auto mode extends an eligible exhausted limit.
- On a sub-CLI failure, report the exact error to the user first. Drop the participant with `roundtable degrade <ID> --drop <cli> --reason "<ERR>" --user-approved` only after explicit user approval, and only while two active participants remain. A two-participant meeting pauses instead. Resume with `roundtable resume <ID>` after access is restored.
- Token budgets apply to every sub-CLI participant before the next call. `strict` blocks further calls after an unmeasured result.
