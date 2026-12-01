"""Module boundary tests for the engine split (engine_state <- engine_views/engine_step <- engine)."""

from __future__ import annotations

import ast
import os
import subprocess
import sys
import unittest

from tests._support import SCRIPTS_DIR, HermeticUnitTestCase

import roundtable_rt.engine as engine  # noqa: E402
import roundtable_rt.engine_state as engine_state  # noqa: E402
import roundtable_rt.engine_step as engine_step  # noqa: E402
import roundtable_rt.engine_views as engine_views  # noqa: E402

PKG_DIR = SCRIPTS_DIR / "roundtable_rt"

STATE_SYMBOLS = ("_load_state", "_save_state", "work_root")
VIEW_SYMBOLS = (
    "list_sessions",
    "sessions_for_repo",
    "resolve_session_id",
    "display_text",
    "view_session",
    "_write_export_file",
    "export_session_to_repo",
)
STEP_SYMBOLS = (
    "compute_next_turn",
    "_discussion_convergence",
    "_step_sub_cli_turn",
    "_active_call_is_stale",
    "_suggest_command",
    "_unresolved_questions",
    "_closing_commands",
    "_read_consistent_view",
    "_build_closing_recommendation",
)
# Orchestration and write-path helpers that must stay defined in engine.py (monkeypatch points).
ENGINE_OWNED = (
    "get_status",
    "step_session",
    "invoke_participant",
    "_render_knowledge_md",
    "_write_decision_md",
    "_render_review_md",
    "_write_implementation_report_md",
    "_add_knowledge_entries",
)

# Modules each submodule must NOT pull in when imported alone in a fresh interpreter.
FORBIDDEN_LOADS = {
    "engine_state": ("roundtable_rt.engine", "roundtable_rt.engine_views", "roundtable_rt.engine_step"),
    "engine_views": ("roundtable_rt.engine", "roundtable_rt.engine_step"),
    "engine_step": ("roundtable_rt.engine", "roundtable_rt.engine_views", "roundtable_rt.engine_state"),
}

PROBE = (
    "import importlib, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "importlib.import_module('roundtable_rt.' + sys.argv[2])\n"
    "print('\\n'.join(sorted(m for m in sys.modules if m.startswith('roundtable_rt.'))))\n"
)


def _relative_imports(module_name: str) -> set[str]:
    tree = ast.parse((PKG_DIR / f"{module_name}.py").read_text(encoding="utf-8"))
    return {
        node.module or ""
        for node in ast.walk(tree)
        if isinstance(node, ast.ImportFrom) and node.level == 1
    }


class EngineModuleBoundaryTests(HermeticUnitTestCase):
    def test_submodules_import_standalone_in_fresh_interpreter(self) -> None:
        env = dict(os.environ, PYTHONDONTWRITEBYTECODE="1")
        for name, forbidden in FORBIDDEN_LOADS.items():
            with self.subTest(module=name):
                proc = subprocess.run(
                    [sys.executable, "-I", "-B", "-c", PROBE, str(SCRIPTS_DIR), name],
                    capture_output=True,
                    text=True,
                    env=env,
                    timeout=60,
                )
                self.assertEqual(proc.returncode, 0, proc.stderr)
                loaded = set(proc.stdout.split())
                self.assertIn(f"roundtable_rt.{name}", loaded)
                self.assertFalse(loaded & set(forbidden), f"{name} pulled in {sorted(loaded & set(forbidden))}")

    def test_submodules_never_import_engine_and_follow_dag(self) -> None:
        self.assertEqual(_relative_imports("engine_state"), {"constants", "security", "storage"})
        for name in ("engine_views", "engine_step"):
            with self.subTest(module=name):
                self.assertNotIn("engine", _relative_imports(name))
        self.assertNotIn("engine_step", _relative_imports("engine_views"))
        self.assertFalse({"engine_state", "engine_views"} & _relative_imports("engine_step"))

    def test_lib_engine_reexports_are_identical_objects(self) -> None:
        for module, names in (
            (engine_state, STATE_SYMBOLS),
            (engine_views, VIEW_SYMBOLS),
            (engine_step, STEP_SYMBOLS),
        ):
            for name in names:
                with self.subTest(symbol=name):
                    self.assertIs(getattr(engine, name), getattr(module, name))
                    self.assertEqual(getattr(module, name).__module__, module.__name__)

    def test_orchestration_and_write_renderers_stay_in_engine(self) -> None:
        for name in ENGINE_OWNED:
            with self.subTest(symbol=name):
                self.assertEqual(getattr(engine, name).__module__, "roundtable_rt.engine")
        for module in (engine_state, engine_views, engine_step):
            for name in ENGINE_OWNED:
                self.assertFalse(hasattr(module, name), f"{module.__name__} must not define {name}")


if __name__ == "__main__":
    unittest.main()
