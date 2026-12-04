"""Host access preflight (verify --host-access) and TIMEOUT stderr diagnostics."""

from __future__ import annotations

import errno
import io
import json
import os
import unittest
from contextlib import redirect_stderr, redirect_stdout
from pathlib import Path
from unittest import mock

from tests._support import HermeticUnitTestCase, init_hermetic_git_repo, make_executable_script

from roundtable_rt import preflight  # noqa: E402
from roundtable_rt.cli import main as cli_main  # noqa: E402
from roundtable_rt.cli_runner import (  # noqa: E402
    MAX_TIMEOUT_STDERR_CHARS,
    classify_timeout_hint,
    redact_captured_text,
    run_sub_cli,
    sanitize_diagnostic_text,
)
from roundtable_rt.platform_compat import IS_WINDOWS  # noqa: E402

FAKE_SECRET = "sk-ABCDEFGHIJKLMNOPQRSTUVWX1234"


def _by(res: dict, check: str, participant: str | None = None) -> list[dict]:
    return [
        c for c in res["checks"]
        if c["check"] == check and (participant is None or c.get("participant") == participant)
    ]


class _NoProgramRuns:
    """Fail loudly if the preflight tries to spawn a participant CLI."""

    def __enter__(self):
        boom = mock.Mock(side_effect=AssertionError("preflight must not run participant programs"))
        self._patches = [
            mock.patch("roundtable_rt.cli_runner.spawn_contained", boom),
            mock.patch("roundtable_rt.cli_runner.run_contained", boom),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()
        return False


class TempAccessPreflightTests(unittest.TestCase):
    def test_posix_temp_discovery_failure_is_structured(self) -> None:
        with (
            mock.patch.object(preflight, "IS_WINDOWS", False),
            mock.patch.object(preflight.tempfile, "gettempdir", side_effect=FileNotFoundError(errno.ENOENT, "No temp dir")),
            mock.patch.object(preflight, "_disposable_write") as write,
        ):
            checks = preflight.check_temp_access()
        write.assert_not_called()
        self.assertEqual(len(checks), 1)
        self.assertEqual((checks[0]["check"], checks[0]["status"], checks[0]["errno"]), ("temp", "missing", "ENOENT"))


class HostAccessPreflightTests(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "repo")
        (self.tmp / "claude-home").mkdir()
        if IS_WINDOWS:
            # Windows write-probes the private temp dir only when it already exists and is private
            # (a missing or non-private one is not_probed/repairable; see WindowsNonMutatingPreflightTests).
            # Provide one so the cross-platform temp assertions exercise the write probe.
            (Path(os.environ["LOCALAPPDATA"]) / "roundtable" / "tmp").mkdir(parents=True, exist_ok=True)
            private = mock.patch.object(preflight, "private_dir_problem", return_value=None)
            private.start()
            self.addCleanup(private.stop)

    def test_happy_path_reports_confirmed_and_advisory_without_running_programs(self) -> None:
        before = set(os.listdir(self.state_dir))
        with _NoProgramRuns():
            res = preflight.verify_host_access(str(self.repo), ["claude"])
        self.assertEqual(res["participants"], ["claude"])
        for check in ("repo", "git", "state", "temp", "network"):
            self.assertTrue(_by(res, check), check)
        self.assertTrue(all(c["actor"] == "host" for c in res["checks"]))
        self.assertEqual(_by(res, "git")[0]["status"], "ok")
        state = _by(res, "state")[0]
        self.assertEqual((state["status"], state["confidence"]), ("ok", "confirmed"))
        self.assertEqual(_by(res, "temp")[0]["status"], "ok")
        exe = _by(res, "executable", "claude")[0]
        self.assertEqual(exe["status"], "ok")
        home = _by(res, "cli_home", "claude")[0]
        self.assertEqual((home["status"], home["confidence"]), ("ok", "advisory"))
        self.assertEqual(Path(home["path"]), self.tmp / "claude-home")
        # Writes into the worktree are never probed, only reported as advisory.
        repo_write = [c for c in _by(res, "repo") if c["operation"].startswith("write")]
        self.assertEqual(repo_write[0]["confidence"], "advisory")
        # Disposable writes leave nothing behind in the dedicated state directory.
        self.assertEqual(set(os.listdir(self.state_dir)), before)
        self.assertTrue(any("reachability" in u for u in res["unverified"]))
        if _by(res, "network")[0]["status"] == "ok":
            self.assertTrue(res["ok"], res)

    def test_socket_eperm_is_confirmed_denial(self) -> None:
        denied = PermissionError(errno.EPERM, "Operation not permitted")
        with mock.patch.object(preflight.socket, "socket", side_effect=denied):
            res = preflight.verify_host_access(str(self.repo), ["claude"])
        net = _by(res, "network")[0]
        self.assertEqual((net["status"], net["confidence"], net["errno"]), ("denied", "confirmed", "EPERM"))
        self.assertFalse(res["ok"])

    def test_socket_family_unsupported_is_not_a_failure(self) -> None:
        unsupported = OSError(errno.EAFNOSUPPORT, "Address family not supported")
        with mock.patch.object(preflight.socket, "socket", side_effect=unsupported):
            checks = preflight.check_socket_creation()
        self.assertEqual(checks[0]["status"], "unsupported")
        # Windows names this Winsock code WSAEAFNOSUPPORT (errno.EAFNOSUPPORT == 10047 there).
        self.assertEqual(checks[0]["errno"], errno.errorcode[errno.EAFNOSUPPORT])

    @unittest.skipUnless(hasattr(errno, "WSAEACCES"), "Winsock error codes exist only on Windows")
    def test_windows_winsock_access_denied_is_confirmed_denial(self) -> None:
        # A Winsock denial (firewall / AppContainer) is a plain OSError with errno 10013, not a
        # PermissionError with EACCES (13); it must still count as a permission denial.
        denied = OSError(errno.WSAEACCES, "An attempt was made to access a socket in a way "
                                          "forbidden by its access permissions")
        self.assertNotIsInstance(denied, PermissionError)
        with mock.patch.object(preflight.socket, "socket", side_effect=denied):
            checks = preflight.check_socket_creation()
        self.assertTrue(checks)
        for c in checks:
            self.assertEqual((c["status"], c["confidence"], c["errno"]), ("denied", "confirmed", "WSAEACCES"))

    def test_socket_success_does_not_claim_reachability(self) -> None:
        sock = mock.Mock()
        with mock.patch.object(preflight.socket, "socket", return_value=sock):
            checks = preflight.check_socket_creation()
        sock.connect.assert_not_called()
        self.assertEqual(sock.close.call_count, len(checks))
        self.assertTrue(all(c["status"] == "ok" for c in checks))
        self.assertIn("not verified", checks[0]["detail"])

    def test_socket_mixed_family_denial_is_advisory_only(self) -> None:
        def fake_socket(family, _type):
            if family == preflight.socket.AF_INET:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            return mock.Mock()

        if getattr(preflight.socket, "AF_INET6", None) is None:
            self.skipTest("no AF_INET6 constant")
        with mock.patch.object(preflight.socket, "socket", side_effect=fake_socket):
            checks = preflight.check_socket_creation()
        by_label = {c["operation"]: c for c in checks}
        v4 = by_label["create TCP socket (AF_INET)"]
        v6 = by_label["create TCP socket (AF_INET6)"]
        self.assertEqual((v4["status"], v4["confidence"], v4["errno"]), ("denied", "advisory", "EPERM"))
        self.assertEqual(v6["status"], "ok")
        res_failures = [c for c in checks if c["confidence"] == "confirmed" and c["status"] != "ok"]
        self.assertEqual(res_failures, [])

    def test_socket_permission_plus_resource_error_is_not_confirmed_denial(self) -> None:
        if getattr(preflight.socket, "AF_INET6", None) is None:
            self.skipTest("no AF_INET6 constant")

        def fake_socket(family, _type):
            if family == preflight.socket.AF_INET:
                raise PermissionError(errno.EPERM, "Operation not permitted")
            raise OSError(errno.EMFILE, "Too many open files")

        with mock.patch.object(preflight.socket, "socket", side_effect=fake_socket):
            checks = preflight.check_socket_creation()
        by_label = {c["operation"]: c for c in checks}
        v4 = by_label["create TCP socket (AF_INET)"]
        v6 = by_label["create TCP socket (AF_INET6)"]
        self.assertEqual((v4["status"], v4["confidence"], v4["errno"]), ("denied", "advisory", "EPERM"))
        self.assertEqual((v6["status"], v6["errno"]), ("error", "EMFILE"))
        self.assertFalse(any(c["status"] == "denied" and c["confidence"] == "confirmed" for c in checks))

    def test_socket_all_families_denied_is_confirmed(self) -> None:
        denied = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(preflight.socket, "socket", side_effect=denied):
            checks = preflight.check_socket_creation()
        self.assertTrue(checks)
        self.assertTrue(all((c["status"], c["confidence"]) == ("denied", "confirmed") for c in checks))
        self.assertTrue(all(c["errno"] == "EACCES" for c in checks))

    def test_state_and_temp_write_denials_are_classified(self) -> None:
        denied = PermissionError(errno.EACCES, "Permission denied")
        with mock.patch.object(preflight, "_disposable_write", side_effect=denied):
            res = preflight.verify_host_access(str(self.repo), ["claude"])
        for check in ("state", "temp"):
            entry = _by(res, check)[0]
            self.assertEqual((entry["status"], entry["confidence"], entry["errno"]), ("denied", "confirmed", "EACCES"))
            self.assertEqual(entry["error"], "Permission denied")
        self.assertFalse(res["ok"])

    def test_missing_state_dir_is_not_written_and_reported_advisory(self) -> None:
        missing = self.tmp / "absent-parent" / "state"
        os.environ["ROUNDTABLE_STATE_DIR"] = str(missing)
        with mock.patch.object(preflight, "_disposable_write", wraps=preflight._disposable_write) as write:
            checks = preflight.check_state_access(self.repo)
        self.assertEqual(checks[0]["confidence"], "advisory")
        self.assertEqual(Path(checks[0]["path"]), self.tmp)
        self.assertNotIn(str(self.tmp), [c.args[0] for c in write.call_args_list if c.args])
        self.assertFalse(missing.exists())

    @unittest.skipIf(IS_WINDOWS, "Windows path is covered in WindowsNonMutatingPreflightTests")
    def test_state_validation_and_write_use_the_captured_path(self) -> None:
        # Flip the effective storage config inside the first validation call: the second
        # (repairability) validation and the write probe must still use the captured root.
        from roundtable_rt import config as rt_config

        other = self.tmp / "other-state"
        other.mkdir(mode=0o700)
        real_validate = rt_config.validate_state_root
        seen: list[Path] = []

        def validate_then_flip(state_root, *args, **kwargs):
            seen.append(Path(state_root))
            os.environ["ROUNDTABLE_STATE_DIR"] = str(other)
            return real_validate(state_root, *args, **kwargs)

        with mock.patch("roundtable_rt.config.validate_state_root", side_effect=validate_then_flip), \
                mock.patch("roundtable_rt.config.validate_configured_state_root",
                           side_effect=AssertionError("must not re-read the configured state root")), \
                mock.patch.object(preflight, "_disposable_write", wraps=preflight._disposable_write) as write:
            checks = preflight.check_state_access(self.repo)
        self.assertTrue(seen)
        self.assertTrue(all(p == self.state_dir for p in seen), seen)
        self.assertEqual(checks[0]["status"], "ok", checks)
        write.assert_called_once_with(str(self.state_dir))

    def test_missing_cli_home_is_advisory(self) -> None:
        (self.tmp / "claude-home").rmdir()
        res = preflight.verify_host_access(str(self.repo), ["claude"])
        home = _by(res, "cli_home", "claude")[0]
        self.assertEqual((home["status"], home["confidence"]), ("missing", "advisory"))

    def test_explicit_participant_without_binary_fails(self) -> None:
        os.environ["ROUNDTABLE_CLAUDE_BIN"] = str(self.tmp / "nowhere" / "claude")
        res = preflight.verify_host_access(str(self.repo), ["claude"])
        exe = _by(res, "executable", "claude")[0]
        self.assertEqual((exe["status"], exe["confidence"]), ("missing", "confirmed"))
        self.assertFalse(res["ok"])

    def test_plain_folder_skips_git(self) -> None:
        plain = self.tmp / "plain"
        plain.mkdir()
        checks, work_root = preflight.check_repo_access(plain)
        git = [c for c in checks if c["check"] == "git"][0]
        self.assertEqual(git["status"], "not_applicable")
        self.assertEqual(work_root, plain)

    def test_missing_repo_is_confirmed_failure(self) -> None:
        checks, _ = preflight.check_repo_access(self.tmp / "no-such-repo")
        self.assertEqual((checks[0]["status"], checks[0]["errno"]), ("missing", "ENOENT"))

    def test_git_failure_under_boundary_is_not_a_plain_folder(self) -> None:
        cases = (
            (b"fatal: detected dubious ownership in repository at '/x'\n", "error", "dubious ownership"),
            (b"fatal: cannot open '.git/HEAD': Permission denied\n", "denied", "Permission denied"),
        )
        for stderr, status, needle in cases:
            with self.subTest(status=status):
                proc = mock.Mock(returncode=128, stdout=b"", stderr=stderr)
                with mock.patch.object(preflight, "_git_rev_parse", return_value=proc):
                    res = preflight.verify_host_access(str(self.repo), ["claude"])
                git = _by(res, "git")[0]
                self.assertEqual((git["status"], git["confidence"]), (status, "confirmed"))
                self.assertIn(needle, git["detail"])
                self.assertFalse(res["ok"])

    def test_git_failure_without_boundary_is_not_applicable(self) -> None:
        plain = self.tmp / "plain2"
        plain.mkdir()
        proc = mock.Mock(returncode=128, stdout=b"", stderr=b"fatal: not a git repository\n")
        with mock.patch.object(preflight, "_git_rev_parse", return_value=proc), \
                mock.patch.object(preflight, "_git_boundary_exists", return_value=False):
            checks, _ = preflight.check_repo_access(plain)
        self.assertEqual(_by({"checks": checks}, "git")[0]["status"], "not_applicable")

    def test_subfolder_start_uses_git_top_level_and_literal_relative_home(self) -> None:
        sub = self.repo / "pkg" / "sub"
        sub.mkdir(parents=True)
        os.environ["CLAUDE_CONFIG_DIR"] = "rel-claude"
        (self.repo / "rel-claude").mkdir()
        res = preflight.verify_host_access(str(sub), ["claude"])
        self.assertEqual(Path(res["work_root"]).resolve(), self.repo.resolve())
        home = _by(res, "cli_home", "claude")[0]
        self.assertEqual(Path(home["path"]).resolve(), (self.repo / "rel-claude").resolve())
        self.assertEqual(home["status"], "ok")

    def test_tilde_in_cli_home_value_is_not_expanded(self) -> None:
        os.environ["CLAUDE_CONFIG_DIR"] = "~/claude-cfg"
        (self.fake_home / "claude-cfg").mkdir()
        res = preflight.verify_host_access(str(self.repo), ["claude"])
        home = _by(res, "cli_home", "claude")[0]
        self.assertNotEqual(Path(home["path"]), self.fake_home / "claude-cfg")
        self.assertTrue(home["path"].endswith(os.path.join("~", "claude-cfg")))
        self.assertEqual(home["status"], "missing")
        self.assertIn("without ~ expansion", home["detail"])

    def test_agy_checks_estimated_cache_path_not_home(self) -> None:
        res = preflight.verify_host_access(str(self.repo), ["agy"])
        home = _by(res, "cli_home", "agy")[0]
        self.assertEqual(Path(home["path"]), self.fake_home / ".gemini" / "antigravity-cli")
        self.assertEqual((home["status"], home["confidence"]), ("missing", "advisory"))
        self.assertIn("estimated", home["detail"])

    @unittest.skipIf(IS_WINDOWS or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root only")
    def test_agy_cache_inaccessible_while_home_accessible(self) -> None:
        cache = self.fake_home / ".gemini" / "antigravity-cli"
        cache.mkdir(parents=True)
        cache.chmod(0o000)
        try:
            res = preflight.verify_host_access(str(self.repo), ["agy"])
        finally:
            cache.chmod(0o700)
        home = _by(res, "cli_home", "agy")[0]
        self.assertEqual(Path(home["path"]), cache)
        self.assertEqual(home["status"], "denied")

    @unittest.skipIf(IS_WINDOWS or (hasattr(os, "geteuid") and os.geteuid() == 0), "POSIX non-root only")
    def test_agy_estimated_path_parent_denied_stays_advisory(self) -> None:
        parent = self.fake_home / ".gemini"
        (parent / "antigravity-cli").mkdir(parents=True)
        parent.chmod(0o000)  # stat() of the cache now fails with EACCES
        try:
            with mock.patch.object(preflight.socket, "socket", return_value=mock.Mock()):
                res = preflight.verify_host_access(str(self.repo), ["agy"])
        finally:
            parent.chmod(0o700)
        home = _by(res, "cli_home", "agy")[0]
        self.assertEqual((home["status"], home["confidence"], home["errno"]), ("denied", "advisory", "EACCES"))
        self.assertIsNotNone(home["error"])
        confirmed = [c for c in res["checks"] if c["confidence"] == "confirmed" and c["status"] != "ok"
                     and c["status"] not in ("not_applicable", "unsupported")]
        self.assertEqual(confirmed, [])
        self.assertTrue(res["ok"], res)

    def test_agy_estimated_path_not_a_directory_stays_advisory(self) -> None:
        cache = self.fake_home / ".gemini" / "antigravity-cli"
        cache.parent.mkdir(parents=True)
        cache.write_text("", encoding="utf-8")
        home = preflight.check_participant("agy", self.repo, explicit=True)[-1]
        self.assertEqual((home["check"], home["status"], home["confidence"]), ("cli_home", "error", "advisory"))


class WindowsNonMutatingPreflightTests(HermeticUnitTestCase):
    """Windows branches must never create Roundtable directories or repair DACLs."""

    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "repo")  # Before the guards: setup may lock.
        self.local = self.tmp / "localappdata"
        os.environ["LOCALAPPDATA"] = str(self.local)
        self._guards = [
            mock.patch.object(preflight, "IS_WINDOWS", True),
            mock.patch("roundtable_rt.platform_compat.harden_private_dir",
                       side_effect=AssertionError("preflight must not change permissions")),
            mock.patch("roundtable_rt.platform_compat.private_temp_dir",
                       side_effect=AssertionError("preflight must not call private_temp_dir")),
            mock.patch("roundtable_rt.platform_compat.windows_lock_dir",
                       side_effect=AssertionError("preflight must not create the lock directory")),
        ]
        for guard in self._guards:
            guard.start()

    def tearDown(self) -> None:
        for guard in self._guards:
            guard.stop()
        super().tearDown()

    def test_missing_temp_dir_is_not_created(self) -> None:
        checks = preflight.check_temp_access()
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("not_probed", "advisory"))
        self.assertFalse((self.local / "roundtable").exists())

    def test_non_private_temp_dir_is_reported_not_repaired(self) -> None:
        tmp_dir = self.local / "roundtable" / "tmp"
        tmp_dir.mkdir(parents=True)
        with mock.patch.object(preflight, "private_dir_problem", return_value="inherits permissions"), \
                mock.patch.object(preflight, "_disposable_write",
                                  side_effect=AssertionError("must not write into a non-private dir")):
            checks = preflight.check_temp_access()
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("repairable", "advisory"))

    def test_private_temp_dir_gets_disposable_write(self) -> None:
        tmp_dir = self.local / "roundtable" / "tmp"
        tmp_dir.mkdir(parents=True)
        with mock.patch.object(preflight, "private_dir_problem", return_value=None):
            checks = preflight.check_temp_access()
        self.assertEqual(checks[0]["status"], "ok")
        self.assertEqual(os.listdir(tmp_dir), [])

    def _assert_repo_local_not_validated(self) -> None:
        # Even with the locks directory present (and any lock file existing or vanishing), the
        # repository-state validator, which opens its lock with O_CREAT, must never run.
        locks = self.local / "roundtable" / "locks"
        locks.mkdir(parents=True, exist_ok=True)
        before = sorted(os.listdir(locks))
        no_validate = AssertionError("repository-local validation would open a lock file with O_CREAT")
        with mock.patch("roundtable_rt.config.validate_configured_state_root", side_effect=no_validate), \
                mock.patch("roundtable_rt.config.directory_lock", side_effect=no_validate), \
                mock.patch.object(preflight, "_disposable_write", side_effect=no_validate):
            checks = preflight.check_state_access(self.repo)
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("not_probed", "advisory"))
        self.assertEqual(sorted(os.listdir(locks)), before)
        self.assertFalse((self.repo / ".roundtable-tmp").exists())

    def test_default_repo_local_state_is_not_validated(self) -> None:
        os.environ.pop("ROUNDTABLE_STATE_DIR", None)
        self._assert_repo_local_not_validated()

    def test_explicit_repo_local_state_is_not_validated(self) -> None:
        os.environ["ROUNDTABLE_STATE_DIR"] = str(self.repo / ".roundtable-tmp")
        self._assert_repo_local_not_validated()

    @unittest.skipIf(IS_WINDOWS, "symlink creation needs privileges on Windows")
    def test_link_resolving_to_repo_local_state_is_not_validated(self) -> None:
        target = self.repo / ".roundtable-tmp"
        target.mkdir()
        link = self.tmp / "state-link"
        link.symlink_to(target, target_is_directory=True)
        os.environ["ROUNDTABLE_STATE_DIR"] = str(link)
        locks = self.local / "roundtable" / "locks"
        locks.mkdir(parents=True)
        with mock.patch("roundtable_rt.config.validate_configured_state_root",
                        side_effect=AssertionError("must not validate a potentially repo-local root")):
            checks = preflight.check_state_access(self.repo)
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("not_probed", "advisory"))
        self.assertEqual(os.listdir(locks), [])

    def test_external_state_is_validated_and_write_probed_without_locks(self) -> None:
        no_lock = AssertionError("external state validation must not take a directory lock")
        before = sorted(os.listdir(self.state_dir))
        with mock.patch("roundtable_rt.config.directory_lock", side_effect=no_lock), \
                mock.patch.object(preflight, "_disposable_write", wraps=preflight._disposable_write) as write:
            checks = preflight.check_state_access(self.repo)
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("ok", "confirmed"), checks)
        self.assertEqual(checks[0]["operation"], "create+delete temporary file")
        write.assert_called_once_with(str(self.state_dir))
        self.assertEqual(sorted(os.listdir(self.state_dir)), before)
        self.assertFalse((self.local / "roundtable").exists())

    def test_config_change_after_classification_cannot_reach_repo_lock(self) -> None:
        # Classification sees the external root; the effective storage config then flips to the
        # repository-local path. Validation and the write probe must keep using the captured path.
        repo_local = self.repo / ".roundtable-tmp"
        real_classify = preflight._may_be_repo_local_state

        def classify_then_flip(state_root):
            result = real_classify(state_root)
            os.environ["ROUNDTABLE_STATE_DIR"] = str(repo_local)
            return result

        no_lock = AssertionError("validation re-read config and reached the repository lock")
        with mock.patch.object(preflight, "_may_be_repo_local_state", side_effect=classify_then_flip), \
                mock.patch("roundtable_rt.config.directory_lock", side_effect=no_lock), \
                mock.patch("roundtable_rt.config.validate_configured_state_root", side_effect=no_lock), \
                mock.patch("roundtable_rt.config.validate_state_root", side_effect=no_lock), \
                mock.patch.object(preflight, "_disposable_write", wraps=preflight._disposable_write) as write:
            checks = preflight.check_state_access(self.repo)
        self.assertEqual(os.environ["ROUNDTABLE_STATE_DIR"], str(repo_local))  # the flip happened
        self.assertEqual((checks[0]["status"], checks[0]["confidence"]), ("ok", "confirmed"), checks)
        self.assertEqual(Path(checks[0]["path"]), self.state_dir)
        write.assert_called_once_with(str(self.state_dir))
        self.assertFalse(repo_local.exists())
        self.assertFalse((self.local / "roundtable").exists())

    def test_windows_external_root_inside_repo_is_rejected_without_lock(self) -> None:
        inside = self.repo / "custom-state"
        inside.mkdir()
        os.environ["ROUNDTABLE_STATE_DIR"] = str(inside)
        with mock.patch("roundtable_rt.config.directory_lock",
                        side_effect=AssertionError("must not lock")), \
                mock.patch.object(preflight, "_disposable_write",
                                  side_effect=AssertionError("must not write into a rejected root")):
            checks = preflight.check_state_access(self.repo)
        self.assertEqual(checks[0]["status"], "error")
        self.assertIn("STATE_DIR_INSIDE_REPO", checks[0]["error"])

    def test_external_state_write_denial_is_confirmed(self) -> None:
        denied = PermissionError(errno.EACCES, "Access is denied")
        with mock.patch("roundtable_rt.config.directory_lock",
                        side_effect=AssertionError("external state validation must not take a directory lock")), \
                mock.patch.object(preflight, "_disposable_write", side_effect=denied):
            checks = preflight.check_state_access(self.repo)
        self.assertEqual((checks[0]["status"], checks[0]["confidence"], checks[0]["errno"]),
                         ("denied", "confirmed", "EACCES"))
        self.assertEqual(Path(checks[0]["path"]), self.state_dir)


