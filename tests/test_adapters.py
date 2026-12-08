"""Unit and golden tests for the AgentAdapter ABC, registry, and cross-module wiring."""

from __future__ import annotations

import ast
import json
import os
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from typing import Any, Iterator
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "roundtable" / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import roundtable_rt.adapters as adapters_pkg  # noqa: E402
from roundtable_rt.adapters import (  # noqa: E402
    AdapterCapabilities,
    AgentAdapter,
    CommandContext,
    ParseContext,
    RawActivityEvent,
    all_synthetic_parse_errors,
    get_adapter,
    is_registry_frozen,
    list_adapters,
    registered_participant_ids,
    validate_adapter,
)
from roundtable_rt.adapters.registry import (  # noqa: E402
    _temporary_adapter,
    register_adapter,
)
from roundtable_rt.cli import _parse_token_budgets  # noqa: E402
from roundtable_rt.cli_runner import (  # noqa: E402
    _activity_events,
    build_cli_command,
    parse_agy_output,
    parse_claude_output,
    parse_codex_output,
    resolve_cli_binary,
    resolve_windows_sandbox,
    windows_sandbox_warnings,
)
from roundtable_rt.adapters.base import extract_json_object, split_lines  # noqa: E402
from roundtable_rt.adapters.codex import codex_commands_blocked_without_sandbox  # noqa: E402
from roundtable_rt.config import SCHEMA_BY_KEY, render_config_template, validate_config_entry  # noqa: E402
from roundtable_rt.constants import (  # noqa: E402
    DEFAULT_PARTICIPANTS,
    PARTICIPANTS,
    resolve_participants,
    session_participants,
    validate_speech_act,
)
from roundtable_rt.packaging import build_zipapp_bytes, global_skill_dirs, local_skill_dirs  # noqa: E402
from roundtable_rt.resources import load_schema_text  # noqa: E402
from roundtable_rt.usage import init_usage_state  # noqa: E402

ADAPTERS_DIR = SCRIPTS_DIR / "roundtable_rt" / "adapters"
SCHEMA_PATH = REPO_ROOT / "roundtable" / "schemas" / "speech_act.schema.json"


class _DummyValidAdapter(AgentAdapter):
    id = "dummy"
    label = "Dummy"
    display_name = "Dummy CLI"
    default_binary = "dummy"
    effort_levels = ("low", "high")
    schema_delivery = "file"
    needs_last_message_file = False
    input_includes_cache = False
    capabilities = AdapterCapabilities(
        enforces_readonly_sandbox=True,
        supports_structured_output=True,
        supports_resume=True,
        can_be_host=True,
    )

    def build_command(self, ctx: CommandContext) -> list[str]:
        cmd = [ctx.binary, "--sandbox", ctx.mode, "--schema", str(ctx.schema_path)]
        if ctx.native_session_id:
            cmd.extend(["--resume", ctx.native_session_id])
        return cmd

    def parse_activity(self, event: dict[str, Any]) -> Iterator[RawActivityEvent]:
        if event.get("tool"):
            yield RawActivityEvent(tool=str(event["tool"]), summary="completed")

    def parse_output(self, stdout: str, ctx: ParseContext) -> dict[str, Any]:
        return {
            "native_session_id": "dummy-sid",
            "speech_act": None,
            "raw_text": stdout,
            "usage": None,
            "is_error": False,
            "error_messages": [],
        }

    def parse_usage(self, raw: Any, *, default_scope: str = "per_call") -> dict[str, Any] | None:
        return None


def _sample_speech_act(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "type": "PROPOSE",
        "summary": "Adapter summary",
        "content": "Adapter content",
        "target": None,
        "reply_to": None,
        "evidence": ["adapters/base.py:1"],
        "block_reason": None,
        "unblock_condition": None,
        "requested_action": None,
        "knowledge_updates": [],
        "review": None,
    }
    base.update(overrides)
    return base


