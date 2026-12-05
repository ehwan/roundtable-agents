# Discussion & Dynamic Turn Rules

Scheduling, delivery, and budget mechanics are described in [workflow details](https://github.com/ehwan/roundtable-agents/blob/main/docs/workflows.md#opening-rounds-and-dynamic-turns). Check the effective limits with `roundtable config show --effective`.

## Speech Acts
- The response schema lists the participant types. `DECISION` is recorded only by the moderator.
- `QUESTION` goes to `target`. `INTERRUPT` is handled at the next safe turn boundary, never mid-call.
- The host decides each `REQUEST_TOOL` based on phase and permissions.
- `BLOCK` is a critical hold that requires `block_reason` and `unblock_condition`.

## Turn Order
- Blind opening rounds give each participant one submission without seeing same-round replies. A safety `BLOCK` or new `USER_INPUT` ends them early.
- Resumed calls receive only new transcript entries and `knowledge_delta`. Prompts are capped at the profile's `max_input_bytes`.

## Limits
- Profiles (`fast`, `balanced`, `deep`) set call, time, revision, stall, and prompt budgets. An 80% warning is emitted once per limit. When a budget is exhausted, no further calls start until the user approves `override-limit` or auto mode extends an eligible exhausted limit.
- Token budgets apply to every sub-CLI participant before the next call. `strict` blocks further calls after an unmeasured result.