class HostAccessCliTests(HermeticUnitTestCase):
    def setUp(self) -> None:
        super().setUp()
        self.repo = init_hermetic_git_repo(self.tmp / "repo")
        (self.tmp / "claude-home").mkdir()

    def test_unknown_participant_rejected(self) -> None:
        with self.assertRaises(ValueError):
            preflight.verify_host_access(str(self.repo), ["nobody"])

    def test_cli_verify_host_access_json_and_flag_validation(self) -> None:
        out = io.StringIO()
        with mock.patch.object(preflight.socket, "socket", return_value=mock.Mock()), redirect_stdout(out):
            code = cli_main(["verify", "--host-access", "--repo", str(self.repo), "--participants", "claude", "--json"])
        payload = json.loads(out.getvalue())
        self.assertEqual(code, 0 if payload["ok"] else 1)
        self.assertIn("checks", payload)
        self.assertNotIn("manifest", payload)  # --self output is not mixed in without --self

        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli_main(["verify", "--participants", "claude", "--json"]), 1)
        self.assertIn("--participants requires --host-access", err.getvalue())

    def test_cli_verify_host_access_is_host_only(self) -> None:
        os.environ["ROUNDTABLE_SUBCLI"] = "1"
        err = io.StringIO()
        with redirect_stderr(err):
            self.assertEqual(cli_main(["verify", "--host-access", "--repo", str(self.repo)]), 1)
        self.assertIn("HOST_ONLY", err.getvalue())


