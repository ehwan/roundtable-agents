"""Shared hermetic test harness for Roundtable unit tests."""

from __future__ import annotations

import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

sys.dont_write_bytecode = True

IS_WINDOWS = os.name == "nt"

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = WORKSPACE_ROOT / "roundtable"
SCRIPTS_DIR = SKILL_SRC / "scripts"
SCHEMA_PATH = SKILL_SRC / "schemas" / "speech_act.schema.json"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

# Interpreter for host-run test commands: ``python3`` on POSIX; on Windows ``python3`` is usually the
# Microsoft Store alias, so use the (quoted) interpreter running the suite.
TEST_PYTHON = f'"{sys.executable}"' if IS_WINDOWS else "python3"

ROUNDTABLE_MAIN = SCRIPTS_DIR / "roundtable_main.py"

# Named source entry points: the subcommand prefix each one runs through the isolated
# ``python -I -B roundtable_main.py`` command (the same on POSIX and Windows).
ENTRY_POINTS: dict[str, tuple[str, ...]] = {
    "meeting": (),
    "invoke": ("invoke",),
    "status": ("status",),
    "config": ("config",),
    "view": ("view",),
}


def roundtable_argv(*subcommand: str, main: str | Path = ROUNDTABLE_MAIN) -> list[str]:
    """Argv that runs the source checkout CLI in an isolated interpreter (``-I -B``)."""
    return [sys.executable, "-I", "-B", str(main), *subcommand]


def entrypoint_argv(entry: str | Path | list[str]) -> list[str]:
    """Argv for a named entry point (``"meeting"``, ``"invoke"``, ...), an explicit argv list, or
    any other program path (run as-is)."""
    if isinstance(entry, list):
        return list(entry)
    if isinstance(entry, str) and entry in ENTRY_POINTS:
        return roundtable_argv(*ENTRY_POINTS[entry])
    return [str(entry)]


def home_env(home: str | Path) -> dict[str, str]:
    """Environment overrides that relocate the user's home on every platform."""
    env = {"HOME": str(home)}
    if IS_WINDOWS:
        env.update(
            USERPROFILE=str(home),
            LOCALAPPDATA=str(Path(home) / "AppData" / "Local"),
            APPDATA=str(Path(home) / "AppData" / "Roaming"),
        )
    return env


def link_dir(link: Path, target: Path) -> Path:
    """Directory link: a symlink, or on unprivileged Windows a junction (both are reparse points the
    runtime must reject the same way)."""
    try:
        os.symlink(target, link, target_is_directory=True)
    except OSError:
        if not IS_WINDOWS:
            raise
        subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
    return link


def link_file(test: unittest.TestCase, link: Path, target: Path) -> Path:
    """File symlink. Windows without Developer Mode/admin cannot create one (and has no unprivileged
    file-link equivalent), so the *remaining* assertions of that test are skipped with the reason."""
    try:
        os.symlink(target, link)
    except OSError as exc:
        if IS_WINDOWS and getattr(exc, "winerror", None) == 1314:
            test.skipTest("file symlinks require Windows Developer Mode or an elevated shell (WinError 1314)")
        raise
    return link


def _distlib_launcher() -> bytes:
    import pip  # noqa: PLC0415 - only needed on Windows test hosts

    return (Path(pip.__file__).parent / "_vendor" / "distlib" / "t64.exe").read_bytes()


def make_python_exe(path: Path, source: str, python: str | None = None) -> Path:
    """Create a native ``.exe`` that runs ``source`` with ``python`` (Windows test fixture).

    Uses the same launcher format pip uses for console scripts (distlib ``t64.exe`` + shebang +
    zipped ``__main__.py``), so the runtime launches it as a real executable rather than routing a
    batch file through cmd.exe, exactly like a natively installed provider CLI.
    """
    import io
    import zipfile

    buffer = io.BytesIO()
    with zipfile.ZipFile(buffer, "w") as archive:
        archive.writestr("__main__.py", source)
    interpreter = python or sys.executable
    target = path if path.suffix.lower() == ".exe" else path.with_name(path.name + ".exe")
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_bytes(_distlib_launcher() + f'#!"{interpreter}" -I -B\r\n'.encode("utf-8") + buffer.getvalue())
    return target


