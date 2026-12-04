# Roundtable Agents

**Roundtable Agents is a skill for Codex, Claude Code, and Antigravity to discuss code changes in local roundtables, with one agent implementing each change and another reviewing it.**

[Motivation](#motivation) · [Quick start](#quick-start) · [Example](#example-in-action) · [Commands](#commands) · [Hosts and roles](#hosts-and-roles) · [How it works](#how-it-works) · [Skill guide](roundtable/SKILL.md) · [Command reference](docs/commands.md)

<img src="docs/assets/roundtable-overview.svg" alt="An interactive host launches separate participants for blind and dynamic discussion, then coordinates approved single-writer changes, host testing, and independent snapshot review.">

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
<summary>The same prompt in the Claude Code desktop app</summary>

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
| `$roundtable <task>` | Run the default full workflow. After a read-only discussion and decision, implementation follows the meeting's approval mode. One participant implements in the active checkout, the host runs tests, and another participant reviews the exact tested snapshot. |
| `$roundtable review [focus]` | Get an independent review against `HEAD` by default, including uncommitted changes and untracked files. Use `--base <ref>` for a committed branch diff. |
| `$roundtable plan <task>` | Discuss the design in read-only mode and record a `DECISION` with proposed paths and acceptance criteria. |
| `$roundtable brainstorm <topic>` | Explore options and trade-offs in a fast, read-only discussion with an eight-call budget. |

For `plan` and `brainstorm`, `step` reports `closing_recommendation` to help you decide when to wrap up. [Recipe closing guidance](docs/commands.md#recipe-closing-guidance)

During blind opening rounds, participants submit one at a time without seeing replies from the same round. [Opening rounds and dynamic turns](docs/workflows.md#opening-rounds-and-dynamic-turns)

The first-run setup previews blind rounds, reviewer assignment, and profile. Apply preferences to one meeting, the current repository, or all repositories. [First-meeting setup](roundtable/SKILL.md#0-capability-check--first-meeting-setup) · [Workflow recipes](roundtable/SKILL.md#workflow-recipes) · [Install and invoke](docs/commands.md#install-from-source)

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

Manual approval is the default. Set `approval.mode = "auto"` to advance routine gates within the recorded decision. [Approval modes](docs/workflows.md#approval-modes)

### Full workflow and meeting modes

```mermaid
flowchart TD
    subgraph S1["Stage 1 · Discuss (read-only)"]
        Blind["Blind opening rounds"] --> Dynamic["Dynamic discussion"]
    end
    subgraph S2["Stage 2 · Plan & Decide"]
        Decide["Record DECISION and roles"] --> Approval["Authorize implementation"]
    end
    subgraph S3["Stage 3 · Implement & Test"]
        Write["Single-writer implementation"] --> Test["Host runs tests"]
    end
    subgraph S4["Stage 4 · Review (read-only)"]
        Pin["Pin review snapshot"] --> Review["Independent review"]
    end
    Dynamic --> Decide
    Approval --> Write
    Test -->|Pass| Pin
    Review -->|APPROVE| Complete["Complete"]
```

`full` (the default) runs every stage. The read-only modes run a subset:

| Mode | Stages run | Ends with |
| --- | --- | --- |
| `full` | 1 → 2 → 3 → 4 | `APPROVE` on the tested snapshot |
| `discuss` / `brainstorm` | 1 | Moderator summary |
| `plan` | 1 → 2 (up to `DECISION`) | Recorded decision, no implementation |
| `review` | 4 (diff against `HEAD` by default, or `--base`) | `APPROVE`, or reported findings for `REQUEST_CHANGES` / `REDESIGN`. Host testing is optional. |

Start a new `full` meeting to act on a read-only result. In auto, the host can carry forward implementation already included in the original request. [Read-only endings and handoffs](docs/workflows.md#read-only-endings-and-handoffs)

### Discussion and planning

```mermaid
sequenceDiagram
    actor U as User
    participant H as Interactive host / moderator (e.g. agy)
    participant A as agy sub-CLI
    participant C as codex sub-CLI
    participant L as claude sub-CLI
    U->>H: Start a meeting
    Note over H,L: Each participant runs in a separate subprocess, including the host's CLI type
    loop Each blind round (blind_rounds = N, default N = 1)
        Note over H,L: Example turn order. One submission at a time. Same-round peers stay hidden.
        H->>A: Spawn read-only turn
        A-->>H: Submit
        H->>C: Spawn read-only turn
        C-->>H: Submit
        H->>L: Spawn read-only turn
        L-->>H: Submit
        H->>H: Close barrier and reveal submissions to later turns
    end
    Note over H,L: A safety BLOCK or new user input can end blind rounds early
    loop Dynamic discussion
        H->>C: Call next participant from the priority queue (example)
        C-->>H: Respond to visible discussion
    end
    H->>H: Synthesize findings
    H-->>U: Summary (discuss / brainstorm) or decision (plan / full)
```

### Implementation, testing, and review

```mermaid
flowchart TD
    Decide["Moderator assigns writer and reviewer(s)"]
    Decide --> Approval["Authorize implementation"]
    Approval --> Write["Writer implements"]
    Write --> Test["Host runs tests"]
    Test -->|Fail| Write
    Test -->|Pass| Target["Pin snapshot"]
    subgraph Review["Blind independent review"]
        R1["Default reviewer"]
        RN["Additional reviewers (opt-in)"]
    end
    Target --> R1
    Target -.-> RN
    R1 --> Aggregate["Aggregate verdicts"]
    RN -.-> Aggregate
    Aggregate -->|"All APPROVE"| Complete["Complete"]
    Aggregate -->|"REQUEST_CHANGES"| Write
    Aggregate -->|"REDESIGN"| Discuss["Discuss again"]
```

One reviewer runs by default. To opt in to multiple reviewers, set `review_policy=all`, repeat `--reviewer`, or pass `--reviewers`. The writer stays within the decision's `allowed_paths`. See [multi-reviewer cycles](docs/workflows.md#multi-reviewer-cycles).

## Reference

- [Skill guide](roundtable/SKILL.md)
- [Installation, host skill directories, and the real-host smoke checklist](docs/commands.md#1-environment--installation)
- [Workflow details and policy options](docs/workflows.md)
- [Commands, sample output, and profiles](docs/commands.md)
- [Security boundaries, CLI argv, and provider policy sources](docs/security.md)
- [Configuration commands](docs/commands.md#2-configuration-commands-roundtable-config) (`roundtable config init` writes a commented template)
- [Contributor guidelines and test command](AGENT.md)

*Note: Following Google's December 1, 2026 Antigravity policy update explicitly permitting unmodified `agy` headless/subagent invocation from another harness, Antigravity participates on equal footing with Codex and Claude Code. [Google Antigravity Terms, Section 6](https://antigravity.google/terms) · [Provider policy sources](docs/security.md#provider-policy-sources)*
