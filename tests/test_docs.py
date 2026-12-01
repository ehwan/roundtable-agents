"""Documentation consistency, English-only public docs, SVG hygiene, thin-skill & CLI parity tests."""

from __future__ import annotations

import ast
import re
import unittest
import xml.etree.ElementTree as ET
from pathlib import Path

from tests._support import SCRIPTS_DIR, WORKSPACE_ROOT

from roundtable_rt.constants import RECIPES, RECIPE_DEFINITIONS  # noqa: E402

KOREAN_RE = re.compile(r"[\uac00-\ud7a3]")


def _extract_cli_subcommands(cli_py: Path) -> tuple[set[str], set[str]]:
    """Parse add_parser calls in roundtable/scripts/roundtable_rt/cli.py via AST."""
    tree = ast.parse(cli_py.read_text(encoding="utf-8"))
    top_level: set[str] = set()
    config_sub: set[str] = set()
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not isinstance(func, ast.Attribute) or func.attr != "add_parser":
            continue
        if not node.args or not isinstance(node.args[0], ast.Constant) or not isinstance(node.args[0].value, str):
            continue
        name = node.args[0].value
        if isinstance(func.value, ast.Name) and func.value.id == "sub":
            top_level.add(name)
        elif isinstance(func.value, ast.Name) and func.value.id == "cfg_sub":
            config_sub.add(name)
    return top_level, config_sub