def make_mock_cli(path: Path, env: dict[str, str], script: Path, interpreter_args: str = "") -> Path:
    """Executable wrapper that exports ``env`` and runs a Python ``script`` (bash on POSIX, .exe on Windows)."""
    if IS_WINDOWS:
        source = (
            "import os, runpy, sys\n"
            f"os.environ.update({env!r})\n"
            f"sys.argv[0] = {str(script)!r}\n"
            f"runpy.run_path({str(script)!r}, run_name='__main__')\n"
        )
        return make_python_exe(path.with_suffix(""), source)
    exports = "".join(f'export {key}="{value}"\n' for key, value in env.items())
    path.write_text(
        "#!/usr/bin/env bash\nset -euo pipefail\n" + exports + f'exec python3 {interpreter_args}"{script}" "$@"\n',
        encoding="utf-8",
    )
    path.chmod(0o755)
    return path


# Byte sizes close to the shipped role prompts, so prompt-budget behavior stays representative
# while no test depends on their wording.
_ROLE_FIXTURE_SIZES = {"participant": 1160, "implementer": 1130, "reviewer": 1600}


def role_text_fixture(role: str) -> str:
    """Deterministic stand-in for ``roundtable/prompts/<role>.md`` (ASCII, fixed size)."""
    size = _ROLE_FIXTURE_SIZES.get(role, _ROLE_FIXTURE_SIZES["participant"])
    head = f"# Fixture {role} role text\nROLE-FIXTURE-{role}-BEGIN\n"
    tail = f"\nROLE-FIXTURE-{role}-END"
    filler = "fixture filler line.\n"
    body_len = size - len(head) - len(tail)
    return head + (filler * (body_len // len(filler) + 1))[:body_len] + tail


def timeout_stream(stdout: bytes = b"", stderr: bytes = b"", *, work_budget: float | None = None):
    """Stand-in for ``cli_runner._stream_process`` that times out deterministically.

    The real child runs to completion (so mock CLIs still record their call), then the call is
    reported as an inactivity timeout (or, with ``work_budget``, an exhausted work budget) carrying
    exactly ``stdout`` and ``stderr`` as the bytes captured before the deadline.
    """
    from roundtable_rt import cli_runner

    def fake(proc, prompt, timeout, on_line, work_timeout=None):
        proc.communicate(prompt)
        if work_budget is not None:
            exc: subprocess.TimeoutExpired = cli_runner._WorkTimeBudgetExpired(proc.args, work_budget)
        else:
            exc = subprocess.TimeoutExpired(proc.args, timeout)
        exc.output = bytearray(stdout)
        exc.stderr = bytearray(stderr)
        raise exc

    return fake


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


def assert_home_isolated(fake_home: Path) -> None:
    """Abort before any test can write into the developer's real home directory."""
    home = Path(os.path.expanduser("~")).resolve()
    if home != fake_home.resolve() or Path.home().resolve() != fake_home.resolve():
        raise RuntimeError(f"Test home isolation failed: home resolves to {home}, expected {fake_home}")


def assert_providers_stubbed(fake_bin: Path) -> None:
    """Abort if a real provider CLI (agy/codex/claude) would be resolved instead of the sentinel stub."""
    from roundtable_rt.security import resolve_safe_executable

    for cli_name in ("agy", "codex", "claude"):
        resolved = resolve_safe_executable(cli_name)
        if resolved is None or Path(resolved).resolve().parent != fake_bin.resolve():
            raise RuntimeError(f"Provider isolation failed: {cli_name} resolves to {resolved}, expected a stub in {fake_bin}")


def make_executable_script(path: Path, body: str, *, windows_python: str | None = None) -> Path:
    """Write an executable shell script; on Windows build an equivalent native ``.exe`` instead.

    ``windows_python`` is Python source with the same observable behaviour as ``body``. Without
    it the shell script is written as-is (only useful where the test never executes it on Windows).
    """
    if IS_WINDOWS and windows_python is None and body.startswith("#!/usr/bin/env python3\n"):
        windows_python = body.split("\n", 1)[1]  # Already Python: run the same source natively.
    if IS_WINDOWS and windows_python is not None:
        return make_python_exe(path.with_suffix("") if path.suffix == ".sh" else path, windows_python)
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
        # Explicit state roots must be private like a real init leaves them (POSIX 0700; Windows
        # owner-only protected DACL) on every platform.
        from roundtable_rt.platform_compat import harden_private_dir

        harden_private_dir(self.state_dir)

        # Install loud sentinel stubs for agy/codex/claude so real provider CLIs are never reached.
        for cli_name in ("agy", "codex", "claude"):
            make_executable_script(
                self.fake_bin / cli_name,
                "#!/usr/bin/env bash\n"
                f'echo "HERMETIC_STUB_{cli_name.upper()}: unexpected provider binary invocation" >&2\n'
                "exit 99\n",
            )
            if IS_WINDOWS:
                # Windows PATH lookup only honours PATHEXT suffixes, so shadow real CLIs with .cmd stubs.
                (self.fake_bin / f"{cli_name}.cmd").write_text(
                    "@echo off\r\n"
                    f"echo HERMETIC_STUB_{cli_name.upper()}: unexpected provider binary invocation 1>&2\r\n"
                    "exit /b 99\r\n",
                    encoding="utf-8",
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
        if IS_WINDOWS:
            # Path.home() and the user-space install/skill locations use USERPROFILE on Windows.
            os.environ["USERPROFILE"] = str(self.fake_home)
            os.environ.pop("HOMEDRIVE", None)
            os.environ.pop("HOMEPATH", None)
            os.environ["LOCALAPPDATA"] = str(self.fake_home / "AppData" / "Local")
            os.environ["APPDATA"] = str(self.fake_home / "AppData" / "Roaming")
        os.environ["XDG_CONFIG_HOME"] = str(self.tmp / "config")
        os.environ["XDG_STATE_HOME"] = str(self.tmp / "xdg-state")
        os.environ["ROUNDTABLE_STATE_DIR"] = str(self.state_dir)
        os.environ["ROUNDTABLE_CONFIG"] = str(self.config_file)
        os.environ["CODEX_HOME"] = str(self.tmp / "codex-home")
        os.environ["CLAUDE_CONFIG_DIR"] = str(self.tmp / "claude-home")
        os.environ["GIT_CONFIG_GLOBAL"] = "/dev/null"
        os.environ["GIT_CONFIG_NOSYSTEM"] = "1"
        os.environ["PYTHONDONTWRITEBYTECODE"] = "1"
        os.environ["PATH"] = f"{self.fake_bin}{os.pathsep}{self._orig_env.get('PATH', '')}"
        assert_home_isolated(self.fake_home)
        assert_providers_stubbed(self.fake_bin)
        # Prompt assembly consumes role text; tests use fixtures instead of the shipped prose.
        role_texts = mock.patch("roundtable_rt.prompts.load_role_prompt_text", side_effect=role_text_fixture)
        role_texts.start()
        self.addCleanup(role_texts.stop)

    def tearDown(self) -> None:
        os.environ.clear()
        os.environ.update(self._orig_env)
        shutil.rmtree(self.tmp, ignore_errors=True)


def assert_private_mode(test: unittest.TestCase, path: Path, mode: int) -> None:
    """POSIX: exact permission bits. Windows: owner-only DACL (mode bits are not enforced there)."""
    if IS_WINDOWS:
        from roundtable_rt.platform_compat import private_dir_problem

        test.assertIsNone(private_dir_problem(path, require_protected=False), f"{path} is not private")
    else:
        import stat

        test.assertEqual(stat.S_IMODE(path.stat().st_mode), mode, str(path))
