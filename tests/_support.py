"""Shared hermetic test harness for Roundtable unit tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

sys.dont_write_bytecode = True

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = WORKSPACE_ROOT / "roundtable"
SCRIPTS_DIR = SKILL_SRC / "scripts"
SCHEMA_PATH = SKILL_SRC / "schemas" / "speech_act.schema.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))


def git_porcelain_status(repo_root: Path = WORKSPACE_ROOT) -> str:
    proc = subprocess.run(
        ["git", "status", "--porcelain", "--ignored"],
        cwd=repo_root,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout


def init_hermetic_git_repo(
    repo_dir: Path,
    files: dict[str, str] | None = None,
) -> Path:
    """Create a temporary Git repository isolated from host global/system Git configs."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    env = os.environ.copy()
    env["GIT_CONFIG_GLOBAL"] = "/dev/null"
    env["GIT_CONFIG_NOSYSTEM"] = "1"
    env["GIT_AUTHOR_NAME"] = "Test User"
    env["GIT_AUTHOR_EMAIL"] = "test@example.com"
    env["GIT_COMMITTER_NAME"] = "Test User"
    env["GIT_COMMITTER_EMAIL"] = "test@example.com"

    subprocess.run(["git", "init", "-q"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "config", "commit.gpgsign", "false"], cwd=repo_dir, env=env, check=True)

    payload = files or {
        "README.md": "# Test Repo\n",
        "src/app.py": "def add(a, b):\n    return a + b\n",
    }
    for rel, text in payload.items():
        target = repo_dir / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")

    subprocess.run(["git", "add", "."], cwd=repo_dir, env=env, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_dir, env=env, check=True)
    return repo_dir


def make_executable_script(path: Path, body: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")
    path.chmod(0o755)
    return path


class HermeticUnitTestCase(unittest.TestCase):
    """Base test case isolating HOME, XDG, state, config, git config, and PATH binaries."""

    def setUp(self) -> None:
        self._orig_env = os.environ.copy()
        self.tmp = Path(tempfile.mkdtemp(prefix="rt-unit-"))
        self.fake_home = self.tmp / "home"
        self.fake_bin = self.tmp / "fake-bin"
        self.state_dir = self.tmp / "state"
        self.config_file = self.tmp / "config" / "roundtable" / "config.toml"

        self.fake_home.mkdir(parents=True, exist_ok=True)
        self.fake_bin.mkdir(parents=True, exist_ok=True)
        self.state_dir.mkdir(parents=True, exist_ok=True)

        # Install loud sentinel stubs for agy/codex/claude so real provider CLIs are never reached.
        for cli_name in ("agy", "codex", "claude"):
            make_executable_script(
                self.fake_bin / cli_name,
                "#!/usr/bin/env bash\n"
                f'echo "HERMETIC_STUB_{cli_name.upper()}: unexpected provider binary invocation" >&2\n'
                "exit 99\n",
            )

        for key in (
            "ROUNDTABLE_SUBCLI",
            "ROUNDTABLE_PARTICIPANT",
            "ROUNDTABLE_AGY_BIN",
            "ROUNDTABLE_CODEX_BIN",
            "ROUNDTABLE_CLAUDE_BIN",
            "ROUNDTABLE_CODEX_USAGE_SCOPE",
        ):
            os.environ.pop(key, None)

        os.environ["HOME"] = str(self.fake_home)
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "xdg-state")
        os.environ["ROUNDTABLE_STATE_DIR"] = str(self.state_dir)
        os.environ["ROUNDTABLE_CONFIG"] = str(self.config_file)
        os.environ["CODEX_HOME"] = str(self.tmp / "codex-home")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "claude-home")
        os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        os.environ["PATH"] = f"{self.fake_bin}:{self._orig_env.get('PATH', '')}"

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self.tmp, ignore_errors=True)