class RoundtableDocumentationTests(unittest.TestCase):
    def test_public_docs_contain_no_korean_text(self) -> None:
        targets: list[Path] = [
            WORKSPACE_ROOT / "README.md",
            WORKSPACE_ROOT / "AGENT.md",
            WORKSPACE_ROOT / "scripts" / "dev_sync.sh",
            WORKSPACE_ROOT / "roundtable" / "SKILL.md",
        ]
        for folder in (
            WORKSPACE_ROOT / "docs",
            WORKSPACE_ROOT / "roundtable" / "rules",
            WORKSPACE_ROOT / "roundtable" / "prompts",
            WORKSPACE_ROOT / "roundtable" / "templates",
        ):
            if folder.exists():
                targets.extend(sorted(p for p in folder.rglob("*") if p.is_file()))

        offenders: list[str] = []
        for path in targets:
            text = path.read_text(encoding="utf-8")
            if KOREAN_RE.search(text):
                offenders.append(str(path.relative_to(WORKSPACE_ROOT)))
        self.assertEqual(offenders, [], f"Public doc/script files must be in English: {offenders}")

    def test_readme_has_policy_link_visuals_prerequisites_and_command_reference_link(self) -> None:
        readme = (WORKSPACE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("https://antigravity.google/terms", readme)
        self.assertIn("docs/assets/roundtable-overview.svg", readme)
        self.assertIn("docs/commands.md", readme)
        self.assertIn("```mermaid", readme)
        self.assertIn("REQUEST_CHANGES", readme)
        self.assertIn("REDESIGN", readme)
        self.assertNotIn("apply-worktree", readme)
        self.assertIn("Python 3.10+", readme)
        self.assertIn("**Prerequisites**", readme)

    def test_readme_starts_meetings_with_the_skill_and_labels_the_three_way_example(self) -> None:
        readme = (WORKSPACE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("python3 -I -B ./roundtable/scripts/roundtable_main.py install", readme)
        self.assertIn("docs/commands.md#install-from-a-release", readme)
        self.assertNotIn("sync_skill.sh", readme)
        self.assertIn("roundtable verify --self", readme)
        self.assertIn("$roundtable Discuss", readme)
        self.assertIn("roundtable/SKILL.md#install-and-invoke", readme)
        self.assertIn("Illustrative exchange from a three-way meeting:", readme)
        self.assertIn("December 1, 2026", readme)
        self.assertNotIn("./roundtable/scripts/meeting.sh init", readme)

    def test_public_docs_reflect_full_agy_parity(self) -> None:
        for rel in (
            "README.md",
            "AGENT.md",
            "docs/commands.md",
            "docs/assets/roundtable-overview.svg",
            "roundtable/SKILL.md",
            "roundtable/rules/authentication.md",
            "roundtable/rules/discussion.md",
            "roundtable/templates/config.toml",
        ):
            text = (WORKSPACE_ROOT / rel).read_text(encoding="utf-8")
            with self.subTest(path=rel):
                self.assertNotIn("AGY_SUBCLI_NOT_SUPPORTED", text)
                self.assertNotIn("AGY participates only as", text)
                self.assertNotIn("AGY is host-only", text)
                self.assertNotIn("Antigravity joins through its interactive host", text)

    def test_overview_svg_is_valid_and_github_safe(self) -> None:
        svg_path = WORKSPACE_ROOT / "docs" / "assets" / "roundtable-overview.svg"
        self.assertTrue(svg_path.is_file(), "docs/assets/roundtable-overview.svg must exist")
        raw = svg_path.read_text(encoding="utf-8")
        root = ET.fromstring(raw)
        self.assertTrue(root.tag.endswith("svg"))
        self.assertIn("viewBox", root.attrib)
        tags = {el.tag.split("}")[-1].lower() for el in root.iter()}
        self.assertIn("title", tags)
        self.assertNotIn("script", tags)
        self.assertNotIn("foreignobject", tags)

    def test_thin_skill_and_runtime_have_no_repo_script_invocations(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        self.assertNotIn("./scripts/", skill_md)
        self.assertNotIn("meeting.sh", skill_md)
        self.assertIn("INV-1", skill_md)
        self.assertIn("Python 3.10+", skill_md)
        self.assertIn("roundtable capabilities --json", skill_md)

        # Ensure every backticked or fenced `roundtable <subcmd>` invocation in SKILL.md exists in cli.py parser.
        top_cmds, _ = _extract_cli_subcommands(SCRIPTS_DIR / "roundtable_rt" / "cli.py")
        inline_cmds = set(re.findall(r"`roundtable ([a-z][a-z0-9-]+)(?:\s|`)", skill_md))
        fenced_blocks = "\n".join(re.findall(r"```bash\n(.*?)```", skill_md, re.DOTALL))
        fenced_cmds = set(re.findall(r"(?m)^\s*roundtable ([a-z][a-z0-9-]+)\b", fenced_blocks))
        mentioned = inline_cmds | fenced_cmds
        self.assertTrue(mentioned, "Expected roundtable CLI commands in SKILL.md")
        self.assertTrue(
            mentioned.issubset(top_cmds),
            f"SKILL.md mentions unknown roundtable subcommands: {sorted(mentioned - top_cmds)}",
        )

        # Ensure installed thin-skill docs (SKILL.md, rules/, prompts/) have zero ./scripts/ or legacy script refs.
        doc_offenders: list[str] = []
        for folder in (WORKSPACE_ROOT / "roundtable" / "rules", WORKSPACE_ROOT / "roundtable" / "prompts"):
            for md_file in sorted(folder.rglob("*.md")):
                md_text = md_file.read_text(encoding="utf-8")
                if any(tok in md_text for tok in ("./scripts/", "meeting.sh", "invoke.sh", "status.sh", "view.sh", "config.sh")):
                    doc_offenders.append(str(md_file.relative_to(WORKSPACE_ROOT)))
        self.assertEqual(doc_offenders, [], f"Installed thin-skill docs must not reference legacy scripts: {doc_offenders}")

        # Ensure runtime package emits zero `./scripts/` or `meeting.sh` strings.
        rt_dir = SCRIPTS_DIR / "roundtable_rt"
        offenders: list[str] = []
        for py_file in sorted(rt_dir.glob("*.py")):
            text = py_file.read_text(encoding="utf-8")
            if "./scripts/" in text or "meeting.sh" in text:
                offenders.append(py_file.name)
        self.assertEqual(offenders, [], f"Runtime modules must not reference ./scripts/ or meeting.sh: {offenders}")

    def test_wrapper_lists_match_scripts_in_command_reference(self) -> None:
        wrappers = {path.name for path in SCRIPTS_DIR.glob("*.sh") if path.is_file()}
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")

        dev_wrapper = WORKSPACE_ROOT / "scripts" / "dev_sync.sh"
        self.assertTrue(dev_wrapper.is_file())
        reference_wrappers = set(
            re.findall(r"`(?:\./)?(?:(?:roundtable/)?scripts/)?([\w.-]+\.sh)(?: [^`\n]+)?`", commands_md)
        )
        self.assertEqual(reference_wrappers, wrappers | {dev_wrapper.name})

    def test_command_reference_headings_match_cli_subcommands(self) -> None:
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        top_cmds, cfg_cmds = _extract_cli_subcommands(SCRIPTS_DIR / "roundtable_rt" / "cli.py")
        self.assertTrue(top_cmds, "Expected top-level subcommands from cli.py")
        self.assertTrue(cfg_cmds, "Expected config subcommands from cli.py")

        headings = "\n".join(re.findall(r"^#{2,3} .+$", commands_md, re.MULTILINE))
        documented_top = set(re.findall(r"`roundtable ([\w-]+)`", headings))
        documented_config = set(re.findall(r"`(?:roundtable )?config ([\w-]+)`", headings))
        self.assertEqual(documented_top, top_cmds)
        self.assertEqual(documented_config, cfg_cmds)

    def test_tier1_recipes_documented_in_skill_and_command_reference(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        self.assertIn("--recipe", skill_md)
        self.assertIn("--recipe", commands_md)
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
                self.assertIn(f"`{name}`", commands_md)

    def test_environment_wording_is_posix_neutral(self) -> None:
        for path in (
            WORKSPACE_ROOT / "README.md",
            WORKSPACE_ROOT / "roundtable" / "SKILL.md",
            WORKSPACE_ROOT / "docs" / "commands.md",
            SCRIPTS_DIR / "verify_env.sh",
        ):
            with self.subTest(path=path.relative_to(WORKSPACE_ROOT)):
                text = path.read_text(encoding="utf-8").replace("Linux, macOS, or WSL", "")
                self.assertNotRegex(text, r"(?i)\b(?:Ubuntu|WSL\d*)\b|microsoft-standard")

    def test_verify_env_checks_only_required_tools(self) -> None:
        script = (SCRIPTS_DIR / "verify_env.sh").read_text(encoding="utf-8")
        required_tools = re.search(r"^for bin in (.+); do$", script, re.MULTILINE)
        self.assertIsNotNone(required_tools)
        self.assertCountEqual(required_tools[1].split(), ['"${SELECTED[@]}"', "git", "bash", "python3"])
        self.assertNotRegex(script, r"\b(?:flock|timeout|sha256sum)\b")

    def test_step_workflow_and_task_contract_are_documented(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        discussion = skill_md.split("### 2. Run Dynamic Discussion", 1)[1].split("### 3.", 1)[0]
        step_reference = commands_md.split("### `roundtable step`", 1)[1].split("\n### ", 1)[0]
        self.assertIn("roundtable step <ID> --execute", discussion)
        self.assertIn("trusted instruction", discussion)
        for document in (discussion, step_reference):
            for term in ("--task", "#seq", "executed_turn", "suggested_command", "<VERDICT>",
                         "invocation.error_type", "exit 2", "stderr JSON", "--watch", "REQUEST_TOOL"):
                self.assertIn(term, document)

    def test_recipe_closing_and_real_host_smoke_checklist_are_documented(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        for document in (skill_md, commands_md):
            for term in ("closing_recommendation", "wrap_up_soon", "ready_to_close", "deferred",
                         "--reply-to <QUESTION_SEQ>", "handoff_hint", "remediation_hint",
                         "roundtable recover <ID>", "real-host-smoke-checklist"):
                self.assertIn(term, document)
        self.assertIn("#### Real-host smoke checklist", commands_md)
        step_reference = commands_md.split("### `roundtable step`", 1)[1].split("\n### ", 1)[0]
        for term in ("closing_recommendation", "remediation_hint", "roundtable recover <ID>", "executed: false"):
            self.assertIn(term, step_reference)

    def test_first_meeting_setup_and_recipe_persistence_policy_are_documented(self) -> None:
        skill_md = (WORKSPACE_ROOT / "roundtable" / "SKILL.md").read_text(encoding="utf-8")
        commands_md = (WORKSPACE_ROOT / "docs" / "commands.md").read_text(encoding="utf-8")
        setup_section = skill_md.split("### 0. Capability Check & First-Meeting Setup", 1)[1].split("### 1.", 1)[0]
        for term in (
            "recipe_overrides",
            "base_settings",
            "durable_setup_keys",
            "persistence_note",
            "all future plain meetings",
            "defaults.profile",
            "defaults.language",
            "invocation-only",
        ):
            self.assertIn(term, setup_section)
            self.assertIn(term, commands_md)
        self.assertIn("Never copy `recipe`-sourced", setup_section)

    def test_motivation_section_is_documented(self) -> None:
        readme = (WORKSPACE_ROOT / "README.md").read_text(encoding="utf-8")
        self.assertIn("## Motivation", readme)
        self.assertIn("https://www.reddit.com/r/SearchAPIs/s/m4vTVgcSYR", readme)


if __name__ == "__main__":
    unittest.main()
