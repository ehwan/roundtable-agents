# Roundtable Agents

**Roundtable Agents is a skill for Codex, Claude Code, and Antigravity to discuss code changes in local roundtables on Linux or WSL, with one agent implementing each change and another reviewing it.**

[Quick start](#quick-start) · [Hosts and roles](#hosts-and-roles) · [Example](#example-in-action) · [Skill guide](roundtable/SKILL.md) · [Command reference](docs/commands.md)

<img src="docs/assets/roundtable-overview.svg" alt="Choose Antigravity, Codex, or Claude as the interactive host. Participants discuss, moderate, implement, and review through a shared roundtable workflow.">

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

### Try the Full Workflow

Open Codex in a project where you want to make a code change.

```text
$roundtable Discuss and implement CSV export for the report. Then run the tests
and have Claude review the change. Run the meeting in English.
```

Watch the discussion in the host session and approve implementation when the group has a decision. The skill guide covers where the skill is installed, how to invoke it in each host, and how to check your environment. [Skill guide](roundtable/SKILL.md#install-and-invoke)

On a project's first meeting, the skill previews the profile, mode, language, and isolation defaults. Continue with inherited settings, adjust the meeting, or save selected project defaults. To revisit that preview from the checkout, run `./roundtable/scripts/config.sh show --setup --repo /path/to/your/project`. [First-meeting setup](roundtable/SKILL.md#0-first-meeting-setup)

## Hosts and Roles

Choose which CLI to open as the interactive host. The host participates in discussion and launches the other configured CLIs.

| Interactive host | Available meeting rosters |
| --- | --- |
| Antigravity (`agy`) | Antigravity, Codex, and Claude, or Antigravity with either one |
| Codex (`codex`) | Codex and Claude |
| Claude Code (`claude`) | Claude and Codex |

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
