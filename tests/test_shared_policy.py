"""Policy tests that must pass identically on POSIX (Linux/macOS/WSL) and native Windows.

Only the fixtures differ by platform (chmod vs icacls to widen permissions, symlink vs junction to
create a directory link); every assertion is about the shared policy:

* state roots (repository-local and external) and their ``sessions``/``locks`` must be private;
  only ``init`` creates or repairs them, and only when they are Roundtable's own;
* every session access, including read-only ``status``/``view``/``list`` and each ``--watch``
  refresh, refuses a linked or non-private state tree without caching approval;
* ``run-test`` argv mode never runs a repository executable (``--shell`` is the opt-in);
* blocking lock waits are bounded; thin skills are scanned with one suffix list;
* the path-based export never publishes or deletes a replaced temporary file.
"""

from __future__ import annotations

import io
import os
import shutil
import subprocess
import sys
import time
import unittest
from pathlib import Path
from unittest import mock

from _support import IS_WINDOWS, HermeticUnitTestCase, init_hermetic_git_repo, link_dir, link_file

from roundtable_rt import cli, config, engine, engine_views, packaging, platform_compat, storage

_EVERYONE = "*S-1-1-0"


def widen(path: Path) -> None:
    """Give other accounts access (Windows: inheritable Everyone ACE; POSIX: group/other bits)."""
    if IS_WINDOWS:
        subprocess.run(["icacls", str(path), "/grant", f"{_EVERYONE}:(OI)(CI)R"], check=True, capture_output=True)
    else:
        os.chmod(path, 0o755)


def narrow(path: Path) -> None:
    """Undo ``widen`` without repairing anything else."""
    if IS_WINDOWS:
        subprocess.run(["icacls", str(path), "/remove:g", _EVERYONE], check=True, capture_output=True)
    else:
        os.chmod(path, 0o700)


def fingerprint(path: Path) -> object:
    """Everything a permission repair could change."""
    if IS_WINDOWS:
        return platform_compat.describe_path_security(path)
    info = os.lstat(path)
    return (info.st_mode, info.st_uid)