class TimeoutDiagnosticsTests(HermeticUnitTestCase):
    def test_sanitize_redacts_before_truncating_and_strips_controls(self) -> None:
        text = "x" * 5000 + f" token={FAKE_SECRET}\x1b[31m bad\x07\n"
        clean = sanitize_diagnostic_text(text)
        self.assertLessEqual(len(clean), MAX_TIMEOUT_STDERR_CHARS)
        self.assertNotIn(FAKE_SECRET, clean)
        self.assertNotIn("sk-ABCDEF", clean)
        self.assertNotIn("\x1b", clean)
        self.assertNotIn("\x07", clean)
        self.assertIn("[REDACTED_SECRET]", clean)

    def test_unterminated_private_key_block_is_removed(self) -> None:
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7" * 3
        complete = f"a\n-----BEGIN PRIVATE KEY-----\n{body}\n-----END PRIVATE KEY-----\nb"
        cut = f"err: socket EPERM\n-----BEGIN RSA PRIVATE KEY-----\n{body}\nMORE"
        for text in (complete, cut, complete + "\n" + cut):
            with self.subTest(text=text[:40]):
                for clean in (sanitize_diagnostic_text(text), redact_captured_text(text)):
                    self.assertNotIn("MIIEvQIBADAN", clean)
                    self.assertIn("[REDACTED_PRIVATE_KEY]", clean)
        self.assertIn("socket EPERM", sanitize_diagnostic_text(cut))

    def test_timeout_interrupted_key_block_is_not_logged(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "runner-key")
        body = "MIIEvQIBADANBgkqhkiG9w0BAQEFAASCBKcwggSjAgEAAoIBAQC7"
        script = make_executable_script(
            self.tmp / "bin-key-timeout.sh",
            "#!/usr/bin/env bash\n"
            "cat >/dev/null\n"
            f"printf 'boom\\n-----BEGIN PRIVATE KEY-----\\n{body}\\n' >&2\n"
            "sleep 5\n",
            windows_python=(
                "import sys, time\n"
                "sys.stdin.read()\n"
                f"sys.stderr.write('boom\\n-----BEGIN PRIVATE KEY-----\\n{body}\\n'); sys.stderr.flush()\n"
                "time.sleep(5)\n"
            ),
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(script)
        res = run_sub_cli("codex", str(repo), "read-only", "hi", timeout_seconds=1)
        self.assertEqual(res["error_type"], "TIMEOUT")
        self.assertIn("boom", res["stderr_redacted"])
        self.assertNotIn(body, json.dumps(res))
        self.assertIn("[REDACTED_PRIVATE_KEY]", res["stderr_redacted"])

    def test_byte_capped_key_block_is_not_logged(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "runner-cap")
        body = "QUJDREVGR0hJSktMTU5PUFFSU1RVVldYWVo" * 8
        script = make_executable_script(
            self.tmp / "bin-key-cap.sh",
            "#!/usr/bin/env bash\n"
            "cat >/dev/null\n"
            f"printf -- '-----BEGIN PRIVATE KEY-----\\n{body}\\n-----END PRIVATE KEY-----\\n' >&2\n"
            "exit 3\n",
            windows_python=(
                "import sys\n"
                "sys.stdin.read()\n"
                f"sys.stderr.write('-----BEGIN PRIVATE KEY-----\\n{body}\\n-----END PRIVATE KEY-----\\n')\n"
                "sys.exit(3)\n"
            ),
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(script)
        # The cap keeps the BEGIN marker and part of the body but drops the END marker.
        with mock.patch("roundtable_rt.cli_runner.MAX_STDERR_BYTES", 96):
            res = run_sub_cli("codex", str(repo), "read-only", "hi", timeout_seconds=10)
        self.assertFalse(res["ok"])
        self.assertNotIn(body[:40], json.dumps(res))
        self.assertIn("[REDACTED_PRIVATE_KEY]", res["stderr_redacted"])

    def test_timeout_hint_classification(self) -> None:
        self.assertEqual(classify_timeout_hint("socket: Operation not permitted"), "PERMISSION_DENIED")
        self.assertEqual(
            classify_timeout_hint("OSError: [WinError 10013] An attempt was made to access a socket "
                                  "in a way forbidden by its access permissions"),
            "PERMISSION_DENIED",
        )
        self.assertEqual(classify_timeout_hint("connect WSAEACCES 127.0.0.1:443"), "PERMISSION_DENIED")
        self.assertEqual(classify_timeout_hint("getaddrinfo ENOTFOUND api.example"), "NETWORK_ERROR")
        self.assertEqual(classify_timeout_hint("Error: not logged in"), "AUTH_EXPIRED")
        self.assertEqual(classify_timeout_hint("HTTP 429 Too Many Requests"), "QUOTA_EXCEEDED")
        self.assertIsNone(classify_timeout_hint("still thinking..."))
        self.assertIsNone(classify_timeout_hint(""))

    def test_run_sub_cli_timeout_keeps_redacted_stderr_only(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "runner-repo")
        script = make_executable_script(
            self.tmp / "bin-timeout-stderr.sh",
            "#!/usr/bin/env bash\n"
            "cat >/dev/null\n"
            "printf 'PARTIAL_STDOUT_MARKER\\n'\n"
            f"printf 'socket: Operation not permitted key={FAKE_SECRET} \\033[31m\\n' >&2\n"
            "sleep 5\n",
            windows_python=(
                "import sys, time\n"
                "sys.stdin.read()\n"
                "sys.stdout.write('PARTIAL_STDOUT_MARKER\\n'); sys.stdout.flush()\n"
                f"sys.stderr.write('socket: Operation not permitted key={FAKE_SECRET} \\x1b[31m\\n'); sys.stderr.flush()\n"
                "time.sleep(5)\n"
            ),
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(script)
        res = run_sub_cli("codex", str(repo), "read-only", "hi", timeout_seconds=1)
        self.assertFalse(res["ok"])
        self.assertTrue(res["spawned"])
        self.assertEqual(res["error_type"], "TIMEOUT")
        self.assertEqual(res["returncode"], -1)
        self.assertIsNone(res["speech_act"])
        self.assertIsNone(res["usage"])
        self.assertIn("Operation not permitted", res["stderr_redacted"])
        self.assertNotIn(FAKE_SECRET, res["stderr_redacted"])
        self.assertNotIn("\x1b", res["stderr_redacted"])
        self.assertNotIn("PARTIAL_STDOUT_MARKER", json.dumps(res))
        self.assertEqual(res["timeout_hint"], "PERMISSION_DENIED")
        self.assertIn("PERMISSION_DENIED", res["error_message"])
        self.assertLessEqual(len(res["stderr_redacted"]), MAX_TIMEOUT_STDERR_CHARS)

    def test_run_sub_cli_timeout_with_silent_child_has_no_hint(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "runner-repo2")
        script = make_executable_script(
            self.tmp / "bin-silent.sh",
            "#!/usr/bin/env bash\ncat >/dev/null\nsleep 5\n",
            windows_python="import sys, time\nsys.stdin.read()\ntime.sleep(5)\n",
        )
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(script)
        res = run_sub_cli("codex", str(repo), "read-only", "hi", timeout_seconds=1)
        self.assertEqual(res["error_type"], "TIMEOUT")
        self.assertEqual(res["stderr_redacted"], "")
        self.assertIsNone(res["timeout_hint"])


if __name__ == "__main__":
    unittest.main()
