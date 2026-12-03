# Roundtable Agents

**Roundtable Agents is a skill for Codex, Claude Code, and Antigravity to discuss code changes in local roundtables, with one agent implementing each change and another reviewing it.**

[Motivation](#motivation) · [Quick start](#quick-start) · [Example](#example-in-action) · [Commands](#commands) · [Hosts and roles](#hosts-and-roles) · [Skill guide](roundtable/SKILL.md) · [Command reference](docs/commands.md)

<img src="docs/assets/roundtable-overview.svg" alt="Antigravity, Codex, and Claude seated around a roundtable with one marked as HOST, actively discussing, implementing, and reviewing through a four-stage gated workflow. Any seated agent can host, implement, or review.">

## Motivation

This project started after seeing [Gemini Neon's Chain-of-Thought](https://www.reddit.com/r/SearchAPIs/s/m4vTVgcSYR). Reading how differently Gemini, ChatGPT/Codex, and Claude think made it clear that each model family has its own personality, reasoning style, and putting them in the same meeting would be both fun and genuinely useful.

## Quick Start

**Prerequisites**

- **Python 3.10+**.
- **At least two** installed and signed-in CLIs from Antigravity (`agy`), Codex (`codex`), and Claude Code (`claude`). [Hosts and roles](#hosts-and-roles)

Clone this repository or extract its source ZIP. From the source directory, install the CLI and all three host skills.

```bash
python3 -I -B ./roundtable/scripts/roundtable_main.py install
roundtable verify --self
```

Add `~/.local/bin` to your `PATH` to use the CLI across projects. Run the installer again after updating the source.

On native Windows, run the installer from PowerShell with `python` (or `py -3`) instead of `python3`, which is usually only the Microsoft Store alias there. It installs `roundtable.cmd` for PowerShell and cmd.exe, and an extensionless `roundtable` launcher for Git Bash, both in `%USERPROFILE%\.local\bin`. [Windows notes](docs/commands.md#install-on-windows)

```powershell
python -I -B .\roundtable\scripts\roundtable_main.py install
roundtable verify --self
```

Git is required for Git repository meetings, snapshot verification, and diff-based review. Discussion and planning in ordinary folders work without Git. Git repositories store meeting data in `.roundtable-tmp/` by default.

### Example in Action

With the skill installed globally, open Antigravity, Codex, or Claude Code in any project and run a short brainstorm. Use `$roundtable` in Codex.

```text
/roundtable brainstorm Monorepo or separate repos for a five-person team? Recommend one.
```

<img src="docs/assets/screenshot-antigravity-cli.png" alt="Antigravity CLI running the prompt. Claude and Codex each take a turn, and all three participants converge in four discussion turns.">

<details>
<summary>The same prompt in Claude Code (CLI and desktop app)</summary>

<img src="docs/assets/screenshot-claude-code-cli.png" alt="Claude Code CLI running the same prompt and reporting that Claude and Codex converged on a monorepo.">
<img src="docs/assets/screenshot-claude-code-desktop.png" alt="Claude Code desktop app running the same prompt and listing why a monorepo works for five people.">

</details>

**Example output** (excerpt of the meeting record)

```text
Antigravity  PROPOSE    Recommend a lightweight monorepo by default for a
                        5-person team; compare polyrepo and hybrid.
Claude       AGREE      I agree with a lightweight monorepo as the default.
                        I add the guardrails that keep it working, the
                        specific triggers for splitting, and the point that
                        this choice is cheap to reverse.
Codex        AGREE      Start with a lightweight monorepo for one shared
                        product and split components that need separate
                        access or ownership.
Antigravity  CONSENSUS  Converged on lightweight monorepo by default,
                        incorporating hard ACL gate, affected-dependent CI,
                        and in-repo semver refinement.
```

## Commands

Use `$roundtable` in Codex and `/roundtable` in Claude Code and Antigravity.

| Command | What it does |
| --- | --- |
| `$roundtable <task>` | Run the default full workflow. After a read-only discussion and decision, you approve implementation. One participant implements in the active checkout, the host runs tests, and another participant reviews the exact tested snapshot. |
| `$roundtable review [focus]` | Get an independent review against `HEAD` by default, including uncommitted changes and untracked files. Use `--base <ref>` for a committed branch diff. |
| `$roundtable plan <task>` | Discuss the design in read-only mode and record a `DECISION` with proposed paths and acceptance criteria. |
| `$roundtable brainstorm <topic>` | Explore options and trade-offs in a fast, read-only discussion with an eight-call budget. |

For `plan` and `brainstorm`, `step` reports `closing_recommendation` to help you decide when to wrap up. [Recipe closing guidance](docs/commands.md#recipe-closing-guidance)

The first-run setup previews blind rounds, cross-implementation, reviewer assignment, and profile, with options to apply preferences for one meeting, all repositories, or the current repository. Set `defaults.review_policy = "all"` to assign all eligible participants when reviewers are omitted. [First-meeting setup](roundtable/SKILL.md#0-capability-check--first-meeting-setup) · [Workflow recipes](roundtable/SKILL.md#workflow-recipes) · [Install and invoke](roundtable/SKILL.md#install-and-invoke)

Use the Roundtable user config to pass environment variables to individual CLI participants, such as a separate `CODEX_HOME` for Codex. [Per-CLI environment settings](docs/commands.md#per-cli-environment-settings)

## Hosts and Roles

Choose which CLI to open as the interactive host. The host acts as the **orchestrator and moderator**, while all configured participants (`agy`, `codex`, `claude`) run as isolated sub-CLIs with their own `[models]`/`[effort]` settings, sandboxes, and token accounting.

| Interactive host | Available sub-CLI rosters | Invoke |
| --- | --- | --- |
| Antigravity (`agy`) | All three (`agy,codex,claude`), or any two | `/roundtable`. Run `/skills reload` or start a new conversation if the skill is missing. |
| Codex (`codex`) | All three (`agy,codex,claude`), or any two | `$roundtable`. Restart Codex if the skill is missing. Include `$roundtable` again when replying to an approval prompt so Codex keeps the skill active across turns. |
| Claude Code (`claude`) | All three (`agy,codex,claude`), or any two | `/roundtable`. Open a new session and check project trust if the skill is missing. |

The host moderates the meeting, mediates tools/tests, and records decisions. Any configured sub-CLI participant can discuss, implement, or independently review, and each change gets one writer and a different reviewer.

## How It Works

Discussions open with one blind round by default. Each participant submits before peer submissions become visible. Set `defaults.blind_rounds` or pass `--blind-rounds 0` to start with open discussion. [Opening round options](docs/commands.md#roundtable-init)

```mermaid
flowchart LR
    Discuss["Discuss in read-only turns"] --> Decide["Moderator records decision"]
    Decide -- "User approves" --> Implement["One writer implements"]
    Implement --> Test["Host runs tests"]
    Test -- "Pass" --> Review["Another participant reviews the same snapshot"]
    Review -- "APPROVE" --> Complete["Complete"]
    Review -- "REQUEST_CHANGES" --> Implement
    Review -- "REDESIGN" --> Discuss
```

Full mode runs directly in the invoked checkout; workspace isolation and merging are left to the host or user. The host records the test result and the reviewer binds their verdict to the tested snapshot. Use `roundtable status --watch` to follow turns in a separate terminal, `roundtable view` to inspect the saved discussion and verdict, or `roundtable self rollback` to revert a runtime upgrade. [Command reference](docs/commands.md)

## Three-Agent Example

Illustrative exchange from a three-way meeting:

```text
Antigravity  PROPOSE          Reuse the existing report columns for CSV export.
Codex        CHALLENGE        The display formatter drops leading zeros. Export raw values.
Claude       AGREE            Cover raw values, commas, and quoted cells in the tests.
Antigravity  DECISION         Codex implements. Claude reviews.
You          APPROVAL         Proceed with the implementation.
Codex        IMPLEMENTATION   Added CSV export and tests.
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
- [Contributor guidelines and test command](AGENT.md)

*Note: Following Google's December 1, 2026 Antigravity policy update explicitly permitting unmodified `agy` headless/subagent invocation from another harness, Antigravity participates on equal footing with Codex and Claude Code. [Google Antigravity Terms, Section 6](https://antigravity.google/terms) · [Provider policy rules](roundtable/rules/authentication.md#provider-policy-sources)*