class SharedStatePolicyTests(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        for key in ("ROUNDTABLE_SUBCLI", "ROUNDTABLE_PARTICIPANT"):
            os.environ.pop(key, None)  # Act as the host even under `roundtable run-test`.
        os.environ["ROUNDTABLE_CONFIG"] = str(self.tmp / "no-config.toml")

    def _session_under(self, root: Path, name: str) -> tuple[Path, str]:
        repo = init_hermetic_git_repo(self.tmp / f"{name}-repo")
        os.environ["ROUNDTABLE_STATE_DIR"] = str(root)
        sid = engine.init_session(repo=str(repo), title="t", agenda="a", host="claude", participants="claude,codex",
                                  mode="discuss")["session_id"]
        return repo, sid

    # ---- privacy primitive --------------------------------------------------------------------

    def test_private_dir_problem_detects_and_harden_repairs(self) -> None:
        root = self.tmp / "priv"
        root.mkdir()
        platform_compat.harden_private_dir(root)
        self.assertIsNone(platform_compat.private_dir_problem(root))
        widen(root)
        self.assertIsNotNone(platform_compat.private_dir_problem(root))
        platform_compat.harden_private_tree(root)
        self.assertIsNone(platform_compat.private_dir_problem(root))
        self.assertTrue(platform_compat.owner_is_repairable(root))

    # ---- external state roots -----------------------------------------------------------------

    def test_external_root_privacy_is_enforced_and_repaired_only_by_init(self) -> None:
        root = self.tmp / "ext-state"
        root.mkdir()
        (root / "sessions").mkdir()
        widen(root)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            config._validate_external_state_root(root, initialize=False)
        config._validate_external_state_root(root, initialize=False, preflight=True)  # init's preflight
        config._validate_external_state_root(root, initialize=True)
        self.assertIsNone(platform_compat.private_dir_problem(root))
        # A missing root is created private by init.
        fresh = self.tmp / "fresh-ext" / "state"
        config._validate_external_state_root(fresh, initialize=True)
        self.assertIsNone(platform_compat.private_dir_problem(fresh))
        # A directory that is not Roundtable's own is never re-permissioned, even by init.
        other = self.tmp / "not-roundtable"
        other.mkdir()
        (other / "notes.txt").write_text("x", encoding="utf-8")
        widen(other)
        before = fingerprint(other)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            config._validate_external_state_root(other, initialize=True)
        self.assertEqual(fingerprint(other), before)
        # A linked root is refused outright.
        alias = self.tmp / "ext-alias"
        link_dir(alias, root)
        with self.assertRaisesRegex(ValueError, "real directory"):
            config._validate_external_state_root(alias, initialize=True)

    def test_init_repairs_permissive_children_under_a_private_root(self) -> None:
        root = self.tmp / "child-root"
        config._validate_external_state_root(root, initialize=True)
        (root / "sessions").mkdir()
        widen(root / "sessions")
        self.assertIsNone(platform_compat.private_dir_problem(root))
        with self.assertRaisesRegex(ValueError, "sessions"):
            config._validate_external_state_root(root, initialize=False)
        config._validate_external_state_root(root, initialize=False, preflight=True)
        config._validate_external_state_root(root, initialize=True)
        self.assertIsNone(platform_compat.private_dir_problem(root / "sessions", require_protected=False))

    # ---- repository-local state directory (public validator) ----------------------------------

    def test_repo_state_dir_init_repairs_only_its_own_directory(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "local-repo")
        local = repo / config.REPO_STATE_DIRNAME

        def validate(**kwargs: bool) -> bool:
            return config.validate_state_root(local, repo, allow_project_override=True, **kwargs)

        # Not Roundtable's own (no marker): init refuses and leaves permissions untouched.
        local.mkdir()
        (local / "unrelated.txt").write_text("x", encoding="utf-8")
        widen(local)
        before = fingerprint(local)
        with self.assertRaisesRegex(ValueError, "UNSAFE_REPO_STATE_DIR"):
            validate(initialize=True)
        self.assertEqual(fingerprint(local), before)
        shutil.rmtree(local)
        # Fresh: init creates it private with its marker.
        self.assertTrue(validate(initialize=True))
        self.assertIsNone(platform_compat.private_dir_problem(local))
        self.assertEqual((local / ".gitignore").read_bytes(), b"*\n")
        # Widened root or child: other commands fail closed, init repairs (same on every platform).
        (local / "locks").mkdir(mode=0o700)
        platform_compat.harden_private_tree(local)
        for target in (local, local / "locks"):
            with self.subTest(target=target.name):
                widen(target)
                with self.assertRaisesRegex(ValueError, "not private"):
                    validate(require_initialized=True)
                self.assertTrue(validate(preflight=True))
                self.assertTrue(validate(initialize=True))
                self.assertTrue(validate(require_initialized=True))

    # ---- session access: init, status, view, list, watch --------------------------------------

    def test_public_init_repairs_root_and_session_access_refuses_unsafe_trees(self) -> None:
        root = self.tmp / "ext-root"
        root.mkdir()
        widen(root)
        repo, sid = self._session_under(root, "init")  # init repairs the dedicated, empty root
        self.assertIsNone(platform_compat.private_dir_problem(root))
        self.assertEqual(engine.get_status(sid)["session_id"], sid)
        widen(root)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine.get_status(sid)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine_views.view_session(sid, "transcript")
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine_views.list_sessions(str(repo))
        narrow(root)
        # A non-private session directory is refused by readers too.
        session = storage.session_dir(sid)
        widen(session)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine.get_status(sid)
        narrow(session)
        # A link in place of the session directory is refused.
        moved = self.tmp / "moved-session"
        os.rename(session, moved)
        link_dir(session, moved)
        with self.assertRaisesRegex(ValueError, "not a link or junction"):
            storage.session_dir(sid)

    def test_link_at_configured_root_and_linked_sessions_are_refused(self) -> None:
        root = self.tmp / "reads-root"
        repo, sid = self._session_under(root, "reads")
        # A link AT the configured root is seen although get_state_root() canonicalises it.
        alias = self.tmp / "root-alias"
        link_dir(alias, root)
        os.environ["ROUNDTABLE_STATE_DIR"] = str(alias)
        with self.assertRaisesRegex(ValueError, "not a link or junction"):
            engine.get_status(sid)
        os.environ["ROUNDTABLE_STATE_DIR"] = str(root)
        # A linked session directory is never listed or followed.
        elsewhere = self.tmp / "elsewhere-session"
        shutil.copytree(storage.session_dir(sid), elsewhere)
        linked_id = "RT-20990101-000000-link"
        link_dir(root / "sessions" / linked_id, elsewhere)
        listed = {entry["id"] for entry in engine_views.list_sessions(str(repo))}
        self.assertIn(sid, listed)
        self.assertNotIn(linked_id, listed)

    def test_status_watch_revalidates_root_on_every_refresh(self) -> None:
        root = self.tmp / "watch-root"
        repo, sid = self._session_under(root, "watch")
        refreshes: list[str] = []
        real_get_status = cli.get_status

        def counting_get_status(session_id: str):
            refreshes.append(session_id)
            return real_get_status(session_id)

        with mock.patch.object(cli.time, "sleep", lambda _s: widen(root)), \
                mock.patch.object(cli, "get_status", counting_get_status), \
                mock.patch("sys.stdout", new_callable=io.StringIO):
            rc = cli.main(["status", sid, "--watch", "--iterations", "2", "--interval", "1", "--json"])
        self.assertEqual(len(refreshes), 2, "the watch loop must attempt the second refresh")
        self.assertNotEqual(rc, 0, "the second refresh must fail after the root was widened")
        narrow(root)
        self.assertEqual(engine.get_status(sid)["session_id"], sid)
        # Swap the root for a link to an identical private copy between refreshes (same process).
        copy = self.tmp / "watch-root-copy"
        shutil.copytree(root, copy)
        platform_compat.harden_private_tree(copy)
        shutil.rmtree(root)
        link_dir(root, copy)
        with self.assertRaisesRegex(ValueError, "not a link or junction"):
            engine.get_status(sid)

    # ---- run-test -----------------------------------------------------------------------------

    def _tool(self, directory: Path, name: str) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        if IS_WINDOWS:
            tool = directory / f"{name}.exe"
            tool.write_bytes(b"MZ")
        else:
            tool = directory / name
            tool.write_text("#!/bin/sh\nexit 0\n", encoding="utf-8")
            tool.chmod(0o755)
        return tool

    def test_run_test_never_runs_repository_executables_in_argv_mode(self) -> None:
        repo = self.tmp / "rt-repo"
        repo.mkdir()
        self._tool(repo, "rtfaketool")
        cwd = os.getcwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, cwd)
        # Bare names never resolve from the repository/cwd.
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_NOT_FOUND"):
            engine._resolve_test_argv(["rtfaketool"], str(repo))
        # Nor through an absolute PATH entry inside the repository (e.g. a repository virtualenv).
        venv = repo / ".venv" / ("Scripts" if IS_WINDOWS else "bin")
        tool = self._tool(venv, "rtfaketool")
        os.environ["PATH"] = f"{venv}{os.pathsep}{os.environ['PATH']}"
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_IN_REPO"):
            engine._resolve_test_argv(["rtfaketool"], str(repo))
        # Explicit paths into the repository are refused too (relative to the work root or absolute).
        relative = os.path.relpath(tool, repo)
        for explicit in (relative, f".{os.sep}{relative}", str(tool)):
            with self.subTest(explicit=explicit), self.assertRaisesRegex(ValueError, "TEST_COMMAND_IN_REPO"):
                engine._resolve_test_argv([explicit, "-x"], str(repo))
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_NOT_FOUND"):
            engine._resolve_test_argv([os.path.join("missing", "tool")], str(repo))
        # Programs outside the repository are honoured, by name or explicit path.
        self.assertEqual(engine._resolve_test_argv([sys.executable, "-c", "pass"], str(repo))[1:], ["-c", "pass"])
        python_name = "python" if IS_WINDOWS else "python3"
        argv = engine._resolve_test_argv([python_name, "-c", "pass"], str(repo))
        self.assertTrue(os.path.isabs(argv[0]))

    def test_run_test_refuses_links_in_either_direction_and_keeps_invocation_path(self) -> None:
        repo = self.tmp / "link-repo"
        repo.mkdir()
        outside = self.tmp / "outside-bin"
        external_tool = self._tool(outside, "rtexternal")
        inside_tool = self._tool(repo / "bin", "rtinside")
        # An external link to an external interpreter (a typical virtualenv `python`) is honoured
        # and started under its own path, not its resolved target.
        venv_bin = self.tmp / "ext-venv" / ("Scripts" if IS_WINDOWS else "bin")
        venv_bin.mkdir(parents=True)
        venv_python = venv_bin / Path(sys.executable).name
        link_file(self, venv_python, Path(sys.executable))
        argv = engine._resolve_test_argv([str(venv_python), "-c", "pass"], str(repo))
        self.assertEqual(os.path.normcase(argv[0]), os.path.normcase(str(venv_python)))
        # A link located in the repository is refused even though it points outside...
        inside_link = repo / "bin" / external_tool.name
        link_file(self, inside_link, external_tool)
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_IN_REPO"):
            engine._resolve_test_argv([str(inside_link)], str(repo))
        # ...and an outside link that points into the repository is refused too.
        outside_link = outside / inside_tool.name
        link_file(self, outside_link, inside_tool)
        with self.assertRaisesRegex(ValueError, "TEST_COMMAND_IN_REPO"):
            engine._resolve_test_argv([str(outside_link)], str(repo))

    def test_init_repairs_a_single_non_private_session_so_it_is_readable_again(self) -> None:
        root = self.tmp / "session-root"
        repo, sid = self._session_under(root, "one-session")
        session = storage.session_dir(sid)
        widen(session)
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine.get_status(sid)
        # The init that the error message points to repairs the dedicated tree, including that session.
        engine.init_session(repo=str(repo), title="t2", agenda="a", host="claude", participants="claude,codex",
                            mode="discuss")
        self.assertIsNone(platform_compat.private_dir_problem(session, require_protected=False))
        self.assertEqual(engine.get_status(sid)["session_id"], sid)

    def test_non_private_sibling_session_never_blocks_a_healthy_one(self) -> None:
        root = self.tmp / "sibling-root"
        repo, healthy = self._session_under(root, "siblings")
        unsafe = engine.init_session(repo=str(repo), title="u", agenda="a", host="claude",
                                     participants="claude,codex", mode="discuss")["session_id"]
        widen(storage.session_dir(unsafe))
        # The healthy session keeps working: status, locked writes and listing.
        self.assertEqual(engine.get_status(healthy)["session_id"], healthy)
        with storage.session_lock(healthy):
            pass
        listed = {entry["id"]: entry for entry in engine_views.list_sessions()}
        self.assertNotIn("unsafe", listed[healthy])
        self.assertTrue(listed[unsafe]["unsafe"])
        self.assertNotIn("title", listed[unsafe], "an unsafe session must not be read")
        # The unsafe one itself is refused.
        with self.assertRaisesRegex(ValueError, "UNSAFE_STATE_DIR"):
            engine.get_status(unsafe)

    def test_run_test_launches_exactly_the_checked_path(self) -> None:
        repo = self.tmp / "exact-repo"
        repo.mkdir()
        outside = self.tmp / "exact-outside"
        tool = self._tool(outside / "bin", "rtexact")
        # The returned launch path is the checked absolute path itself, never a renormalised spelling.
        self.assertEqual(engine._resolve_test_argv([str(tool), "-x"], str(repo)), [str(tool), "-x"])
        # '..' components are refused: after a symlink they reach a different file than their
        # lexically normalised form, so the checked and launched paths could disagree.
        dotted = str(outside / "bin" / ".." / "bin" / tool.name)
        with self.assertRaisesRegex(ValueError, "UNSAFE_RELATIVE_BINARY"):
            engine._resolve_test_argv([dotted], str(repo))

    # ---- locks, suffixes, export --------------------------------------------------------------

    def test_blocking_lock_wait_is_bounded(self) -> None:
        path = self.tmp / "held.lock"
        first = os.open(path, os.O_CREAT | os.O_RDWR | platform_compat.O_BINARY, 0o600)
        second = os.open(path, os.O_CREAT | os.O_RDWR | platform_compat.O_BINARY, 0o600)
        try:
            platform_compat.lock_fd(first)
            with self.assertRaises(BlockingIOError):
                platform_compat.lock_fd(second, blocking=False)
            started = time.monotonic()
            with self.assertRaisesRegex(platform_compat.LockTimeoutError, "LOCK_TIMEOUT"):
                platform_compat.lock_fd(second, timeout=0.3)
            self.assertLess(time.monotonic() - started, 5)
            self.assertEqual(platform_compat.LOCK_TIMEOUT_SEC, 30.0)
            platform_compat.unlock_fd(first)
            platform_compat.lock_fd(second, timeout=0.3)
            platform_compat.unlock_fd(second)
        finally:
            os.close(first)
            os.close(second)

    def test_executable_suffix_scan_is_identical_on_every_platform(self) -> None:
        self.assertEqual(
            packaging._EXECUTABLE_SUFFIXES,
            (".sh", ".py", ".pyz", ".cmd", ".bat", ".ps1", ".exe", ".com", ".vbs", ".js"),
        )
        skill = self.tmp / "skill"
        (skill / "rules").mkdir(parents=True)
        (skill / "SKILL.md").write_text("x", encoding="utf-8")
        for name in ("run.cmd", "tool.ps1", "helper.js"):
            (skill / "rules" / name).write_text("x", encoding="utf-8")
        self.assertEqual(packaging.find_executable_entries(skill), ["rules/helper.js", "rules/run.cmd", "rules/tool.ps1"])

    def test_path_export_never_publishes_or_deletes_a_replaced_temporary_file(self) -> None:
        directory = self.tmp / "export-dir"
        directory.mkdir()
        real_check = engine_views._assert_stable_export_dir
        calls = {"n": 0}

        def swap_after_write(path, expected):
            calls["n"] += 1
            if calls["n"] == 3:  # entry, before-write, after-write: swap the temp file just before rename
                # Rename a different file over the temp path (a fresh inode, unlike unlink+create,
                # which POSIX filesystems may satisfy by reusing the freed inode number).
                temp = next(directory.glob(".export-*.tmp"))
                replacement = directory / "attacker.tmp"
                replacement.write_text("ATTACKER", encoding="utf-8")
                os.replace(replacement, temp)
            return real_check(path, expected)

        with mock.patch.object(engine_views, "_assert_stable_export_dir", swap_after_write), \
                self.assertRaisesRegex(ValueError, "changed while exporting"):
            engine_views._write_export_file_by_path(directory, "summary.md", "real content\n")
        self.assertFalse((directory / "summary.md").exists())
        leftovers = list(directory.glob(".export-*.tmp"))
        self.assertEqual([p.read_text(encoding="utf-8") for p in leftovers], ["ATTACKER"])
        leftovers[0].unlink()
        engine_views._write_export_file_by_path(directory, "summary.md", "real content\n")
        self.assertEqual((directory / "summary.md").read_text(encoding="utf-8"), "real content\n")
        self.assertEqual(list(directory.glob(".export-*.tmp")), [])

    def test_open_regular_nofollow_rejects_links(self) -> None:
        target = self.tmp / "real"
        target.mkdir()
        (target / "f.txt").write_text("x", encoding="utf-8")
        link = link_dir(self.tmp / "dirlink", target)
        with self.assertRaises(OSError):
            platform_compat.open_regular_nofollow(link)
        os.close(platform_compat.open_regular_nofollow(target / "f.txt"))


if __name__ == "__main__":
    unittest.main()
