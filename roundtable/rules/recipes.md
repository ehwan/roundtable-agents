# Workflow Recipes

Load this file when the user invokes a recipe (`/roundtable <recipe> ...`, or `$roundtable <recipe> ...` in Codex), or when `step` returns `closing_recommendation` or `handoff_hint`.

Pass `--recipe <recipe>` to both `roundtable config show --setup` and `roundtable init`. Recipe `recipe_overrides` apply to this meeting only.

| Recipe | Applied settings | Intended workflow |
| --- | --- | --- |
| `review` | `mode=review` | Independent review against `HEAD` by default, including uncommitted and untracked files. Use `--base <ref>` for a branch diff. With `review_policy=single`, choose `--reviewers <PARTICIPANT>`. Put any red-team checklist in the review task. |
| `plan` | `mode=plan` | Read-only design ending in a `DECISION` with `allowed_paths` and acceptance criteria. Relay material ambiguities to the user before deciding. |
| `brainstorm` | `mode=discuss`, `profile=fast` | Fast read-only comparison of options, trade-offs, and validation questions. |

## Closing recommendations

In the `discuss` phase of `brainstorm` and `plan`, `step` returns `closing_recommendation` (`review` never does).

- `wrap_up_soon`: steer toward its `template_sections`.
- `ready_to_close`: run `suggested_closing_commands` in auto, or get the user's agreement in manual.
- `deferred`: first resolve `unresolved_blocks` with `unblock` and get each `unresolved_questions` answer with `--reply-to <QUESTION_SEQ>`. A user's answer is a later `USER_INPUT`, and a `PASS` does not answer.

## Handoffs

Follow `handoff_hint` within the original request in auto. When a follow-up needs approval, include the hint and use the approval request format in SKILL.md.
