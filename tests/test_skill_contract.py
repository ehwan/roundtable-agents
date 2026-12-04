"""Executable skill-to-runtime and script contract tests."""

from __future__ import annotations

import ast
import re
import unittest
from pathlib import Path

from tests._support import SCRIPTS_DIR, WORKSPACE_ROOT

from roundtable_rt.cli import DURABLE_SETUP_KEYS, SETUP_CONFIG_KEYS  # noqa: E402
from roundtable_rt.constants import RECIPES, RECIPE_DEFINITIONS  # noqa: E402


def _extract_cli_subcommands(cli_py: Path) -> set[str]:
    """Parse top-level add_parser calls in roundtable/scripts/roundtable_rt/cli.py via AST."""
    tree = ast.parse(cli_py.read_text(encoding="utf-8"))
    top_level: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_parser":
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            continue
        if isinstance(func.value, ast.Name) and func.value.id == "sub":
            top_level.add(node.args[0].value)
    return top_level


class RoundtableSkillContractTests(unittest.TestCase):
    def test_thin_skill_and_runtime_have_no_repo_script_invocations(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("./scripts/", skill_md)
        self.assertNotIn("meeting.sh", skill_md)
        self.assertIn("INV-1", skill_md)
        self.assertIn("roundtable capabilities --json", skill_md)

        # Ensure every backticked or fenced `roundtable <subcmd>` invocation in SKILL.md exists in cli.py parser.
        top_cmds = _extract_cli_subcommands(SCRIPTS_DIR / "roundtable_rt" / "cli.py")
        inline_cmds = set(re.findall(r"`roundtable ([a-z][a-z0-9-]+)(?:\s|`)", skill_md))
        fenced_blocks = "\n".join(re.findall(r"```bash\n(.*?)```", skill_md, re.DOTALL))
        fenced_cmds = set(re.findall(r"(?m)^\s*roundtable ([a-z][a-z0-9-]+)\b", fenced_blocks))
        mentioned = inline_cmds | fenced_cmds
        self.assertTrue(mentioned, "Expected roundtable CLI commands in SKILL.md")
        self.assertTrue(
            mentioned.issubset(top_cmds),
            f"SKILL.md mentions unknown roundtable subcommands: {sorted(mentioned - top_cmds)}",
        )

        # Ensure installed thin-skill files (rules/, prompts/) have zero ./scripts/ or legacy script refs.
        legacy_tokens = ("./scripts/", "meeting.sh", "invoke.sh", "status.sh", "view.sh", "config.sh")
        doc_offenders: list[str] = []
        for folder in (WORKSPACE_ROOT / "roundtable" / "rules", WORKSPACE_ROOT / "roundtable" / "prompts"):
            for md_file in sorted(folder.rglob("*.md")):
                md_text = md_file.read_text(encoding="utf-8")
                if any(tok in md_text for tok in legacy_tokens):
                    doc_offenders.append(str(md_file.relative_to(WORKSPACE_ROOT)))
        self.assertEqual(
            doc_offenders,
            [],
            f"Installed thin-skill files must not reference legacy scripts: {doc_offenders}",
        )

        # Ensure runtime package emits zero `./scripts/` or `meeting.sh` strings.
        rt_dir = SCRIPTS_DIR / "roundtable_rt"
        offenders: list[str] = []
        for py_file in sorted(rt_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            if "./scripts/" in text or "meeting.sh" in text:
                offenders.append(py_file.name)
        self.assertEqual(offenders, [], f"Runtime modules must not reference ./scripts/ or meeting.sh: {offenders}")

    def test_tier1_recipes_match_skill_table_and_runtime_definitions(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        self.assertIn("--recipe", skill_md)
        self.assertCountEqual(RECIPES, RECIPE_DEFINITIONS.keys())

        recipe_section = skill_md.split("\n### Workflow Recipes\n", 1)[1].split("\n## ", 1)[0]
        table_rows = re.findall(r"^\|([^|\n]*)\|([^|\n]*)\|", recipe_section, re.MULTILINE)
        recipe_rows = [(label.strip(), settings) for label, settings in table_rows[2:]]
        self.assertCountEqual([label for label, _ in recipe_rows], [f"`{name}`" for name in RECIPES])
        for label, applied_settings in recipe_rows:
            name = label[1:-1]
            with self.subTest(recipe=name):
                expected_settings = [
                    f"`{key.removeprefix('defaults.')}={value}`"
                    for key, value in RECIPE_DEFINITIONS[name]["overrides"].items()
                ]
                self.assertCountEqual([item.strip() for item in applied_settings.split(",")], expected_settings)

    def test_verify_env_checks_only_required_tools(self) -> None:
        script = (SCRIPTS_DIR / "verify_env.sh").read_text(encoding="utf-8")
        required_tools = re.search(r"^for bin in (.+); do$", script, re.MULTILINE)
        self.assertIsNotNone(required_tools)
        self.assertCountEqual(required_tools[1].split(), ['"${SELECTED[@]}"', "git", "bash", "python3"])
        self.assertNotRegex(script, r"\b(?:flock|timeout|sha256sum)\b")

    def test_skill_step_and_closing_runtime_identifiers(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        discussion = skill_md.split("### 2. Run Dynamic Discussion", 1)[1].split("### 3.", 1)[0]
        for token in (
            "roundtable step <ID> --execute",
            "--task",
            "#seq",
            "executed_turn",
            "awaiting_user_approval",
            "suggested_command",
            "next_speaker",
            "moderator",
            "invocation.error_type",
            "invocation.remediation_hint",
            "roundtable recover <ID>",
            "--watch",
            "REQUEST_TOOL",
            "--parallel-round --briefing-file <PATH>",
            "--parallel-round --retry-round",
            "parallel_round.round_status",
        ):
            with self.subTest(section="discussion", token=token):
                self.assertIn(token, discussion)

        for token in (
            "closing_recommendation",
            "wrap_up_soon",
            "ready_to_close",
            "deferred",
            "--reply-to <QUESTION_SEQ>",
            "handoff_hint",
        ):
            with self.subTest(section="recipe_closing", token=token):
                self.assertIn(token, skill_md)

    def test_skill_first_meeting_setup_runtime_identifiers(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        setup_section = skill_md.split("### 0. Capability Check & First-Meeting Setup", 1)[1].split("### 1.", 1)[0]
        for token in (
            "first_run",
            "first_global_run",
            "recipe_overrides",
            "base_settings",
            "durable_setup_keys",
            "persistence_note",
            "state_dir.writable",
            "recommended",
            "description",
            "--user",
            "--repo",
            *SETUP_CONFIG_KEYS,
            *DURABLE_SETUP_KEYS,
        ):
            with self.subTest(token=token):
                self.assertIn(token, setup_section)

    def test_skill_multi_turn_approval_continuity_contract(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        frontmatter = skill_md.split("---", 2)[1]
        self.assertIn("approves", frontmatter)
        self.assertIn("in this conversation", frontmatter)

        decide_section = skill_md.split("### 3. Decide, Implement, Test, and Independently Review", 1)[1].split(
            "### 4.", 1
        )[0]
        for token in (
            "awaiting_user_approval",
            "suggested_command",
            "--approval-ref <USER_INPUT_SEQ>",
            "$roundtable",
            "--mode full",
        ):
            with self.subTest(section="decide_implement", token=token):
                self.assertIn(token, decide_section)

        consensus_md = (WORKSPACE_ROOT / "roundtable" / "rules" / "consensus.md").read_text(encoding="utf-8")
        self.assertIn("--approval-ref", consensus_md)
        self.assertIn("editing files solo", consensus_md)


if __name__ == "__main__":
    unittest.main()