class AgentAdapterTests(unittest.TestCase):
    def test_adapters_are_pure_leaf_modules_with_no_io_or_subprocess_imports(self) -> None:
        forbidden_stdlib = {"subprocess", "tempfile", "shutil", "socket", "urllib", "http"}
        py_files = sorted(ADAPTERS_DIR.glob("*.py"))
        self.assertGreaterEqual(len(py_files), 6)

        for py_file in py_files:
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Import):
                    for alias in node.names:
                        top = alias.name.split(".", 1)[0]
                        self.assertIn(
                            top,
                            sys.stdlib_module_names,
                            f"{py_file.name} imported non-stdlib module {alias.name!r}",
                        )
                        self.assertNotIn(
                            top,
                            forbidden_stdlib,
                            f"{py_file.name} imported forbidden side-effect module {alias.name!r}",
                        )
                elif isinstance(node, ast.ImportFrom):
                    if node.level > 0:
                        self.assertEqual(
                            node.level,
                            1,
                            f"{py_file.name} must not import parent package modules (level={node.level})",
                        )
                    else:
                        top = (node.module or "").split(".", 1)[0]
                        self.assertIn(
                            top,
                            sys.stdlib_module_names,
                            f"{py_file.name} imported non-stdlib module {node.module!r}",
                        )
                        self.assertNotIn(
                            top,
                            forbidden_stdlib,
                            f"{py_file.name} imported forbidden side-effect module {node.module!r}",
                        )

    def test_golden_argv_matrix_readonly_policies_and_write_divergence(self) -> None:
        schema_file = Path("/tmp/rt-schema.json")
        last_msg_file = Path("/tmp/rt-codex-last.json")
        inline_schema = '{"type": "object", "properties": {"type": {"type": "string"}}}'
        compact_schema = '{"type":"object","properties":{"type":{"type":"string"}}}'

        agy_ro_settings = json.dumps(
            {
                "agentMode": "",
                "toolPermission": "request-review",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "permissions": {
                    "deny": [
                        "write_file(*)",
                        "command(*)",
                        "read_url(*)",
                        "execute_url(*)",
                        "mcp(*)",
                    ]
                },
            },
            separators=(",", ":"),
        )
        agy_wr_settings = json.dumps(
            {
                "agentMode": "accept-edits",
                "toolPermission": "proceed-in-sandbox",
                "allowNonWorkspaceAccess": False,
                "enableTerminalSandbox": True,
                "disableSlashCommands": True,
                "permissions": {
                    "deny": [
                        "read_url(*)",
                        "execute_url(*)",
                        "mcp(*)",
                    ]
                },
            },
            separators=(",", ":"),
        )

        golden = {
            ("agy", "read-only", None): [
                "/bin/agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--json-schema",
                str(schema_file),
                "--settings",
                agy_ro_settings,
                "--disable-slash-commands",
                "--sandbox",
                "--model",
                "gemini-4-neon-high",
                "--effort",
                "high",
            ],
            ("agy", "read-only", "conv-1"): [
                "/bin/agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--json-schema",
                str(schema_file),
                "--settings",
                agy_ro_settings,
                "--disable-slash-commands",
                "--sandbox",
                "--model",
                "gemini-4-neon-high",
                "--effort",
                "high",
                "--conversation",
                "conv-1",
            ],
            ("agy", "write", None): [
                "/bin/agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--json-schema",
                str(schema_file),
                "--settings",
                agy_wr_settings,
                "--disable-slash-commands",
                "--sandbox",
                "--mode",
                "accept-edits",
                "--model",
                "gemini-4-neon-high",
                "--effort",
                "high",
            ],
            ("agy", "write", "conv-1"): [
                "/bin/agy",
                "--input-format",
                "stream-json",
                "--output-format",
                "stream-json",
                "--json-schema",
                str(schema_file),
                "--settings",
                agy_wr_settings,
                "--disable-slash-commands",
                "--sandbox",
                "--mode",
                "accept-edits",
                "--model",
                "gemini-4-neon-high",
                "--effort",
                "high",
                "--conversation",
                "conv-1",
            ],
            ("codex", "read-only", None): [
                "/bin/codex",
                "exec",
                "-s",
                "read-only",
                "-C",
                "/tmp/repo",
                "-c",
                "model_reasoning_effort=medium",
                "--json",
                "--output-schema",
                str(schema_file),
                "-o",
                str(last_msg_file),
                "-m",
                "gpt-5.4",
                "-",
            ],
            ("codex", "read-only", "thr-1"): [
                "/bin/codex",
                "exec",
                "-s",
                "read-only",
                "-C",
                "/tmp/repo",
                "-c",
                "model_reasoning_effort=medium",
                "resume",
                "--json",
                "--output-schema",
                str(schema_file),
                "-o",
                str(last_msg_file),
                "-m",
                "gpt-5.4",
                "thr-1",
                "-",
            ],
            ("codex", "write", None): [
                "/bin/codex",
                "exec",
                "-s",
                "workspace-write",
                "-C",
                "/tmp/repo",
                "-c",
                "model_reasoning_effort=medium",
                "--json",
                "--output-schema",
                str(schema_file),
                "-o",
                str(last_msg_file),
                "-m",
                "gpt-5.4",
                "-",
            ],
            ("codex", "write", "thr-1"): [
                "/bin/codex",
                "exec",
                "-s",
                "workspace-write",
                "-C",
                "/tmp/repo",
                "-c",
                "model_reasoning_effort=medium",
                "resume",
                "--json",
                "--output-schema",
                str(schema_file),
                "-o",
                str(last_msg_file),
                "-m",
                "gpt-5.4",
                "thr-1",
                "-",
            ],
            ("claude", "read-only", None): [
                "/bin/claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--json-schema",
                compact_schema,
                "--permission-prompts",
                "none",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--setting-sources",
                "user",
                "--no-chrome",
                "--restricted",
                "--tools",
                "Read,Glob,Grep",
                "--disallowedTools",
                "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent",
                "--permission-mode",
                "plan",
                "--model",
                "claude-sonnet-4-6",
                "--effort",
                "high",
            ],
            ("claude", "read-only", "ses-1"): [
                "/bin/claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--json-schema",
                compact_schema,
                "--permission-prompts",
                "none",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--setting-sources",
                "user",
                "--no-chrome",
                "--restricted",
                "--tools",
                "Read,Glob,Grep",
                "--disallowedTools",
                "Bash,Edit,Write,NotebookEdit,WebFetch,WebSearch,Agent",
                "--permission-mode",
                "plan",
                "--model",
                "claude-sonnet-4-6",
                "--effort",
                "high",
                "--resume",
                "ses-1",
            ],
            ("claude", "write", None): [
                "/bin/claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--json-schema",
                compact_schema,
                "--permission-prompts",
                "none",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--setting-sources",
                "user",
                "--no-chrome",
                "--tools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--disallowedTools",
                "Agent,WebFetch,WebSearch",
                "--permission-mode",
                "acceptEdits",
                "--model",
                "claude-sonnet-4-6",
                "--effort",
                "high",
            ],
            ("claude", "write", "ses-1"): [
                "/bin/claude",
                "-p",
                "--output-format",
                "stream-json",
                "--verbose",
                "--json-schema",
                compact_schema,
                "--permission-prompts",
                "none",
                "--strict-mcp-config",
                "--disable-slash-commands",
                "--setting-sources",
                "user",
                "--no-chrome",
                "--tools",
                "Read,Glob,Grep,Edit,Write,Bash",
                "--disallowedTools",
                "Agent,WebFetch,WebSearch",
                "--permission-mode",
                "acceptEdits",
                "--model",
                "claude-sonnet-4-6",
                "--effort",
                "high",
                "--resume",
                "ses-1",
            ],
        }

        models = {"agy": "gemini-4-neon-high", "codex": "gpt-5.4", "claude": "claude-sonnet-4-6"}
        efforts = {"agy": "high", "codex": "medium", "claude": "high"}
        sids = {"agy": "conv-1", "codex": "thr-1", "claude": "ses-1"}

        for participant in ("agy", "codex", "claude"):
            ro_cmd, _ = build_cli_command(
                participant,
                f"/bin/{participant}",
                "/tmp/repo",
                "read-only",
                None,
                schema_path=schema_file,
                last_message_path=last_msg_file if participant == "codex" else None,
                model=models[participant],
                effort=efforts[participant],
                schema_text=inline_schema if participant == "claude" else None,
            )
            wr_cmd, _ = build_cli_command(
                participant,
                f"/bin/{participant}",
                "/tmp/repo",
                "write",
                None,
                schema_path=schema_file,
                last_message_path=last_msg_file if participant == "codex" else None,
                model=models[participant],
                effort=efforts[participant],
                schema_text=inline_schema if participant == "claude" else None,
            )
            self.assertNotEqual(ro_cmd, wr_cmd, f"{participant} read-only and write argv must differ")
            for mode in ("read-only", "write"):
                for sid in (None, sids[participant]):
                    cmd, cwd = build_cli_command(
                        participant,
                        f"/bin/{participant}",
                        "/tmp/repo",
                        mode,
                        sid,
                        schema_path=schema_file,
                        last_message_path=last_msg_file if participant == "codex" else None,
                        model=models[participant],
                        effort=efforts[participant],
                        schema_text=inline_schema if participant == "claude" else None,
                    )
                    self.assertEqual(cwd, "/tmp/repo")
                    self.assertEqual(cmd, golden[(participant, mode, sid)])

        # Explicit read-only sandbox policy tokens per adapter
        agy_settings_arg = json.loads(
            golden[("agy", "read-only", None)][golden[("agy", "read-only", None)].index("--settings") + 1]
        )
        self.assertIn("write_file(*)", agy_settings_arg["permissions"]["deny"])
        self.assertIn("command(*)", agy_settings_arg["permissions"]["deny"])
        self.assertIn("read-only", golden[("codex", "read-only", None)])
        self.assertIn("--restricted", golden[("claude", "read-only", None)])
        self.assertIn("--disallowedTools", golden[("claude", "read-only", None)])
        self.assertIn("Read,Glob,Grep", golden[("claude", "read-only", None)])

    def test_stdin_encoding_activity_and_output_usage_parity(self) -> None:
        prompt = "Hello 한글\nline 2"
        self.assertEqual(
            get_adapter("agy").encode_stdin(prompt),
            (json.dumps({"event": "user", "message": {"content": prompt}}, ensure_ascii=False) + "\n").encode("utf-8"),
        )
        self.assertEqual(get_adapter("codex").encode_stdin(prompt), prompt.encode("utf-8"))
        self.assertEqual(get_adapter("claude").encode_stdin(prompt), prompt.encode("utf-8"))

        with tempfile.TemporaryDirectory() as td:
            root = Path(td).resolve()
            (root / "src").mkdir()
            (root / "src" / "app.py").write_text("x = 1\n", encoding="utf-8")

            self.assertEqual(
                list(
                    _activity_events(
                        "agy",
                        {
                            "event": "step_update",
                            "step_update": {
                                "step_type": "tool",
                                "state": "DONE",
                                "tool_name": "read_file",
                                "tool_info": {"parameters": {"Path": "src/app.py"}},
                            },
                        },
                        root,
                    )
                ),
                [{"tool": "read_file", "path": "src/app.py", "summary": "completed"}],
            )
            self.assertEqual(
                list(
                    _activity_events(
                        "codex",
                        {
                            "type": "item.completed",
                            "item": {
                                "type": "file_change",
                                "changes": [{"path": "src/app.py"}, {"path": "../outside.py"}],
                            },
                        },
                        root,
                    )
                ),
                [{"tool": "file_change", "path": "src/app.py", "summary": "completed"}],
            )
            self.assertEqual(
                list(
                    _activity_events(
                        "claude",
                        {
                            "type": "assistant",
                            "message": {
                                "content": [
                                    {"type": "tool_use", "name": "Read", "input": {"file_path": "src/app.py"}}
                                ]
                            },
                        },
                        root,
                    )
                ),
                [{"tool": "Read", "path": "src/app.py", "summary": "requested"}],
            )

            # Output & usage parsing parity including Codex last_message_path precedence + event_count
            act = _sample_speech_act()
            last_msg = root / "codex-last.json"
            last_msg.write_text(json.dumps(act), encoding="utf-8")
            codex_stdout = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr-9"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": "fallback"}}),
                    json.dumps(
                        {
                            "type": "turn.completed",
                            "usage": {"input_tokens": 100, "cached_input_tokens": 40, "output_tokens": 20},
                        }
                    ),
                ]
            )
            codex_parsed = parse_codex_output(codex_stdout, last_msg, default_usage_scope="session_cumulative")
            self.assertEqual(codex_parsed["native_session_id"], "thr-9")
            self.assertEqual(codex_parsed["speech_act"], act)
            self.assertEqual(codex_parsed["event_count"], 3)
            self.assertEqual(codex_parsed["usage"]["scope"], "session_cumulative")
            self.assertTrue(codex_parsed["usage"]["input_includes_cache"])

            # Empty last-message file falls back to stdout agent message
            last_msg.write_text("   \n", encoding="utf-8")
            codex_fallback_stdout = "\n".join(
                [
                    json.dumps({"type": "thread.started", "thread_id": "thr-10"}),
                    json.dumps({"type": "item.completed", "item": {"type": "agent_message", "text": json.dumps(act)}}),
                ]
            )
            codex_fallback = parse_codex_output(codex_fallback_stdout, last_msg)
            self.assertEqual(codex_fallback["speech_act"], act)

            agy_parsed = parse_agy_output(
                "\n".join(
                    [
                        json.dumps({"event": "init", "conversation_id": "conv-9"}),
                        json.dumps(
                            {
                                "event": "result",
                                "result": {
                                    "status": "SUCCESS",
                                    "structured_output": act,
                                    "usage": {"input_tokens": 50, "cache_read_tokens": 10, "output_tokens": 15},
                                },
                            }
                        ),
                    ]
                )
            )
            self.assertEqual(agy_parsed["native_session_id"], "conv-9")
            self.assertEqual(agy_parsed["speech_act"], act)
            self.assertEqual(agy_parsed["usage"]["scope"], "session_cumulative")
            self.assertFalse(agy_parsed["usage"]["input_includes_cache"])

            claude_parsed = parse_claude_output(
                json.dumps(
                    {
                        "type": "result",
                        "session_id": "ses-9",
                        "is_error": False,
                        "structured_output": act,
                        "usage": {"input_tokens": 30, "cache_read_input_tokens": 20, "output_tokens": 12},
                    }
                )
            )
            self.assertEqual(claude_parsed["native_session_id"], "ses-9")
            self.assertEqual(claude_parsed["speech_act"], act)
            self.assertEqual(claude_parsed["usage"]["scope"], "per_call")
            self.assertFalse(claude_parsed["usage"]["input_includes_cache"])

    def test_fail_closed_registration_and_unknown_persisted_participant(self) -> None:
        class NoSandbox(_DummyValidAdapter):
            id = "nosandbox"
            capabilities = AdapterCapabilities(
                enforces_readonly_sandbox=False,
                supports_structured_output=True,
            )

        class NoSchema(_DummyValidAdapter):
            id = "noschema"
            capabilities = AdapterCapabilities(
                enforces_readonly_sandbox=True,
                supports_structured_output=False,
            )

        class EmptyArgv(_DummyValidAdapter):
            id = "emptyargv"

            def build_command(self, ctx: CommandContext) -> list[str]:
                return []

        class ReservedId(_DummyValidAdapter):
            id = "moderator"

        for bad in (NoSandbox(), NoSchema(), EmptyArgv(), ReservedId()):
            with self.assertRaises(ValueError):
                validate_adapter(bad)

        self.assertTrue(is_registry_frozen())
        self.assertNotIn("register_adapter", adapters_pkg.__all__)
        self.assertNotIn("temporary_adapter", adapters_pkg.__all__)
        with self.assertRaisesRegex(RuntimeError, "ADAPTER_REGISTRY_FROZEN"):
            register_adapter(_DummyValidAdapter())

        with self.assertRaisesRegex(ValueError, "UNKNOWN_ADAPTER"):
            session_participants({"configured_participants": ["agy", "removed_cli"]})

    def test_schema_and_config_template_byte_parity_and_dynamic_registry_sync(self) -> None:
        self.assertEqual(load_schema_text(), SCHEMA_PATH.read_text(encoding="utf-8"))
        self.assertEqual(PARTICIPANTS, ("agy", "codex", "claude"))
        self.assertEqual(DEFAULT_PARTICIPANTS, ("agy", "codex", "claude"))
        self.assertEqual(
            all_synthetic_parse_errors(),
            frozenset({"Invalid JSON output from AGY CLI", "Invalid JSON output from Claude CLI"}),
        )

        # Usage state derives input_includes_cache from adapter metadata
        usage_state = init_usage_state()
        self.assertTrue(usage_state["participants"]["codex"]["tokens"]["input_includes_cache"])
        self.assertFalse(usage_state["participants"]["agy"]["tokens"]["input_includes_cache"])
        self.assertFalse(usage_state["participants"]["claude"]["tokens"]["input_includes_cache"])

        # CLI token budget parser accepts all registered participants and rejects unknown ones
        self.assertEqual(
            _parse_token_budgets(["agy:1000", "codex:2000"]),
            {"agy": {"max_tokens": 1000}, "codex": {"max_tokens": 2000}},
        )
        with self.assertRaises(ValueError):
            _parse_token_budgets(["unknown:1000"])

        # Private test-only temporary adapter verifies schema enum synchronization without exposing runtime registration
        with _temporary_adapter(_DummyValidAdapter()):
            self.assertIn("dummy", registered_participant_ids())
            rendered = json.loads(load_schema_text())
            self.assertEqual(
                rendered["properties"]["target"]["enum"],
                ["agy", "codex", "claude", "dummy", "moderator", "user", None],
            )
            self.assertNotIn("decision", rendered["properties"])
            ok, errs = validate_speech_act(_sample_speech_act(target="dummy"))
            self.assertTrue(ok, errs)
            self.assertEqual(resolve_participants("dummy", "dummy,agy"), ("dummy", "agy"))
            self.assertEqual(resolve_participants("dummy", None), ("agy", "codex", "claude"))

        # Back to exact bundled bytes once temporary adapter is removed
        self.assertEqual(load_schema_text(), SCHEMA_PATH.read_text(encoding="utf-8"))

    def test_resolve_cli_binary_uses_resolve_safe_executable_for_default_and_override(self) -> None:
        with (
            mock.patch("roundtable_rt.cli_runner.get_configured_cli_setting", return_value=None),
            mock.patch("roundtable_rt.cli_runner.resolve_safe_executable", return_value="/usr/bin/codex") as safe_exec,
        ):
            self.assertEqual(resolve_cli_binary("codex", repo_root="/tmp/repo"), "/usr/bin/codex")
            safe_exec.assert_called_once_with("codex", repo_root="/tmp/repo")

        with (
            mock.patch("roundtable_rt.cli_runner.get_configured_cli_setting", return_value="/opt/bin/custom-agy"),
            mock.patch("roundtable_rt.cli_runner.resolve_safe_executable", return_value="/opt/bin/custom-agy") as safe_exec,
        ):
            self.assertEqual(resolve_cli_binary("agy", repo_root="/tmp/repo"), "/opt/bin/custom-agy")
            safe_exec.assert_called_once_with("/opt/bin/custom-agy", repo_root="/tmp/repo")

    def test_skill_dirs_and_zipapp_bundle_adapters_subpackage(self) -> None:
        home = Path.home()
        self.assertEqual(
            global_skill_dirs(),
            [
                home / ".gemini" / "config" / "skills" / "roundtable",
                home / ".agents" / "skills" / "roundtable",
                home / ".claude" / "skills" / "roundtable",
            ],
        )
        proj = Path("/tmp/sample-proj")
        self.assertEqual(
            local_skill_dirs(proj),
            [
                proj / ".agents" / "skills" / "roundtable",
                proj / ".claude" / "skills" / "roundtable",
            ],
        )
        self.assertEqual([a.id for a in list_adapters()], ["agy", "codex", "claude"])

        with tempfile.TemporaryDirectory() as td:
            out_pyz = Path(td) / "roundtable.pyz"
            archive_bytes, _, _ = build_zipapp_bytes(REPO_ROOT / "roundtable")
            out_pyz.write_bytes(archive_bytes)
            with zipfile.ZipFile(out_pyz, "r") as zf:
                names = set(zf.namelist())
            for module in ("__init__.py", "base.py", "agy.py", "codex.py", "claude.py", "registry.py"):
                self.assertIn(f"roundtable_rt/adapters/{module}", names)

            proc = subprocess.run(
                [sys.executable, "-I", "-B", str(out_pyz), "capabilities", "--json"],
                capture_output=True,
                text=True,
                check=False,
                timeout=15,
            )
            self.assertEqual(proc.returncode, 0, proc.stderr)
            caps = json.loads(proc.stdout)
            self.assertEqual(caps["cli_api"], 1)


