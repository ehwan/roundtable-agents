# Consensus, Single-Writer Implementation & Independent Review Rules

Runtime mechanics (snapshot fingerprints, drift checks, multi-reviewer aggregation) are described in [workflow details](https://github.com/ehwan/roundtable-agents/blob/main/docs/workflows.md#implementation-and-completion-gates).

## Single Writer
- Roundtable writes in the invoked checkout. Workspace isolation and the final merge or PR belong to the host or user.
- For in-scope drift, inspect the snapshot, record the user's explicit approval, and use `--allow-drift-override` with `--user-approved --approval-ref <USER_INPUT_SEQ>`.

## Independent Review & Completion Gate
- Only a host-observed `run-test` pass on the approved snapshot satisfies full-mode completion.
