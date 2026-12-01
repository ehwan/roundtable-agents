# Roundtable Agents

**Roundtable Agents is a skill for Codex, Claude Code, and Antigravity to discuss code changes in local roundtables on Linux, macOS, or WSL, with one agent implementing each change and another reviewing it.**

[Motivation](#motivation) · [Quick start](#quick-start) · [Example](#example-in-action) · [Commands](#commands) · [Hosts and roles](#hosts-and-roles) · [Skill guide](roundtable/SKILL.md) · [Command reference](docs/commands.md)

<img src="docs/assets/roundtable-overview.svg" alt="Choose Antigravity, Codex, or Claude as the interactive host. Participants discuss, moderate, implement, and review through a shared roundtable workflow.">

## Motivation

This project started after seeing [Gemini Neon's Chain-of-Thought](https://www.reddit.com/r/SearchAPIs/s/m4vTVgcSYR). Reading how differently Gemini, ChatGPT/Codex, and Claude think made it clear that each model family has its own personality, reasoning style, and putting them in the same meeting would be both fun and genuinely useful.

## Quick Start

To run a roundtable, install and sign in to **at least two** of Codex (`codex`), Claude Code (`claude`), and Antigravity (`agy`). If you use Antigravity, start the meeting there as the interactive host. [Hosts and roles](#hosts-and-roles)

Run the installer from the checkout to set up the Roundtable skill for Antigravity, Codex, and Claude Code in one step.

```bash
# Available across your projects
./roundtable/scripts/sync_skill.sh global

# Or install for one project
./roundtable/scripts/sync_skill.sh local /path/to/your/project
```

Installation copies local files using Bash, Git, and Python 3.10+. The example below uses `codex` and `claude`.

### Example in Action

With the skill installed globally or for this checkout, open Codex here to try a discussion-only roundtable.

**Prompt**

```text
$roundtable Discuss what would make a good one-line GitHub description for this project.
Use discussion mode.
```

**Example output**

```text
Codex   PROPOSE    Lead with the workflow or name Codex, Claude Code, and
                   Antigravity. The workflow shows who implements and reviews.
Claude  CONSENSUS  Describe the workflow in one sentence. Listing all three
                   agents could imply every host can run a three-agent session.
Codex   DECISION   Run a local roundtable where AI coding agents discuss a
                   change before one implements it and another reviews it.
```

## Commands

Use `$roundtable` in Codex and `/roundtable` in Claude Code and Antigravity.

| Command | What it does |
| --- | --- |
| `$roundtable <task>` | Run the default full workflow. After a read-only discussion and decision, you approve implementation. One participant implements, the host runs tests, and another participant reviews. Applying changes from the default isolated Git worktree requires separate approval. |
| `$roundtable review [focus]` | Get an independent review against `HEAD` by default, including uncommitted changes and untracked files. Use `--base <ref>` for a committed branch diff. |
| `$roundtable plan <task>` | Discuss the design in read-only mode and record a `DECISION` with proposed paths and acceptance criteria. |
| `$roundtable brainstorm <topic>` | Explore options and trade-offs in a fast, read-only discussion with an eight-call budget. |

For `plan` and `brainstorm`, `step` reports `closing_recommendation` to help you decide when to wrap up. [Recipe closing guidance](docs/commands.md#recipe-closing-guidance)

At a project's first meeting, the skill previews the profile, mode, language, and isolation defaults. [First-meeting setup](roundtable/SKILL.md#0-first-meeting-setup) · [Workflow recipes](roundtable/SKILL.md#workflow-recipes) · [Install and invoke](roundtable/SKILL.md#install-and-invoke)

## Hosts and Roles

Choose which CLI to open as the interactive host. The host participates in discussion and launches the other configured CLIs.

| Interactive host | Available meeting rosters | Invoke |
| --- | --- | --- |
| Antigravity (`agy`) | Antigravity, Codex, and Claude, or Antigravity with either one | `/roundtable`. Run `/skills reload` or start a new conversation if the skill is missing. |
| Codex (`codex`) | Codex and Claude | `$roundtable`. Restart Codex if the skill is missing. |
| Claude Code (`claude`) | Claude and Codex | `/roundtable`. Open a new session and check project trust if the skill is missing. |

Every seated agent can moderate, implement, or review. The moderator defaults to the host and can be assigned to another participant. Each change gets one writer and a different reviewer.

Roundtable seats Antigravity through its interactive host. Google's FAQ says wrapping `agy` inside third-party coding agents is unsupported under consumer plans. Some enterprise access follows separate administrator terms. [Google FAQ](https://antigravity.google/docs/faq) · [Additional Terms, Section 6](https://antigravity.google/terms) · [Provider policy rules](roundtable/rules/authentication.md#provider-policy-sources)

## How It Works

```mermaid
flowchart LR
    Discuss["Discuss in read-only turns"] --> Decide["Moderator records decision"]
    Decide -- "User approves" --> Implement["One writer implements"]
    Implement --> Test["Host runs tests"]
    Test -- "Pass" --> Review["Another participant reviews the same snapshot"]
    Review -- "APPROVE" --> Complete["Complete"]
    Review -- "REQUEST_CHANGES" --> Implement
    Review -- "REDESIGN" --> Discuss
    Complete -. "User approves apply-worktree" .-> Apply["Apply to project"]
```

Full mode defaults to an isolated Git worktree. The host records the test result and the reviewer binds their verdict to the tested snapshot. Use `status.sh --watch` to follow turns in a separate terminal or `view.sh` to inspect the saved discussion and verdict. [Command reference](docs/commands.md)

## Three-Agent Example

Illustrative exchange from a three-way meeting where you opened Antigravity as the host:

```text
Antigravity  PROPOSE          Reuse the existing report columns for CSV export.
Codex        CHALLENGE        The display formatter drops leading zeros. Export raw values.
Claude       AGREE            Cover raw values, commas, and quoted cells in the tests.
Antigravity  DECISION         Codex implements. Claude reviews.
You          APPROVAL         Proceed with the implementation.
Codex        IMPLEMENTATION   Added CSV export and tests in the isolated worktree.
Antigravity  TEST_RESULT      Tests passed on snapshot 7a46c2d8e61f92a0.
Claude       REQUEST_CHANGES  Add a test for embedded newlines.
Codex        IMPLEMENTATION   Added the newline case.
Antigravity  TEST_RESULT      Tests passed on snapshot f4b3d79c01e2a655.
Claude       APPROVE          Reviewed and approved snapshot f4b3d79c01e2a655.
```

## Reference

- [Skill guide and installation](roundtable/SKILL.md)
- [Commands, sample output, and profiles](docs/commands.md)
- [Commented configuration template](roundtable/templates/config.toml)
- [Contributor guidelines](AGENT.md)

Run the automated tests from the checkout:

```bash
PYTHONDONTWRITEBYTECODE=1 python3 -B -m unittest discover -s tests -v
```
