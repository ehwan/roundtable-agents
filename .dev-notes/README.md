# Developer Notes (`.dev-notes/`)

This hidden folder holds **development-only notes** for people working on Roundtable itself: design write-ups, case studies, and annotated meeting excerpts that are useful while developing but are not product documentation.

- **Not user documentation.** User-facing docs live in `README.md`, `docs/`, and `roundtable/` (skill, rules, prompts). Nothing here is part of the installed skill, the runtime archive, or the command reference, and the runtime never reads it.
- **Public and pushed.** The folder is committed with the repository, so it follows the same rules as other public files. Write in concise English, use no personal data (names, emails, account IDs, machine paths, usernames), and use only synthetic secrets.
- **Safe to prune.** Notes may go stale. Prefer linking to the commit or meeting snapshot they describe instead of duplicating code.

## Contents

| File | What it is |
| --- | --- |
| [`windows-support-roundtable-examples.md`](windows-support-roundtable-examples.md) | Annotated excerpts from the two Roundtable meetings that built and reviewed native Windows support. They are good sample dialogues of a host and a reviewer agent disagreeing, converging, and holding the bar. |
| [`slimming-backlog.md`](slimming-backlog.md) | Findings and decisions from the Roundtable slimming discussion. |