class JsonlLineSplittingTests(unittest.TestCase):
    """CLI JSONL is split on "\\n" only: str.splitlines would cut records at raw U+2028 and friends."""

    # Line breaks for str.splitlines that JSON permits unescaped inside strings (Rust and Node
    # CLIs emit them raw). Control characters such as \x1c are escaped in valid JSON anyway.
    SEPARATORS = (" ", " ", "\x85")

    @staticmethod
    def _raw(obj: dict) -> str:
        return json.dumps(obj, ensure_ascii=False)

    def test_split_lines_keeps_unicode_separators_inside_records(self) -> None:
        for sep in self.SEPARATORS:
            record = self._raw({"text": f"a{sep}b"})
            self.assertEqual(split_lines(f"{record}\n{record}\r\n"), [record, record + "\r", ""])
            self.assertGreater(len(record.splitlines()), 1, "precondition: splitlines would cut it")

    def test_partial_stream_keeps_session_id_when_usage_is_malformed(self) -> None:
        usage = {"input_tokens": "invalid"}
        streams = {
            "agy": [
                {"event": "init", "conversation_id": "native-id"},
                {"event": "result", "result": {"usage": usage}},
            ],
            "claude": [
                {"type": "system", "subtype": "init", "session_id": "native-id"},
                {"type": "result", "usage": usage},
            ],
            "codex": [
                {"type": "thread.started", "thread_id": "native-id"},
                {"type": "turn.completed", "usage": usage},
            ],
        }
        for participant, events in streams.items():
            with self.subTest(participant=participant):
                stdout = "\n".join(json.dumps(event) for event in events) + '\n{"truncated":'
                parsed = get_adapter(participant).parse_output(stdout, ParseContext(metadata_only=True))
                self.assertEqual(parsed, {"native_session_id": "native-id", "usage": None})

    def test_parsers_keep_records_with_raw_unicode_separators(self) -> None:
        for sep in self.SEPARATORS:
            act = dict(_sample_speech_act(), content=f"line one{sep}line two")
            with self.subTest(cli="codex", sep=repr(sep)), tempfile.TemporaryDirectory() as tmp:
                empty_last = Path(tmp) / "last.json"
                empty_last.write_text("", encoding="utf-8")
                stdout = "\n".join([
                    self._raw({"type": "thread.started", "thread_id": "thr-u"}),
                    self._raw({"type": "item.completed", "item": {"type": "agent_message", "text": self._raw(act)}}),
                ])
                parsed = parse_codex_output(stdout, empty_last)
                self.assertEqual(parsed["native_session_id"], "thr-u")
                self.assertEqual(parsed["speech_act"], act)
            with self.subTest(cli="agy", sep=repr(sep)):
                stdout = "\n".join([
                    self._raw({"event": "init", "conversation_id": "conv-u"}),
                    self._raw({"event": "result", "result": {"status": "SUCCESS", "structured_output": act}}),
                ])
                self.assertEqual(parse_agy_output(stdout)["speech_act"], act)
            with self.subTest(cli="claude", sep=repr(sep)):
                stdout = "\n".join([
                    self._raw({"type": "system", "subtype": "init", "session_id": "ses-u"}),
                    self._raw({"type": "result", "session_id": "ses-u", "is_error": False, "structured_output": act}),
                ])
                self.assertEqual(parse_claude_output(stdout)["speech_act"], act)
            with self.subTest(cli="fenced", sep=repr(sep)):
                self.assertEqual(extract_json_object(f"```json\n{self._raw(act)}\n```"), act)

    def test_blocked_hint_sees_started_command_with_raw_separator(self) -> None:
        fixture = REPO_ROOT / "tests" / "fixtures" / "codex_windows_blocked_0173"
        stdout = (fixture / "stdout.jsonl").read_text(encoding="utf-8")
        stderr = (fixture / "stderr.txt").read_text(encoding="utf-8")
        for sep in self.SEPARATORS:
            started = self._raw({
                "type": "item.started",
                "item": {"id": "i9", "type": "command_execution", "command": f"echo a{sep}b", "status": "in_progress"},
            })
            self.assertFalse(codex_commands_blocked_without_sandbox(stdout + "\n" + started, stderr), repr(sep))


