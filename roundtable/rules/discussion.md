# Discussion & Dynamic Turn Rules

Scheduling, delivery, and budget mechanics are described in [workflow details](https://github.com/ehwan/roundtable-agents/blob/main/docs/workflows.md#opening-rounds-and-dynamic-turns). Check the effective limits with `roundtable config show --effective`.

## Speech Act Types
| Type | Meaning |
| --- | --- |
| `PROPOSE`, `AGREE`, `DISAGREE`, `CHALLENGE`, `CONCEDE` | Propose, agree, disagree, refute with evidence, or withdraw an earlier position. |
| `QUESTION`, `INTERRUPT` | Direct question to `target`, or urgent request handled at the next safe turn boundary (never mid-call). |
| `REQUEST_TOOL` | Ask the host for a check or test. The host decides based on phase and permissions. |
| `CONSENSUS`, `PASS` | Ready for consensus, or nothing to add. |
| `BLOCK`, `DECISION` | Critical hold (requires `block_reason` and `unblock_condition`), or moderator ruling. |

## Turn Order
- Blind opening rounds give each participant one submission without seeing same-round replies. A safety `BLOCK` or new `USER_INPUT` ends them early.
- Resumed calls receive only new transcript entries and `knowledge_delta`. Prompts are capped at the profile's `max_input_bytes`.

## Limits
- Profiles (`fast`, `balanced`, `deep`) set call, time, revision, stall, and prompt budgets. An 80% warning is emitted once per limit. When a budget is exhausted, no further calls start until the user approves `override-limit` or auto mode extends an eligible exhausted limit.
- Token budgets apply to every sub-CLI participant before the next call. `strict` blocks further calls after an unmeasured result.
