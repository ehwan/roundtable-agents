"""Tests for platform mechanisms (process containment, launchers, PATHEXT, shims, DACL details).

Shared policy tests that must behave identically on every platform live in test_shared_policy.py.
"""

from __future__ import annotations

import contextlib
import io
import itertools
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from _support import SCRIPTS_DIR  # noqa: F401  (adds runtime package to sys.path)

from roundtable_rt import cli_runner, packaging, platform_compat
from roundtable_rt.platform_compat import IS_WINDOWS
from roundtable_rt.security import resolve_safe_executable

SLEEPER = "import time; time.sleep(60)"
GRANDCHILD = "import sys; sys.stdin.read(); sys.stdout.write('SURVIVED'); sys.stdout.flush()"


class PlatformCompatTests(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rt-compat-"))

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _spawn_family(self, launcher_tail: str, **kwargs) -> tuple[subprocess.Popen[bytes], int]:
        """Contained launcher whose grandchild shares its stdin/stdout pipes.

        The grandchild blocks on stdin and prints SURVIVED only if it is still alive when the test
        closes stdin, so reading stdout to EOF after a kill gives a deterministic verdict.
        """
        launcher = (
            "import subprocess, sys\n"
            f"child = subprocess.Popen([sys.executable, '-c', {GRANDCHILD!r}], stdin=sys.stdin, stdout=sys.stdout"
            f"{', creationflags=0x08000000' if IS_WINDOWS else ''})\n"
            "print(child.pid, flush=True)\n"
            f"{launcher_tail}"
        )
        proc = platform_compat.spawn_contained(
            [sys.executable, "-c", launcher], stdin=subprocess.PIPE, stdout=subprocess.PIPE, **kwargs,
        )
        self.addCleanup(lambda: proc.poll() is None and proc.kill())
        assert proc.stdout is not None
        grandchild = int(proc.stdout.readline())
        self.addCleanup(lambda: platform_compat.is_pid_alive(grandchild) and os.kill(grandchild, 9))
        return proc, grandchild

    def _assert_family_dead(self, proc: subprocess.Popen[bytes]) -> None:
        assert proc.stdin is not None and proc.stdout is not None
        try:
            proc.stdin.close()
        except OSError:
            pass
        # EOF arrives once every holder of the pipe (launcher and grandchild) has exited.
        self.assertNotIn(b"SURVIVED", proc.stdout.read())
        proc.stdout.close()

    def test_is_pid_alive_on_live_and_reaped_processes(self) -> None:
        # Windows probes must never call os.kill(pid, 0), which sends CTRL_C_EVENT there.
        guard = mock.patch.object(platform_compat.os, "kill", side_effect=AssertionError("os.kill on Windows"))
        with guard if IS_WINDOWS else contextlib.nullcontext():
            self.assertTrue(platform_compat.is_pid_alive(os.getpid()))
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            proc.wait()
            self.assertFalse(platform_compat.is_pid_alive(proc.pid))
        self.assertFalse(platform_compat.is_pid_alive(None))
        self.assertFalse(platform_compat.is_pid_alive(0))

    def test_posix_is_pid_alive_interprets_the_signal_zero_probe(self) -> None:
        cases = (
            (None, False, True),
            (None, True, False),
            (ProcessLookupError(), False, False),
            (PermissionError(), False, True),
            (PermissionError(), True, False),
            (OSError(), False, False),
        )
        for kill_effect, zombie, expected in cases:
            with self.subTest(kill_effect=type(kill_effect).__name__, zombie=zombie):
                with (
                    mock.patch.object(platform_compat, "IS_WINDOWS", False),
                    mock.patch.object(platform_compat.os, "kill", side_effect=kill_effect) as kill,
                    mock.patch.object(platform_compat, "_is_linux_zombie", return_value=zombie),
                ):
                    self.assertIs(platform_compat.is_pid_alive(4242), expected)
                kill.assert_called_once_with(4242, 0)

    def test_kill_process_tree_terminates_descendants(self) -> None:
        proc, grandchild = self._spawn_family("sys.stdin.read()\n")
        self.assertTrue(platform_compat.is_pid_alive(grandchild))
        platform_compat.kill_process_tree(proc)
        self.assertIsNotNone(proc.poll())
        self._assert_family_dead(proc)

    def test_nonblocking_lock_contention(self) -> None:
        path = self.tmp / "x.lock"
        first = os.open(path, os.O_CREAT | os.O_RDWR | platform_compat.O_BINARY, 0o600)
        second = os.open(path, os.O_CREAT | os.O_RDWR | platform_compat.O_BINARY, 0o600)
        try:
            platform_compat.lock_fd(first, blocking=False)
            with self.assertRaises(OSError):
                platform_compat.lock_fd(second, blocking=False)
            platform_compat.unlock_fd(first)
            platform_compat.lock_fd(second, blocking=False)
            platform_compat.unlock_fd(second)
        finally:
            os.close(first)
            os.close(second)

    def test_directory_lock_is_reentrant_across_calls(self) -> None:
        for _ in range(2):
            with platform_compat.directory_lock(self.tmp):
                pass

    def test_threaded_stream_process_round_trips_stdin_and_lines(self) -> None:
        echo = "import sys\nfor line in sys.stdin:\n    sys.stdout.write(line.upper())\nsys.stderr.write('done')\n"
        proc = platform_compat.spawn_contained(
            [sys.executable, "-c", echo],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        lines: list[bytes] = []
        out, err = cli_runner._stream_process_threaded(proc, b"one\ntwo\n", 30, lines.append)
        self.assertEqual(bytes(out).replace(b"\r\n", b"\n"), b"ONE\nTWO\n")
        self.assertEqual([line.rstrip(b"\r") for line in lines], [b"ONE", b"TWO"])
        self.assertEqual(bytes(err), b"done")
        self.assertEqual(proc.returncode, 0)

    def test_threaded_stream_process_times_out_and_kills(self) -> None:
        proc = platform_compat.spawn_contained(
            [sys.executable, "-c", SLEEPER],
            stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
        )
        # The deadline is created at t=0 and every later reading is far past it.
        clock = mock.Mock(monotonic=mock.Mock(side_effect=itertools.chain([0.0], itertools.repeat(1000.0))))
        with mock.patch.object(cli_runner, "time", clock), self.assertRaises(subprocess.TimeoutExpired):
            cli_runner._stream_process_threaded(proc, b"", 1, None)
        self.assertIsNotNone(proc.poll())

    @unittest.skipUnless(IS_WINDOWS, "npm .cmd shims use Windows path separators")
    def test_npm_shim_is_unwrapped_to_node_script(self) -> None:
        shim_dir = self.tmp / "npm"
        script = shim_dir / "node_modules" / "@scope" / "tool" / "bin" / "tool.js"
        script.parent.mkdir(parents=True)
        script.write_text("// js\n", encoding="utf-8")
        (shim_dir / "node.exe").write_bytes(b"")
        shim = shim_dir / "tool.cmd"
        shim.write_text(
            '@ECHO off\r\nendLocal & goto #_undefined_# 2>NUL || title %COMSPEC% & '
            '"%_prog%"  "%dp0%\\node_modules\\@scope\\tool\\bin\\tool.js" %*\r\n',
            encoding="utf-8",
        )
        argv = platform_compat._npm_shim_argv(shim)
        self.assertEqual(argv, [str(shim_dir / "node.exe"), str(script.resolve())])

    @unittest.skipUnless(IS_WINDOWS, "batch-file handling only applies on Windows")
    def test_unknown_batch_file_refuses_metacharacter_arguments(self) -> None:
        bat = self.tmp / "tool.cmd"
        bat.write_text("@echo off\r\necho %*\r\n", encoding="utf-8")
        self.assertEqual(platform_compat.prepare_argv([str(bat), "exec", "--json"]), [str(bat), "exec", "--json"])
        with self.assertRaises(ValueError):
            platform_compat.prepare_argv([str(bat), '{"a":"b"}'])
        with self.assertRaises(ValueError):
            platform_compat.prepare_argv([str(bat), "x&calc"])

    @unittest.skipUnless(IS_WINDOWS, "PATHEXT resolution only applies on Windows")
    def test_resolve_safe_executable_honours_pathext(self) -> None:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        (bin_dir / "fakecli.exe").write_bytes(b"MZ")
        (bin_dir / "fakecli.ps1").write_text("x", encoding="utf-8")
        found = resolve_safe_executable("fakecli", env_path=str(bin_dir))
        self.assertEqual(Path(found).name.lower(), "fakecli.exe")
        self.assertIsNone(resolve_safe_executable("missingcli", env_path=str(bin_dir)))

    def test_windows_suffix_policy_keeps_pathext_order_and_explicit_paths(self) -> None:
        with mock.patch.object(platform_compat, "IS_WINDOWS", True):
            with mock.patch.dict(os.environ, {"PATHEXT": ".CMD;.JS;.EXE;.PS1;.BAT"}):
                self.assertEqual(platform_compat.executable_suffixes(), [".cmd", ".exe", ".bat"])
                base = Path("tools") / "cli"
                self.assertEqual(
                    platform_compat.candidate_executables(base),
                    [Path("tools") / "cli.cmd", Path("tools") / "cli.exe", Path("tools") / "cli.bat"],
                )
                # An explicit launchable suffix is never PATHEXT-expanded; other suffixes are.
                self.assertEqual(platform_compat.candidate_executables(Path("tools") / "cli.EXE"), [Path("tools") / "cli.EXE"])
                self.assertEqual(
                    platform_compat.candidate_executables(Path("tools") / "cli.js"),
                    [Path("tools") / "cli.js.cmd", Path("tools") / "cli.js.exe", Path("tools") / "cli.js.bat"],
                )
            env = {k: v for k, v in os.environ.items() if k != "PATHEXT"}
            with mock.patch.dict(os.environ, env, clear=True):
                self.assertEqual(platform_compat.executable_suffixes(), [".com", ".exe", ".bat", ".cmd"])
            for name, expected in (("tool.bat", True), ("tool.COM", True), ("tool.ps1", False), ("tool", False)):
                target = self.tmp / name
                target.write_bytes(b"x")
                with self.subTest(name=name):
                    self.assertIs(platform_compat.is_executable_file(target), expected)
                target.unlink()
            self.assertFalse(platform_compat.is_executable_file(self.tmp / "missing.exe"))

    @unittest.skipIf(IS_WINDOWS, "POSIX executable-bit semantics")
    def test_resolve_safe_executable_requires_exec_bit_on_posix(self) -> None:
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        tool = bin_dir / "fakecli"
        tool.write_text("#!/bin/sh\n", encoding="utf-8")
        tool.chmod(0o644)
        self.assertIsNone(resolve_safe_executable("fakecli", env_path=str(bin_dir)))
        tool.chmod(0o755)
        self.assertEqual(resolve_safe_executable("fakecli", env_path=str(bin_dir)), str(tool.resolve()))

    def test_launcher_round_trips_through_installation_metadata(self) -> None:
        store = self.tmp / "bin" / ".roundtable"
        store.mkdir(parents=True)
        meta = {
            "current": "roundtable-1.0.0-0123456789ab.pyz",
            "previous": None,
            "version": "1.0.0",
            "python": sys.executable,
        }
        launcher = packaging._launcher_for_installation(meta, store)
        self.assertIsNotNone(launcher)
        path = packaging.launcher_path_for(self.tmp / "bin")
        packaging._atomic_write_text(path, launcher, 0o755)
        # Bytes on disk must match exactly (no newline translation on Windows).
        self.assertEqual(packaging._read_launcher(path), launcher)
        if IS_WINDOWS:
            self.assertEqual(path.name, "roundtable.cmd")
            self.assertIn('"%PY%" -I -B "%ARCHIVE%" %*', launcher)
            sh = packaging._render_launcher_script(sys.executable, store / meta["current"], "1.0.0", posix_sh=True)
            self.assertTrue(sh.startswith("#!/bin/sh\n"))
            self.assertNotIn("\\", sh.split("\n", 4)[3])
            unsafe = dict(meta, python=r"C:\bad&dir\python.exe")
            self.assertIsNone(packaging._launcher_for_installation(unsafe, store))
        else:
            self.assertEqual(path.name, "roundtable")
            self.assertTrue(launcher.startswith("#!/bin/sh\n"))

    def test_spawn_contained_kills_grandchild_after_launcher_exits(self) -> None:
        # taskkill /T follows parent links, so an orphan whose launcher already exited escapes it;
        # the Job Object (Windows) / session group (POSIX) must still reach it.
        proc, orphan = self._spawn_family("")
        proc.wait()
        self.assertTrue(platform_compat.is_pid_alive(orphan))
        platform_compat.kill_process_tree(proc)
        self._assert_family_dead(proc)

    @unittest.skipUnless(IS_WINDOWS, "per-user lock directory is Windows-only")
    def test_windows_lock_dir_ignores_temp_overrides(self) -> None:
        original = {key: os.environ.get(key) for key in ("TEMP", "TMP", "LOCALAPPDATA")}
        self.addCleanup(lambda: [os.environ.__setitem__(k, v) if v is not None else os.environ.pop(k, None)
                                 for k, v in original.items()])
        os.environ["LOCALAPPDATA"] = str(self.tmp / "lad")
        first = platform_compat._windows_dir_lock_file(self.tmp)
        os.environ["TEMP"] = os.environ["TMP"] = str(self.tmp / "other-temp")
        self.assertEqual(platform_compat._windows_dir_lock_file(self.tmp), first)
        self.assertTrue(str(first).startswith(str(self.tmp / "lad" / "roundtable" / "locks")))
        self.assertIsNone(platform_compat.private_dir_problem(first.parent))

    def test_validate_session_id_rejects_escaping_and_reserved_names(self) -> None:
        for good in ("RT-20261201-144723-83b8", "golden-v2", "a.b_c-1"):
            self.assertEqual(platform_compat.validate_session_id(good), good)
        for bad in ("", "C:x", "c:\\x", "../x", "a/b", "a\\b", "a..b", "a.", ".hidden", "-x", "NUL", "nul.txt",
                    "COM1", "lpt9.log", "CON", "x" * 129, "a b", "a\x00b"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                platform_compat.validate_session_id(bad)

    @unittest.skipUnless(IS_WINDOWS, "npm .cmd shims use Windows path separators")
    def test_npm_shim_rejects_escaping_or_repo_local_targets(self) -> None:
        shim_dir = self.tmp / "npm"
        shim_dir.mkdir()
        (shim_dir / "node.exe").write_bytes(b"")
        outside = self.tmp / "outside.js"
        outside.write_text("// js\n", encoding="utf-8")
        shim = shim_dir / "tool.cmd"
        shim.write_text('@ECHO off\r\n"%_prog%"  "%dp0%\\..\\outside.js" %*\r\n', encoding="utf-8")
        # A recognised shim that fails validation must raise, never fall back to cmd.exe.
        with self.assertRaisesRegex(ValueError, "UNSAFE_NPM_SHIM"):
            platform_compat._npm_shim_argv(shim)
        with self.assertRaisesRegex(ValueError, "UNSAFE_NPM_SHIM"):
            platform_compat.prepare_argv([str(shim), "--version"])
        inside = shim_dir / "node_modules" / "tool.js"
        inside.parent.mkdir()
        inside.write_text("// js\n", encoding="utf-8")
        shim.write_text('@ECHO off\r\n"%_prog%"  "%dp0%\\node_modules\\tool.js" %*\r\n', encoding="utf-8")
        self.assertIsNotNone(platform_compat._npm_shim_argv(shim))
        with self.assertRaisesRegex(ValueError, "inside the target repository"):
            platform_compat._npm_shim_argv(shim, repo_root=self.tmp)
        # A plain (non-npm) batch file is still not treated as a shim.
        plain = shim_dir / "plain.cmd"
        plain.write_text("@echo off\r\necho %*\r\n", encoding="utf-8")
        self.assertIsNone(platform_compat._npm_shim_argv(plain))

    @unittest.skipUnless(IS_WINDOWS, "drive-relative names exist only on Windows")
    def test_resolve_safe_executable_rejects_drive_relative_names(self) -> None:
        with self.assertRaises(ValueError):
            resolve_safe_executable("C:python")

    @unittest.skipUnless(IS_WINDOWS, "DACL inheritance/protection is a Windows mechanism")
    def test_windows_root_needs_protected_dacl_children_may_inherit(self) -> None:
        # Shared policy (private roots) is in test_shared_policy; this covers the DACL mechanism:
        # a root must be protected, a child of a hardened root may inherit, and an inherited
        # Everyone ACE is reported by SID.
        root = self.tmp / "state"
        root.mkdir()
        self.assertIn("inherits", platform_compat.private_dir_problem(root) or "inherits")
        platform_compat.harden_private_dir(root)
        self.assertIsNone(platform_compat.private_dir_problem(root))
        child = root / "sessions"
        child.mkdir()
        self.assertIn("inherits", platform_compat.private_dir_problem(child))
        self.assertIsNone(platform_compat.private_dir_problem(child, require_protected=False))
        subprocess.run(["icacls", str(root), "/grant", "*S-1-1-0:(OI)(CI)R"], check=True, capture_output=True)
        self.assertIn("S-1-1-0", platform_compat.private_dir_problem(root))

    @unittest.skipUnless(IS_WINDOWS, "CreateProcess quoting and drive-relative paths are Windows mechanisms")
    def test_windows_run_test_argv_quoting_and_drive_relative_paths(self) -> None:
        from roundtable_rt import engine

        repo = self.tmp / "repo"
        repo.mkdir()
        argv = engine._resolve_test_argv(['"python"', '"-c"', "pass"], str(repo))
        self.assertTrue(os.path.isabs(argv[0]))
        self.assertEqual(argv[1:], ["-c", "pass"])
        with self.assertRaisesRegex(ValueError, "drive-relative"):
            engine._resolve_test_argv(["C:rtfaketool"], str(repo))
        # CreateProcess/cmd.exe would search the cwd first for a .bat; the resolver never does.
        (repo / "rtfaketool.bat").write_text("@echo off\r\n", encoding="utf-8")
        cwd = os.getcwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, cwd)
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_NOT_FOUND"):
            engine._resolve_test_argv(["rtfaketool"], str(repo))

    def test_path_install_preserves_backup_when_restore_fails(self) -> None:
        from unittest import mock

        parent = self.tmp / "skills"
        target = parent / "roundtable"
        target.mkdir(parents=True)
        (target / "SKILL.md").write_text("old", encoding="utf-8")

        def fake_stage(source, staged, launcher_path):
            staged.mkdir(parents=True)
            (staged / "SKILL.md").write_text("new", encoding="utf-8")
            return {"content_sha256": "x"}

        real_rename = os.rename
        calls: list[tuple[str, str]] = []

        def flaky_rename(src, dst):
            calls.append((Path(src).name, Path(dst).name))
            if len(calls) >= 2:  # new tree -> target, then backup -> target both fail
                raise OSError(13, "simulated sharing violation")
            return real_rename(src, dst)

        with mock.patch.object(packaging, "_stage_thin_skill_tree", fake_stage), \
                mock.patch.object(packaging.os, "rename", flaky_rename), \
                self.assertRaisesRegex(ValueError, "preserved at"):
            packaging._install_thin_by_path(None, target, force=True, state_roots=[], launcher_path=self.tmp / "rt")
        backups = list(parent.glob(".roundtable-sync-*/previous/SKILL.md"))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding="utf-8"), "old")

    @unittest.skipUnless(IS_WINDOWS, "Git Bash companion launcher is Windows-only")
    def test_git_bash_companion_must_match_installation(self) -> None:
        store = self.tmp / "bin" / ".roundtable"
        store.mkdir(parents=True)
        meta = {"current": "roundtable-1.0.0-0123456789ab.pyz", "previous": None, "version": "1.0.0", "python": sys.executable}
        launcher = packaging.launcher_path_for(self.tmp / "bin")
        companion = launcher.with_name(packaging.GIT_BASH_LAUNCHER_NAME)
        self.assertIn("MISSING", packaging._git_bash_companion_issue(launcher, store, meta))
        good = packaging._render_launcher_script(sys.executable, store / meta["current"], "1.0.0", posix_sh=True)
        packaging._atomic_write_text(companion, good, 0o755)
        self.assertIsNone(packaging._git_bash_companion_issue(launcher, store, meta))
        packaging._atomic_write_text(companion, good.replace("1.0.0", "0.9.0"), 0o755)
        self.assertIn("MISMATCH", packaging._git_bash_companion_issue(launcher, store, meta))

    def test_text_file_arguments_preserve_newlines_quotes_and_metacharacters(self) -> None:
        from roundtable_rt import cli

        text = 'line one\r\nhas "quotes" & %PATH% ^ | <x>\r\n'
        path = self.tmp / "content.txt"
        path.write_bytes(text.encode("utf-8"))
        self.assertEqual(cli._read_text_file_arg(str(path), "content", [False]), 'line one\nhas "quotes" & %PATH% ^ | <x>')
        big = self.tmp / "big.txt"
        big.write_bytes(b"x" * (cli.MAX_TEXT_FILE_BYTES + 1))
        with self.assertRaises(ValueError):
            cli._read_text_file_arg(str(big), "content", [False])
        with self.assertRaises(SystemExit):
            cli.main(["summary", "RT-x", "--content", "a", "--content-file", str(path)])
        with self.assertRaises(SystemExit):
            cli.main(["summary", "RT-x", "--content-file", ""])

    def test_parse_proc_stat_state_handles_parens_and_zombies(self) -> None:
        self.assertEqual(platform_compat._parse_proc_stat_state("32 (python3) Z 1 31 31"), "Z")
        self.assertEqual(platform_compat._parse_proc_stat_state("42 (my ) tricky) proc) Z 1"), "Z")
        self.assertEqual(platform_compat._parse_proc_stat_state("99 (worker) S 1 99"), "S")
        self.assertIsNone(platform_compat._parse_proc_stat_state("malformed"))
        if sys.platform.startswith("linux"):
            # An exited but unreaped child is a zombie; is_pid_alive must treat it as dead.
            proc = subprocess.Popen([sys.executable, "-c", "pass"])
            try:
                # Block until the child exits while leaving it unreaped.
                os.waitid(os.P_PID, proc.pid, os.WEXITED | os.WNOWAIT)
                self.assertFalse(platform_compat.is_pid_alive(proc.pid))
            finally:
                proc.wait()

    def test_link_like_detection(self) -> None:
        target = self.tmp / "target"
        target.mkdir()
        link = self.tmp / "link"
        try:
            os.symlink(target, link, target_is_directory=True)
        except (OSError, NotImplementedError):
            if not IS_WINDOWS:
                raise
            # Unprivileged Windows: fall back to a junction, which must also count as a link.
            subprocess.run(["cmd", "/c", "mklink", "/J", str(link), str(target)], check=True, capture_output=True)
        self.assertTrue(platform_compat.lstat_is_link_like(link))
        self.assertFalse(platform_compat.lstat_is_link_like(target))


if __name__ == "__main__":
    unittest.main()