class CodexWindowsSandboxTests(unittest.TestCase):
    """Codex Windows sandbox is opt-in: Roundtable never picks a backend on its own."""

    def _codex_argv(self, mode: str, sid: str | None, windows_sandbox: str | None) -> list[str]:
        cmd, _ = build_cli_command(
            "codex",
            "/bin/codex",
            "/tmp/repo",
            mode,
            sid,
            schema_path=Path("/tmp/schema.json"),
            effort="medium",
            windows_sandbox=windows_sandbox,
        )
        return cmd

    def test_build_command_adds_selected_backend_before_resume(self) -> None:
        for backend in ("unelevated", "elevated"):
            for mode in ("read-only", "write"):
                plain = self._codex_argv(mode, None, None)
                self.assertFalse(any(arg.startswith("windows.sandbox=") for arg in plain))
                cmd = self._codex_argv(mode, None, backend)
                idx = cmd.index(f"windows.sandbox={backend}")
                self.assertEqual(cmd[idx - 1], "-c")
                self.assertEqual(cmd[: idx - 1], plain[: idx - 1])
                resumed = self._codex_argv(mode, "thr-1", backend)
                self.assertLess(resumed.index(f"windows.sandbox={backend}"), resumed.index("resume"))

    def test_build_command_ignores_unknown_backend_values(self) -> None:
        self.assertEqual(self._codex_argv("read-only", None, "none; rm"), self._codex_argv("read-only", None, None))

    def test_resolve_is_opt_in_and_rejects_what_config_rejects(self) -> None:
        env_var = "ROUNDTABLE_CODEX_WINDOWS_SANDBOX"
        with mock.patch("roundtable_rt.config._load_trusted_user_config_silent", return_value={}):
            with mock.patch.dict("os.environ", {}, clear=False):
                os.environ.pop(env_var, None)
                # Unset: never auto-selected, even on Windows.
                self.assertIsNone(resolve_windows_sandbox("codex", is_windows=True))
            for value, expected in (("unelevated", "unelevated"), (" elevated ", "elevated")):
                with mock.patch.dict("os.environ", {env_var: value}):
                    self.assertEqual(resolve_windows_sandbox("codex", is_windows=True), expected)
                    # Valid values are accepted everywhere but only take effect on native Windows.
                    self.assertIsNone(resolve_windows_sandbox("codex", is_windows=False))
            for value in ("Elevated", "ELEVATED", "bogus"):
                with mock.patch.dict("os.environ", {env_var: value}):
                    with self.assertRaises(ValueError) as config_err:
                        validate_config_entry("cli.codex_windows_sandbox", value)
                    # Same error as `roundtable config`, on every platform, never silently ignored.
                    for is_windows in (True, False):
                        with self.assertRaises(ValueError) as runner_err:
                            resolve_windows_sandbox("codex", is_windows=is_windows)
                        self.assertEqual(str(runner_err.exception), str(config_err.exception))
            with mock.patch.dict("os.environ", {env_var: "bogus"}):
                for participant in ("agy", "claude"):
                    self.assertIsNone(resolve_windows_sandbox(participant, is_windows=True))
        with mock.patch(
            "roundtable_rt.config._load_trusted_user_config_silent",
            return_value={"cli.codex_windows_sandbox": "elevated"},
        ), mock.patch.dict("os.environ", {}, clear=False):
            os.environ.pop(env_var, None)
            self.assertEqual(resolve_windows_sandbox("codex", is_windows=True), "elevated")

    # Real codex-cli 0.173.0 output for a turn whose commands were all refused because no
    # Windows sandbox backend was configured (thread id zeroed).
    FIXTURE_DIR = REPO_ROOT / "tests" / "fixtures" / "codex_windows_blocked_0173"
    REAL_STDOUT = (FIXTURE_DIR / "stdout.jsonl").read_text(encoding="utf-8")
    REAL_STDERR = (FIXTURE_DIR / "stderr.txt").read_text(encoding="utf-8")
    # Real codex-cli 0.172.0 stderr line from the same situation.
    REAL_STDERR_0172 = (
        "2026-12-03T11:36:37.972956Z ERROR codex_core::tools::router: error=exec_command failed: "
        "CreateProcess { message: \"Rejected(\\\"`\\\\\\\"C:\\\\\\\\\\\\\\\\WINDOWS\\\\\\\\\\\\\\\\System32"
        "\\\\\\\\\\\\\\\\WindowsPowerShell\\\\\\\\\\\\\\\\v1.0\\\\\\\\\\\\\\\\powershell.exe\\\\\\\" -Command "
        "'Get-Content -LiteralPath csvutil.py -Raw'` rejected: blocked by policy\\\")\" }"
    )

    @staticmethod
    def _event(event_type: str, item: dict) -> str:
        return json.dumps({"type": event_type, "item": item})

    def test_real_blocked_output_is_detected(self) -> None:
        # Refused commands emit no command_execution events; the model text quotes the phrase.
        self.assertNotIn('"command_execution"', self.REAL_STDOUT)
        self.assertIn("blocked by policy", self.REAL_STDOUT)
        self.assertTrue(codex_commands_blocked_without_sandbox(self.REAL_STDOUT, self.REAL_STDERR))
        self.assertTrue(codex_commands_blocked_without_sandbox("", self.REAL_STDERR_0172))

    def test_any_started_command_suppresses_the_hint(self) -> None:
        cmd = {"id": "item_9", "type": "command_execution", "command": "dir"}
        for event in (
            self._event("item.started", dict(cmd, exit_code=None, status="in_progress")),
            self._event("item.completed", dict(cmd, exit_code=None, status="failed")),
            self._event("item.completed", dict(cmd, exit_code=0, status="completed")),
            self._event("item.completed", dict(cmd, exit_code=1, status="failed")),
        ):
            stdout = self.REAL_STDOUT + "\n" + event
            self.assertFalse(codex_commands_blocked_without_sandbox(stdout, self.REAL_STDERR), event)

    def test_rejection_regex_needs_codex_router_line_and_final_reason(self) -> None:
        router = "2026-12-03T00:00:00Z ERROR codex_core::tools::router: error=exec_command failed: "
        lookalikes = [
            # Phrase only in a file name, with a different failure reason.
            router + 'CreateProcess { message: "NotFound(\\"blocked by policy.txt\\")" }',
            router + 'CreateProcess { message: "Rejected(\\"`cat \'blocked by policy.txt\'`\\") rejected: file not found\\")" }',
            # Right reason text, but not Codex's router log line.
            "user note: rejected: blocked by policy",
            'WARN other::module: error=exec_command failed: CreateProcess { message: "Rejected(\\"`x`\\") rejected: blocked by policy\\")" }',
            # Model text on stdout is never inspected for the refusal.
            "",
        ]
        for stderr in lookalikes:
            self.assertFalse(codex_commands_blocked_without_sandbox(self.REAL_STDOUT, stderr), stderr)
        self.assertFalse(get_adapter("claude").commands_blocked_without_sandbox(self.REAL_STDOUT, self.REAL_STDERR))

    def test_blocked_commands_produce_a_warning_only_when_unset_on_windows(self) -> None:
        warnings = windows_sandbox_warnings("codex", self.REAL_STDOUT, self.REAL_STDERR, None, is_windows=True)
        self.assertEqual(len(warnings), 1)
        self.assertTrue(warnings[0].startswith("WINDOWS_SANDBOX_UNSET: codex"))
        self.assertIn("roundtable config set cli.codex_windows_sandbox unelevated", warnings[0])
        for args in (
            ("codex", self.REAL_STDOUT, self.REAL_STDERR, "unelevated", True),
            ("codex", self.REAL_STDOUT, self.REAL_STDERR, None, False),
            ("claude", self.REAL_STDOUT, self.REAL_STDERR, None, True),
        ):
            self.assertEqual(windows_sandbox_warnings(*args[:4], is_windows=args[4]), [])

    def test_config_option_is_user_only_with_choices(self) -> None:
        opt = SCHEMA_BY_KEY["cli.codex_windows_sandbox"]
        self.assertEqual(opt.repo_policy, "forbidden")
        self.assertEqual(opt.choices, ("unelevated", "elevated"))
        self.assertIsNone(opt.default)
        self.assertEqual(opt.env_var, "ROUNDTABLE_CODEX_WINDOWS_SANDBOX")


if __name__ == "__main__":
    unittest.main()
