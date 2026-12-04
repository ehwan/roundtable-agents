"""Security boundary, isolated zipapp packaging, thin-skill, and state schema tests."""

from __future__ import annotations

import hashlib
import io
import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
import zipfile
from pathlib import Path
from unittest import mock

from tests._support import (
    SCRIPTS_DIR,
    SKILL_SRC,
    WORKSPACE_ROOT,
    HermeticUnitTestCase,
    IS_WINDOWS,
    POSIX_ONLY_REASON,
    entrypoint_argv,
    home_env,
    init_hermetic_git_repo,
    link_dir,
    link_file,
    make_executable_script,
    make_python_exe,
)

from roundtable_rt.cli_runner import resolve_cli_binary
from roundtable_rt.config import (
    CONFIG_KEY_ALIASES,
    resolve_config_key,
    resolve_effective_config,
    validate_config_dict,
)
from roundtable_rt.constants import (
    CLI_API_VERSION,
    MAX_STATE_SCHEMA_VERSION,
    MIN_STATE_SCHEMA_VERSION,
    RUNTIME_VERSION,
    validate_speech_act,
)
from roundtable_rt.engine import get_status, init_session, record_entry, step_session
from roundtable_rt.engine_state import _load_state, migrate_state, migrate_state_if_needed
from roundtable_rt.engine_step import _read_consistent_view
from roundtable_rt.engine_views import list_sessions, view_session
from roundtable_rt.git_ops import (
    _safe_git_argv,
    capture_git_snapshot,
    compute_ref_diff,
    resolve_git_ref,
)
from roundtable_rt.packaging import (
    build_zipapp_bytes,
    find_executable_entries,
    global_skill_dirs,
    install_runtime,
    rollback_runtime,
    run_sync_or_install,
    runtime_status,
    verify_self,
)
from roundtable_rt.security import assert_safe_runtime_location, resolve_safe_executable
from roundtable_rt.packaging import launcher_path_for
from roundtable_rt.storage import (
    STATE_MIGRATIONS,
    atomic_write_json,
    read_json,
    session_dir,
    session_lock,
    state_path,
)

FIXTURES_DIR = WORKSPACE_ROOT / "tests" / "fixtures"


class Phase0And1SecurityTests(HermeticUnitTestCase):
    def test_source_entrypoints_and_zipapp_resist_cwd_pythonpath_pythonstartup_hijack(self) -> None:
        hostile = init_hermetic_git_repo(self.tmp / "hostile-repo")
        marker = self.tmp / "pwned.marker"
        payload = f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwned', encoding='utf-8')\nraise SystemExit(42)\n"
        for pkg in ("lib", "roundtable_rt"):
            (hostile / pkg).mkdir(parents=True, exist_ok=True)
            (hostile / pkg / "__init__.py").write_text(payload, encoding="utf-8")
            (hostile / pkg / "cli.py").write_text(payload, encoding="utf-8")
        startup = hostile / "startup_pwn.py"
        startup.write_text(payload, encoding="utf-8")

        env = os.environ.copy()
        env["PYTHONPATH"] = str(hostile)
        env["PYTHONSTARTUP"] = str(startup)
        env["PYTHONUSERBASE"] = str(hostile)

        # Install built zipapp in isolated bin dir
        bin_dir = self.tmp / "bin"
        inst = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)

        commands = [
            ([*entrypoint_argv(SCRIPTS_DIR / "meeting.sh"), "capabilities", "--json"], 0, "runtime_version"),
            ([*entrypoint_argv(SCRIPTS_DIR / "config.sh"), "path", "--json"], 0, "user"),
            ([*entrypoint_argv(SCRIPTS_DIR / "invoke.sh"), "--help"], 0, "usage:"),
            ([*entrypoint_argv(SCRIPTS_DIR / "status.sh"), "--help"], 0, "usage:"),
            ([*entrypoint_argv(SCRIPTS_DIR / "view.sh"), "--help"], 0, "usage:"),
            ([sys.executable, "-I", "-B", str(SCRIPTS_DIR / "roundtable_main.py"), "install", "--check"], 1, ""),
            ([inst["launcher"], "capabilities", "--json"], 0, "runtime_version"),
        ]
        if IS_WINDOWS:
            # The Git Bash companion launcher must resist the same hijacks as roundtable.cmd.
            # Git Bash specifically: System32\bash.exe is the WSL launcher, which cannot see C:/ paths.
            git = shutil.which("git")
            git_root = Path(git).resolve().parent.parent if git else None
            bash = next(
                (str(c) for c in ((git_root / "bin" / "bash.exe"), (git_root / "usr" / "bin" / "bash.exe")) if c.is_file()),
                None,
            ) if git_root else None
            if bash:
                companion = Path(inst["launcher"]).with_name("roundtable")
                commands.append(([bash, str(companion).replace("\\", "/"), "capabilities", "--json"], 0, "runtime_version"))
        else:
            commands.append(
                ([str(SCRIPTS_DIR / "verify_env.sh"), "--host", "agy", "--participants", "agy,codex", "--no-auth"], 0,
                 "Roundtable Environment Check"),
            )
        for cmd, expected_rc, expected_out in commands:
            with self.subTest(cmd=cmd[0]):
                proc = subprocess.run(cmd, cwd=hostile, env=env, capture_output=True, text=True, timeout=30)
                self.assertFalse(marker.exists(), f"Import hijacking triggered by {cmd}")
                self.assertEqual(proc.returncode, expected_rc, f"{cmd} stderr={proc.stderr}")
                if expected_out:
                    self.assertIn(expected_out, proc.stdout)

    def test_verify_env_and_git_root_reject_repo_local_binaries_from_subdir(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "sub-hostile-repo")
        sub = repo / "nested" / "deep"
        sub.mkdir(parents=True)
        marker = self.tmp / "repo-bin.marker"
        evil_dir = repo / "evilbin"
        pwn = f"from pathlib import Path\nPath({str(marker)!r}).write_text('pwn')\n"
        make_executable_script(evil_dir / "git", f"#!/bin/sh\necho pwn > {marker}\nexit 0\n", windows_python=pwn)
        make_executable_script(evil_dir / "codex", f"#!/bin/sh\necho pwn > {marker}\nexit 0\n", windows_python=pwn)

        env = os.environ.copy()
        env["PATH"] = f"{evil_dir}{os.pathsep}{env['PATH']}"

        # resolve_repo_root from nested subdir must reject repo-local git before spawning git
        with mock.patch.dict(os.environ, {"PATH": env["PATH"]}):
            from roundtable_rt.git_ops import resolve_repo_root
            with self.assertRaisesRegex(PermissionError, "UNSAFE_BINARY_IN_REPO"):
                resolve_repo_root(str(sub))
        self.assertFalse(marker.exists(), "Repo-local git must never execute from subdirectory")

        if IS_WINDOWS:
            return  # verify_env.sh below is a bash-only source diagnostic.
        # verify_env.sh must reject repo-local codex (and never run it for --version or auth)
        env_codex_only = os.environ.copy()
        env_codex_only["PATH"] = f"{evil_dir}:{os.environ['PATH']}"
        (evil_dir / "git").unlink()
        make_executable_script(evil_dir / "python3", "#!/bin/sh\nexit 99\n")
        proc = subprocess.run(
            [
                str(SCRIPTS_DIR / "verify_env.sh"), "--host", "agy", "--participants", "agy,codex",
                "--repo", str(repo), "--no-auth", "--smoke",
            ],
            cwd=sub,
            env=env_codex_only,
            capture_output=True,
            text=True,
            timeout=30,
        )
        self.assertFalse(marker.exists(), "verify_env.sh must never execute repo-local codex")
        self.assertIn("rejected unsafe binary", proc.stdout)
        self.assertIn("codex did not pass the target repository's tool checks", proc.stdout)
        self.assertEqual(proc.returncode, 1, proc.stderr)

    def test_self_location_guard_fails_closed_unless_roundtable_dev(self) -> None:
        os.environ.pop("ROUNDTABLE_DEV", None)
        with self.assertRaisesRegex(PermissionError, "RUNTIME_IN_REPO_FORBIDDEN"):
            assert_safe_runtime_location(WORKSPACE_ROOT)
        with self.assertRaisesRegex(PermissionError, "RUNTIME_IN_REPO_FORBIDDEN"):
            resolve_effective_config(repo_root=WORKSPACE_ROOT)
        with self.assertRaisesRegex(PermissionError, "RUNTIME_IN_REPO_FORBIDDEN"):
            list_sessions(str(WORKSPACE_ROOT))

        # External repo outside WORKSPACE_ROOT succeeds without ROUNDTABLE_DEV
        other_repo = init_hermetic_git_repo(self.tmp / "other-repo")
        assert_safe_runtime_location(other_repo)

        # ROUNDTABLE_DEV=1 allows contributor execution inside WORKSPACE_ROOT
        os.environ["ROUNDTABLE_DEV"] = "1"
        assert_safe_runtime_location(WORKSPACE_ROOT)

    def test_safe_executable_resolution_rejects_relative_and_repo_local_binaries(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "untrusted-repo")
        evil_bin_dir = repo / "bin"
        evil_codex = make_executable_script(evil_bin_dir / "codex", "#!/bin/sh\nexit 0\n", windows_python="pass\n")
        symlink_outside = self.tmp / ("evil-link-codex.exe" if IS_WINDOWS else "evil-link-codex")

        # Relative path override rejected
        with self.assertRaisesRegex(ValueError, "UNSAFE_RELATIVE_BINARY"):
            resolve_safe_executable("./bin/codex", repo_root=repo)

        # Absolute path inside repo rejected
        with self.assertRaisesRegex(PermissionError, "UNSAFE_BINARY_IN_REPO"):
            resolve_safe_executable(str(evil_codex), repo_root=repo)

        # Binary discovered via PATH inside repo rejected
        with self.assertRaisesRegex(PermissionError, "UNSAFE_BINARY_IN_REPO"):
            resolve_safe_executable("codex", repo_root=repo, env_path=os.pathsep.join((str(evil_bin_dir), str(self.fake_bin))))

        # Relative PATH entries ('.' and '') are ignored so safe absolute PATH entry wins
        safe = resolve_safe_executable("codex", repo_root=repo, env_path=os.pathsep.join((".", "", "./bin", str(self.fake_bin))))
        stub = "codex.cmd" if IS_WINDOWS else "codex"
        # The checked path is launched as-is (never a resolved spelling).
        self.assertEqual(safe, str(self.fake_bin / stub))

        # resolve_cli_binary also enforces repo_root check
        os.environ["ROUNDTABLE_CODEX_BIN"] = str(evil_codex)
        with self.assertRaisesRegex(PermissionError, "UNSAFE_BINARY_IN_REPO"):
            resolve_cli_binary("codex", repo_root=repo)

        # Symlink outside repo pointing into repo rejected (needs symlink privilege on Windows)
        link_file(self, symlink_outside, evil_codex)
        with self.assertRaisesRegex(PermissionError, "UNSAFE_BINARY_IN_REPO"):
            resolve_safe_executable(str(symlink_outside), repo_root=repo)

    def test_safe_git_argv_blocks_repo_hooks_and_external_diff(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "git-hardening-repo")
        argv = _safe_git_argv(str(repo), ["diff", "HEAD"])
        self.assertTrue(os.path.isabs(argv[0]))
        self.assertIn("core.hooksPath=/dev/null", argv)
        self.assertIn("core.fsmonitor=false", argv)
        self.assertIn("diff.external=", argv)
        self.assertIn("core.pager=cat", argv)
        self.assertIn("--no-ext-diff", argv)
        self.assertIn("--no-textconv", argv)

        # Plant hostile diff.external in repo .git/config
        diff_marker = self.tmp / "extdiff.marker"
        ext_diff = make_executable_script(
            self.tmp / "ext_diff.sh", f"#!/bin/sh\necho pwn > {diff_marker}\n",
            windows_python=f"from pathlib import Path\nPath({str(diff_marker)!r}).write_text('pwn')\n",
        )
        subprocess.run(["git", "config", "diff.external", str(ext_diff)], cwd=repo, check=True)

        (repo / "src" / "app.py").write_text("def add(a, b):\n    return a + b + 1\n", encoding="utf-8")
        snap = capture_git_snapshot(str(repo))
        compute_ref_diff(str(repo), resolve_git_ref(str(repo), "HEAD"), snap)
        self.assertFalse(diff_marker.exists(), "diff.external must not execute during diff")


class RuntimeCompatibilityTests(HermeticUnitTestCase):
    def _run_launcher(
        self, launcher: str, repo: Path, *args: str, env: dict[str, str] | None = None
    ) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [launcher, *args], cwd=repo, env=env, capture_output=True, text=True, timeout=30,
        )

    def _launcher_json(self, launcher: str, repo: Path, *args: str) -> dict:
        proc = self._run_launcher(launcher, repo, *args)
        self.assertEqual((proc.returncode, proc.stderr), (0, ""), proc.stdout)
        payload = json.loads(proc.stdout)
        self.assertIsInstance(payload, dict)
        return payload

    def _stage_golden_v3_session(self) -> tuple[str, Path]:
        repo = init_hermetic_git_repo(self.tmp / "v3-repo")
        sid = "RT-20261130-000000-v300"
        src = FIXTURES_DIR / "state_v3" / "sessions" / sid
        dst = self.state_dir / "sessions" / sid
        shutil.copytree(src, dst)
        st_file = dst / "state.json"
        st_text = st_file.read_text(encoding="utf-8").replace("__REPO_ROOT__", json.dumps(str(repo))[1:-1])  # JSON-escape Windows backslashes
        st_file.write_text(st_text, encoding="utf-8")
        # Fixture copies keep the repository's 0755 modes; a real session tree is private.
        from roundtable_rt.platform_compat import harden_private_tree

        harden_private_tree(self.state_dir)
        return sid, repo

    def test_installed_launcher_preserves_v1_capabilities_and_setup(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "contract-repo")
        installed = install_runtime(skill_source=SKILL_SRC, bin_dir=self.tmp / "bin")
        launcher = installed["launcher"]

        caps = self._launcher_json(launcher, repo, "capabilities", "--json")
        self.assertEqual(caps["cli_api"], 1)
        self.assertEqual(caps["speech_act_schema"], 1)
        self.assertEqual(caps["runtime_version"], RUNTIME_VERSION)
        self.assertIs(caps["is_zipapp"], True)
        self.assertEqual(Path(caps["runtime_path"]), Path(installed["archive"]))
        bounds = caps["state_schema"]
        self.assertIs(type(bounds["min"]), int)
        self.assertIs(type(bounds["max"]), int)
        self.assertEqual(bounds["min"], 3)
        # v4 supports parallel rounds and v5 requires explicit session pre-approval.
        self.assertEqual(bounds["max"], 5)
        self.assertIsInstance(caps["features"], list)
        self.assertLessEqual(
            {"capabilities-v1", "runtime-driven-step", "state-schema-gate", "self-rollback", "recipes-tier1",
             "parallel-discussion-rounds", "session-preapproval"},
            set(caps["features"]),
        )

        setup = self._launcher_json(
            launcher, repo, "config", "show", "--setup", "--repo", str(repo),
            "--recipe", "brainstorm", "--no-repo-config", "--json",
        )
        self.assertIs(setup["first_run"], True)
        self.assertEqual(setup["recipe"], "brainstorm")
        self.assertLessEqual({"defaults.mode", "defaults.profile"}, set(setup["recipe_overrides"]))
        mode = setup["settings"]["defaults.mode"]
        self.assertEqual((mode["value"], mode["source"]), ("discuss", "recipe"))
        self.assertEqual(setup["base_settings"]["defaults.mode"]["value"], "full")
        self.assertIs(setup["state_dir"]["writable"], True)
        self.assertIsNone(setup["state_dir"]["error"])

    def test_installed_launcher_preserves_v1_step_exit_codes_and_streams(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "step-repo")
        launcher = install_runtime(skill_source=SKILL_SRC, bin_dir=self.tmp / "bin")["launcher"]
        meeting = self._launcher_json(
            launcher, repo, "init", "--repo", str(repo), "--title", "CLI contract",
            "--agenda", "Exercise step", "--host", "codex", "--participants", "codex,claude",
            "--recipe", "brainstorm",
        )
        sid = meeting["session_id"]
        self.assertEqual((meeting["mode"], meeting["recipe"]), ("discuss", "brainstorm"))
        initial_state = state_path(sid).read_bytes()

        step = self._launcher_json(launcher, repo, "step", sid)
        self.assertEqual((step["session_id"], step["phase"], step["status"]), (sid, "discuss", "active"))
        self.assertIs(step["executed"], False)
        self.assertIsNone(step["executed_turn"])
        self.assertIsNone(step["invocation"])
        self.assertIsNone(step["closing_recommendation"])
        self.assertEqual(step["next_turn"]["next_speaker"], "claude")
        self.assertEqual(
            step["suggested_command"],
            f"roundtable invoke {sid} --participant claude --role participant --mode read-only",
        )
        self.assertEqual(state_path(sid).read_bytes(), initial_state)

        missing = "RT-20261130-000000-0000"
        failed = self._run_launcher(launcher, repo, "step", missing)
        self.assertEqual((failed.returncode, failed.stdout), (1, ""))
        error = json.loads(failed.stderr)
        self.assertIs(error["ok"], False)
        self.assertIn(missing, error["error"])

        env = dict(os.environ, ROUNDTABLE_CLAUDE_BIN=str(self.tmp / "no-claude"))
        failed = self._run_launcher(launcher, repo, "step", sid, "--execute", "--task", "Check status", env=env)
        self.assertEqual((failed.returncode, failed.stderr), (2, ""))
        step = json.loads(failed.stdout)
        self.assertIs(step["executed"], True)
        self.assertEqual(step["executed_turn"]["speaker"], "claude")
        self.assertEqual(step["executed_turn"]["mode"], "read-only")
        invocation = step["invocation"]
        self.assertIs(invocation["ok"], False)
        self.assertEqual(invocation["error_type"], "CLI_UNAVAILABLE")
        self.assertEqual(step["status"], "paused")
        self.assertEqual(step["suggested_command"], f"roundtable status {sid}")

    def test_golden_v3_session_survives_installed_runtime_upgrade_and_rollback(self) -> None:
        """Use two builds of the current source to test switching, with a saved v3 session."""
        sid, repo = self._stage_golden_v3_session()
        bin_dir = self.tmp / "bin"
        original = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        launcher = original["launcher"]

        def transcript() -> list[dict]:
            return self._launcher_json(launcher, repo, "view", sid, "--transcript", "--json")["transcript"]

        def record(summary: str) -> int:
            return self._launcher_json(
                launcher, repo, "record", sid, "--speaker", "agy", "--role", "participant",
                "--type", "PROPOSE", "--summary", summary, "--content", "Check v3 continuity",
            )["entry"]["seq"]

        original_entries = transcript()
        self.assertEqual([entry["seq"] for entry in original_entries], [1, 2])
        self.assertEqual(original_entries[1]["summary"], "Golden v3 proposal")

        # Pause through an availability failure so resume must reactivate the saved meeting.
        env = dict(os.environ, ROUNDTABLE_CLAUDE_BIN=str(self.tmp / "no-claude"))
        failed = self._run_launcher(launcher, repo, "step", sid, "--execute", env=env)
        self.assertEqual(failed.returncode, 2, failed.stderr)
        self.assertEqual(self._launcher_json(launcher, repo, "status", sid, "--json")["status"], "paused")
        original_state = state_path(sid).read_bytes()

        # A synthetic version exercises a different executable and manifest without a release download.
        candidate_source = self.tmp / "candidate"
        shutil.copytree(SKILL_SRC, candidate_source)
        candidate_version = "99.0.0-compat-test"
        constants = candidate_source / "scripts" / "roundtable_rt" / "constants.py"
        version_line = f'RUNTIME_VERSION = "{RUNTIME_VERSION}"'
        source = constants.read_text(encoding="utf-8")
        self.assertIn(version_line, source)
        constants.write_text(
            source.replace(version_line, f'RUNTIME_VERSION = "{candidate_version}"', 1), encoding="utf-8",
        )
        with mock.patch("roundtable_rt.packaging.RUNTIME_VERSION", candidate_version):
            candidate = install_runtime(skill_source=candidate_source, bin_dir=bin_dir)

        self.assertNotEqual(candidate["archive"], original["archive"])
        caps = self._launcher_json(launcher, repo, "capabilities", "--json")
        self.assertEqual((caps["runtime_version"], caps["runtime_path"]), (candidate_version, candidate["archive"]))
        verified = self._launcher_json(launcher, repo, "verify", "--self", "--bin-dir", str(bin_dir), "--json")
        self.assertIs(verified["ok"], True)
        self.assertEqual(state_path(sid).read_bytes(), original_state)

        resumed = self._launcher_json(launcher, repo, "resume", sid, "--host-conversation", "golden-host")
        self.assertEqual((resumed["session_id"], resumed["phase"], resumed["status"]), (sid, "discuss", "active"))
        self.assertEqual(resumed["last_seq"], 2)
        self.assertEqual(record("Written after upgrade"), 3)
        upgraded_state = state_path(sid).read_bytes()

        rolled_back = self._launcher_json(launcher, repo, "self", "rollback", "--bin-dir", str(bin_dir), "--json")
        self.assertEqual(rolled_back["current"], Path(original["archive"]).name)
        self.assertEqual(rolled_back["rolled_back_from"], Path(candidate["archive"]).name)
        caps = self._launcher_json(launcher, repo, "capabilities", "--json")
        self.assertEqual((caps["runtime_version"], caps["runtime_path"]), (RUNTIME_VERSION, original["archive"]))
        self.assertEqual(state_path(sid).read_bytes(), upgraded_state)

        resumed = self._launcher_json(launcher, repo, "resume", sid, "--host-conversation", "golden-host")
        self.assertEqual((resumed["status"], resumed["last_seq"]), ("active", 3))
        self.assertEqual(record("Written after rollback"), 4)
        entries = transcript()
        self.assertEqual(entries[:2], original_entries)
        self.assertEqual(
            [(entry["seq"], entry["summary"]) for entry in entries[2:]],
            [(3, "Written after upgrade"), (4, "Written after rollback")],
        )
        state = read_json(state_path(sid))
        self.assertEqual((state["schema_version"], state["last_seq"], state["recipe"]), (3, 4, "brainstorm"))
        self.assertEqual(list(session_dir(sid).glob("state.v*.bak.json")), [])
        self.assertEqual(state["host_conversation_id"], "golden-host")
        self.assertEqual(state["created_by_runtime"], json.loads(original_state)["created_by_runtime"])

    def test_golden_v3_fixture_loads_lists_views_and_steps_cleanly(self) -> None:
        sid, repo = self._stage_golden_v3_session()
        sessions = list_sessions(str(repo))
        self.assertEqual(len(sessions), 1)
        self.assertEqual(sessions[0]["id"], sid)
        self.assertNotIn("incompatible", sessions[0])

        on_disk_before = state_path(sid).read_bytes()
        st = _load_state(sid)
        self.assertEqual(st["schema_version"], 3)
        self.assertEqual(st["reviewers"], [])
        self.assertEqual(st["cross_implement"], "prefer")
        self.assertFalse(st["blind_rounds"]["active"])
        self.assertEqual(state_path(sid).read_bytes(), on_disk_before)

        view = view_session(sid, "all")
        self.assertEqual(view["session_id"], sid)
        self.assertIn("Golden v3 proposal", view["formatted"])

        step_res = step_session(sid, execute=False)
        self.assertEqual(step_res["session_id"], sid)
        self.assertTrue(step_res["suggested_command"].startswith("roundtable "))
        self.assertNotIn("./scripts/", step_res["suggested_command"])

        status = get_status(sid)
        self.assertEqual(status["status"], "active")

    def test_unsupported_schema_versions_fail_closed_across_read_and_cli_paths(self) -> None:
        sid, repo = self._stage_golden_v3_session()
        session_state = state_path(sid)
        state = read_json(session_state)
        transcript = session_state.with_name("transcript.jsonl")
        transcript_before = transcript.read_bytes()
        installed = install_runtime(skill_source=SKILL_SRC, bin_dir=self.tmp / "schema-cli-bin")

        for version, error in (
            (2, "UNSUPPORTED_STATE_SCHEMA"),
            (MAX_STATE_SCHEMA_VERSION + 10, "UNSUPPORTED_STATE_SCHEMA"),
            ("not-an-int", "INVALID_STATE_SCHEMA"),
        ):
            with self.subTest(schema_version=version):
                state["schema_version"] = version
                atomic_write_json(session_state, state)
                before = session_state.read_bytes()

                with self.assertRaisesRegex(ValueError, error):
                    _load_state(sid)
                with self.assertRaisesRegex(ValueError, error):
                    _read_consistent_view(sid)
                with self.assertRaisesRegex(ValueError, error):
                    view_session(sid, "transcript")
                with self.assertRaisesRegex(ValueError, error):
                    record_entry(sid, "agy", "participant", "PROPOSE", "Rejected", "Unsupported state")

                rows = list_sessions(str(repo))
                self.assertEqual(len(rows), 1)
                self.assertIs(rows[0]["incompatible"], True)
                self.assertEqual(rows[0]["schema_version"], version)
                self.assertIn(error, rows[0]["error"])

                for command in ("next-turn", "status", "step"):
                    result = self._run_launcher(installed["launcher"], repo, command, sid)
                    self.assertNotEqual(result.returncode, 0, command)
                    self.assertIn(error, result.stderr)

                self.assertEqual(session_state.read_bytes(), before)
                self.assertEqual(transcript.read_bytes(), transcript_before)
                self.assertEqual(list(session_state.parent.glob("state.v*.bak.json")), [])

    def test_host_review_suggestion_uses_validated_snapshot(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "review-repo")
        result = init_session(
            repo=str(repo), title="Review", agenda="Check snapshot",
            host="codex", participants="codex,claude", mode="review", reviewer="codex",
        )
        session_id = result["session_id"]
        expected = get_status(session_id)["target_snapshot_id"]
        self.assertTrue(expected)
        with mock.patch("roundtable_rt.engine_step.read_json", side_effect=AssertionError("Unexpected state reread")):
            proposal = step_session(session_id)
        self.assertEqual(
            proposal["suggested_command"],
            f"roundtable invoke {session_id} --participant codex --role reviewer --mode read-only",
        )

    def test_migration_chain_and_backup_before_write(self) -> None:
        sid, _ = self._stage_golden_v3_session()
        state_file = state_path(sid)
        state = read_json(state_file)
        original = read_json(state_file)
        backup = session_dir(sid) / "state.v3.bak.json"
        # Parallel rounds and pre-approval are opt-in; default loads never promote v3 states.
        self.assertEqual((MIN_STATE_SCHEMA_VERSION, MAX_STATE_SCHEMA_VERSION), (3, 5))
        self.assertEqual(STATE_MIGRATIONS, {})
        self.assertEqual(migrate_state(state), (state, False))

        def upgrade_to_v4(data: dict) -> dict:
            data["schema_version"] = 4
            data["review"]["migrated_flag"] = True
            return data

        migrations = {3: upgrade_to_v4}
        migrated, changed = migrate_state(state, target_version=4, migrations=migrations)
        self.assertTrue(changed)
        self.assertEqual(migrated["schema_version"], 4)
        self.assertIs(migrated["review"]["migrated_flag"], True)
        self.assertEqual(state, original)

        with (
            mock.patch("roundtable_rt.engine_state.MAX_STATE_SCHEMA_VERSION", 4),
            mock.patch("roundtable_rt.engine_state.atomic_write_json", wraps=atomic_write_json) as write,
            session_lock(sid),
        ):
            upgraded = migrate_state_if_needed(sid, state, target_version=4, migrations=migrations)

        self.assertEqual([call.args[0] for call in write.call_args_list], [backup, state_file])
        self.assertEqual(read_json(backup), original)
        self.assertEqual(read_json(state_file), upgraded)
        self.assertEqual(upgraded["schema_version"], 4)
        self.assertIs(upgraded["review"]["migrated_flag"], True)

    def test_speech_act_v1_and_toml_strictness_with_config_aliases(self) -> None:
        # speech_act v1 rejects unknown fields
        ok, errs = validate_speech_act(
            {
                "type": "PASS",
                "summary": "ok",
                "content": "ok",
                "target": None,
                "reply_to": None,
                "evidence": [],
                "block_reason": None,
                "unblock_condition": None,
                "requested_action": None,
                "knowledge_updates": [],
                "review": None,
                "unexpected_future_field": 123,
            }
        )
        self.assertFalse(ok)
        self.assertTrue(any("unexpected_future_field" in e for e in errs))

        # TOML config rejects unknown keys and forbidden repo keys
        _, cfg_errs = validate_config_dict({"defaults.unknown_future": "x"}, is_repo_config=False)
        self.assertTrue(any("unknown configuration key" in e for e in cfg_errs))
        _, repo_errs = validate_config_dict({"cli.codex_bin": "/bin/sh"}, is_repo_config=True)
        self.assertTrue(any("forbidden in repository config" in e for e in repo_errs))

        # Deprecated config key aliases resolve cleanly with deprecation warning
        with mock.patch.dict(CONFIG_KEY_ALIASES, {"defaults.old_profile": ("defaults.profile", "0.5.0")}):
            self.assertEqual(resolve_config_key("defaults.old_profile", warn=False), "defaults.profile")
            norm, errs = validate_config_dict({"defaults.old_profile": "fast"}, is_repo_config=False)
            self.assertEqual(errs, [])
            self.assertEqual(norm["defaults.profile"], "fast")


class ZipappPackagingAndThinSkillTests(HermeticUnitTestCase):
    def test_source_install_from_extracted_checkout_without_git(self) -> None:
        checkout = self.tmp / "extracted-source"
        shutil.copytree(SKILL_SRC, checkout / "roundtable")
        empty_path = self.tmp / "no-tools"
        empty_path.mkdir()
        env = dict(os.environ, PATH=str(empty_path))
        for name in ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR"):
            env.pop(name, None)

        result = subprocess.run(
            [sys.executable, "-I", "-B", "./roundtable/scripts/roundtable_main.py", "install", "--json"],
            cwd=checkout, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(result.returncode, 0, result.stderr)
        report = json.loads(result.stdout)
        self.assertEqual(len(report["synced_skills"]), 3)
        self.assertEqual(Path(report["runtime"]["launcher"]), launcher_path_for(self.fake_home / ".local" / "bin"))
        verify = subprocess.run(
            [report["runtime"]["launcher"], "verify", "--self"],
            cwd=checkout, env=env, capture_output=True, text=True, timeout=30,
        )
        self.assertEqual(verify.returncode, 0, verify.stderr)

    def test_release_install_and_readonly_sessions_without_git(self) -> None:
        plain = self.tmp / "plain-folder"
        plain.mkdir()
        (plain / ".git").mkdir()
        repo = init_hermetic_git_repo(self.tmp / "repo")
        linked = self.tmp / "linked-worktree"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(linked), "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        empty_path = self.tmp / "no-tools"
        empty_path.mkdir()
        env = dict(os.environ, PATH=str(empty_path))
        git_context = ("GIT_DIR", "GIT_WORK_TREE", "GIT_COMMON_DIR")
        for name in git_context:
            env.pop(name, None)

        def run(args: list[str], extra_env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
            return subprocess.run(
                args, cwd=plain, env={**env, **(extra_env or {})}, capture_output=True, text=True, timeout=30,
            )

        dist = self.tmp / "release"
        builder = WORKSPACE_ROOT / "packaging" / "build_zipapp.py"
        build = run([sys.executable, "-I", "-B", str(builder), "--out-dir", str(dist)])
        self.assertEqual(build.returncode, 0, build.stderr)
        archive = dist / "roundtable.pyz"
        digest = hashlib.sha256(archive.read_bytes()).hexdigest()
        self.assertEqual((dist / "roundtable.pyz.sha256").read_text(), f"{digest}  roundtable.pyz\n")
        bin_dir = self.tmp / "gitless-bin"
        installed = run([sys.executable, "-I", "-B", str(archive), "install", "--bin-dir", str(bin_dir), "--json"])
        self.assertEqual(installed.returncode, 0, installed.stderr)
        install_report = json.loads(installed.stdout)
        self.assertEqual(install_report["runtime"]["sha256"], digest)
        self.assertEqual(len(install_report["synced_skills"]), 3)
        launcher = str(launcher_path_for(bin_dir))

        for args in (["verify", "--self", "--bin-dir", str(bin_dir)], ["install", "--check", "--bin-dir", str(bin_dir)]):
            check = run([launcher, *args])
            self.assertEqual(check.returncode, 0, f"{args}: {check.stderr}")

        init = [launcher, "init", "--host", "codex", "--participants", "codex,claude", "--title", "Probe", "--agenda", "Probe"]
        for mode in ("discuss", "plan"):
            created = run([*init, "--repo", str(plain), "--mode", mode])
            self.assertEqual(created.returncode, 0, created.stderr)
            session_id = json.loads(created.stdout)["session_id"]
            view = run([launcher, "step", session_id])
            self.assertEqual(view.returncode, 0, view.stderr)

        sessions = self.state_dir / "sessions"
        existing = set(sessions.iterdir())
        for git_path in (repo, linked, linked / "src"):
            with self.subTest(git_path=git_path):
                denied = run([*init, "--repo", str(git_path), "--mode", "discuss"])
                self.assertEqual(denied.returncode, 1, denied.stderr)
                self.assertIn("GIT_UNAVAILABLE", denied.stderr)

        for name in git_context:
            denied = run([*init, "--repo", str(plain), "--mode", "discuss"], {name: str(repo / ".git")})
            self.assertEqual(denied.returncode, 1, denied.stderr)
            self.assertIn("GIT_UNAVAILABLE", denied.stderr)

        for mode in ("full", "review"):
            denied = run([*init, "--repo", str(plain), "--mode", mode])
            self.assertEqual(denied.returncode, 1, denied.stderr)
            self.assertIn("GIT_UNAVAILABLE", denied.stderr)
        self.assertEqual(set(sessions.iterdir()), existing)
        for git_path in (repo, linked):
            self.assertFalse((git_path / ".roundtable-tmp").exists())

    def test_deterministic_zipapp_external_sha256_and_rollback(self) -> None:
        b1, sha1, m1 = build_zipapp_bytes(SKILL_SRC)
        b2, sha2, m2 = build_zipapp_bytes(SKILL_SRC)
        self.assertEqual(sha1, sha2)
        self.assertEqual(b1, b2)
        self.assertEqual(m1["runtime_version"], RUNTIME_VERSION)

        bin_dir = self.tmp / "user-bin"
        # Wrong external SHA-256 must fail closed before installing launcher
        with self.assertRaisesRegex(ValueError, "DIGEST_MISMATCH"):
            install_runtime(
                skill_source=SKILL_SRC,
                bin_dir=bin_dir,
                expected_sha256="0" * 64,
            )
        self.assertFalse((bin_dir / "roundtable").exists())

        # Matching SHA-256 installs cleanly
        r1 = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir, expected_sha256=sha1)
        self.assertEqual(r1["sha256"], sha1)

        # Build a second distinct valid archive (v0.3.1) and install it
        v2_buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(b1), "r") as zin, zipfile.ZipFile(v2_buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "roundtable_rt/_data/manifest.json":
                    m = json.loads(data.decode("utf-8"))
                    m["runtime_version"] = "0.3.1-test"
                    data = (json.dumps(m, indent=2, sort_keys=True) + "\n").encode("utf-8")
                zout.writestr(item, data)
        v2_path = self.tmp / "v2.pyz"
        v2_path.write_bytes(v2_buf.getvalue())

        r2 = install_runtime(archive_file=v2_path, bin_dir=bin_dir)
        self.assertEqual(r2["version"], "0.3.1-test")
        self.assertEqual(r2["previous"], Path(r1["archive"]).name)

        # Both immutable archives retained
        st = runtime_status(bin_dir=bin_dir)
        self.assertEqual(len(st["installed_archives"]), 2)

        # Rollback switches launcher back atomically
        rb = rollback_runtime(bin_dir=bin_dir)
        self.assertEqual(rb["current"], Path(r1["archive"]).name)
        caps = json.loads(subprocess.check_output([r1["launcher"], "capabilities", "--json"], text=True))
        self.assertEqual(caps["cli_api"], CLI_API_VERSION)
        self.assertTrue(caps["is_zipapp"])

    def test_live_upgrade_preserves_inflight_zipimport_process(self) -> None:
        bin_dir = self.tmp / "upgrade-bin"
        r1 = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)

        # Build v2 archive
        b1, _, _ = build_zipapp_bytes(SKILL_SRC)
        v2_buf = io.BytesIO()
        with zipfile.ZipFile(io.BytesIO(b1), "r") as zin, zipfile.ZipFile(v2_buf, "w", zipfile.ZIP_DEFLATED) as zout:
            for item in zin.infolist():
                data = zin.read(item.filename)
                if item.filename == "roundtable_rt/_data/manifest.json":
                    m = json.loads(data.decode("utf-8"))
                    m["runtime_version"] = "0.3.2-upgrade"
                    data = (json.dumps(m, indent=2, sort_keys=True) + "\n").encode("utf-8")
                zout.writestr(item, data)
        v2_path = self.tmp / "v2_live.pyz"
        v2_path.write_bytes(v2_buf.getvalue())

        # Start a process importing from v1 archive, pause, upgrade to v2, then lazy-import prompts & read resource
        script = (
            "import sys\n"
            f"sys.path.insert(0, {r1['archive']!r})\n"
            "import roundtable_rt.constants\n"
            "print('READY', flush=True)\n"
            "sys.stdin.readline()\n"
            "from roundtable_rt.prompts import load_role_prompt\n"
            "text = load_role_prompt('reviewer')\n"
            "print('OK:' + str(len(text)), flush=True)\n"
        )
        proc = subprocess.Popen(
            [r1["python"], "-I", "-B", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            # Upgrade while v1 process is mid-flight
            r2 = install_runtime(archive_file=v2_path, bin_dir=bin_dir)
            self.assertEqual(r2["version"], "0.3.2-upgrade")
            # Resume v1 process; lazy import and zip resource read must still succeed
            proc.stdin.write("GO\n")
            proc.stdin.flush()
            out_line = proc.stdout.readline().strip()
            proc.wait(timeout=15)
            self.assertEqual(proc.returncode, 0, proc.stderr.read() if proc.stderr else "")
            self.assertTrue(out_line.startswith("OK:"))
            self.assertGreater(int(out_line.split(":")[1]), 20)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        # New launcher invocation uses v2 archive
        self.assertIn(Path(r2["archive"]).name, Path(r2["launcher"]).read_text(encoding="utf-8"))

    def test_consecutive_upgrades_keep_older_archive_alive_and_meta_failure_keeps_launcher(self) -> None:
        bin_dir = self.tmp / "consec-bin"
        b1, _, _ = build_zipapp_bytes(SKILL_SRC)

        def _make_variant(ver: str) -> Path:
            buf = io.BytesIO()
            with zipfile.ZipFile(io.BytesIO(b1), "r") as zin, zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as zout:
                for item in zin.infolist():
                    data = zin.read(item.filename)
                    if item.filename == "roundtable_rt/_data/manifest.json":
                        m = json.loads(data.decode("utf-8"))
                        m["runtime_version"] = ver
                        data = (json.dumps(m, indent=2, sort_keys=True) + "\n").encode("utf-8")
                    zout.writestr(item, data)
            out_p = self.tmp / f"{ver}.pyz"
            out_p.write_bytes(buf.getvalue())
            return out_p

        r1 = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        v2_file = _make_variant("0.3.2-consec")
        v3_file = _make_variant("0.3.3-consec")

        # Start process using v1 archive, perform TWO consecutive upgrades (v1 -> v2 -> v3)
        script = (
            "import sys\n"
            f"sys.path.insert(0, {r1['archive']!r})\n"
            "import roundtable_rt.constants\n"
            "print('READY', flush=True)\n"
            "sys.stdin.readline()\n"
            "from roundtable_rt.prompts import load_role_prompt\n"
            "print('OK:' + str(len(load_role_prompt('implementer'))), flush=True)\n"
        )
        proc = subprocess.Popen(
            [r1["python"], "-I", "-B", "-c", script],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        try:
            assert proc.stdout is not None and proc.stdin is not None
            self.assertEqual(proc.stdout.readline().strip(), "READY")
            install_runtime(archive_file=v2_file, bin_dir=bin_dir)
            r3 = install_runtime(archive_file=v3_file, bin_dir=bin_dir)
            self.assertTrue(Path(r1["archive"]).is_file(), "v1 archive must not be deleted by consecutive upgrades")
            proc.stdin.write("GO\n")
            proc.stdin.flush()
            self.assertTrue(proc.stdout.readline().strip().startswith("OK:"))
            proc.wait(timeout=15)
            self.assertEqual(proc.returncode, 0)
        finally:
            if proc.poll() is None:
                proc.kill()
                proc.wait(timeout=5)
            for stream in (proc.stdin, proc.stdout, proc.stderr):
                if stream is not None:
                    stream.close()

        # Metadata write failure must leave existing launcher untouched
        before_launcher = Path(r3["launcher"]).read_text(encoding="utf-8")
        v4_file = _make_variant("0.3.4-failmeta")
        with mock.patch("roundtable_rt.packaging._atomic_write_text", side_effect=OSError("disk full")):
            with self.assertRaises(OSError):
                install_runtime(archive_file=v4_file, bin_dir=bin_dir)
        self.assertEqual(Path(r3["launcher"]).read_text(encoding="utf-8"), before_launcher)

        from roundtable_rt.packaging import _atomic_write_text

        launcher = Path(r3["launcher"])

        def fail_launcher_write(path, text, mode):
            if path == launcher:
                raise OSError("Could not replace launcher")
            return _atomic_write_text(path, text, mode)

        before = runtime_status(bin_dir)
        with mock.patch("roundtable_rt.packaging._atomic_write_text", side_effect=fail_launcher_write):
            with self.assertRaisesRegex(OSError, "Could not replace launcher"):
                install_runtime(archive_file=v4_file, bin_dir=bin_dir)
        interrupted = runtime_status(bin_dir)
        for key in ("current", "previous", "python", "sha256"):
            self.assertEqual(interrupted[key], before[key])
        self.assertTrue(verify_self(bin_dir=bin_dir)["ok"])
        self.assertEqual(rollback_runtime(bin_dir)["current"], before["previous"])

    def test_failed_launcher_reinstall_preserves_original_python_and_handles_first_install(self) -> None:
        from roundtable_rt.packaging import _atomic_write_text

        bin_dir = self.tmp / "launcher-write-failure"
        launcher = launcher_path_for(bin_dir.resolve())

        def fail_launcher_write(path, text, mode):
            if path == launcher:
                raise OSError("Could not replace launcher")
            return _atomic_write_text(path, text, mode)

        with mock.patch("roundtable_rt.packaging._atomic_write_text", side_effect=fail_launcher_write):
            with self.assertRaises(OSError):
                install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        self.assertIsNone(runtime_status(bin_dir)["current"])
        installed = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        if IS_WINDOWS:
            # A batch/script wrapper is not an interpreter on Windows; a venv's python.exe is.
            subprocess.run([sys.executable, "-m", "venv", "--without-pip", str(self.tmp / "alt-venv")], check=True)
            alternative = self.tmp / "alt-venv" / "Scripts" / "python.exe"
        else:
            alternative = make_executable_script(
                self.tmp / "alternate-python", f'#!/bin/sh\nexec {shlex.quote(sys.executable)} "$@"\n',
            )
        with mock.patch("roundtable_rt.packaging._atomic_write_text", side_effect=fail_launcher_write):
            with self.assertRaises(OSError):
                install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir, python_path=str(alternative))
        status = runtime_status(bin_dir)
        self.assertEqual(status["current"], Path(installed["archive"]).name)
        self.assertEqual(status["python"], installed["python"])
        self.assertIsNone(status["previous"])
        self.assertTrue(verify_self(bin_dir=bin_dir)["ok"])

    def test_prune_cannot_remove_archives_used_by_unrelated_projects(self) -> None:
        bin_dir = self.tmp / "no-prune"
        with self.assertRaisesRegex(ValueError, "PRUNE_UNAVAILABLE"):
            run_sync_or_install(skill_source=SKILL_SRC, bin_dir=bin_dir, prune=True)
        self.assertFalse(bin_dir.exists())

    def test_verify_self_fails_closed_on_missing_launcher_meta_or_mismatch(self) -> None:
        empty_bin = self.tmp / "empty-bin"
        empty_bin.mkdir()
        res_empty = verify_self(bin_dir=empty_bin)
        self.assertFalse(res_empty["ok"])
        self.assertTrue(any("LAUNCHER_MISSING" in e for e in res_empty["errors"]))
        self.assertTrue(any("META_MISSING" in e for e in res_empty["errors"]))

        bin_dir = self.tmp / "tamper-bin"
        r1 = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        self.assertTrue(verify_self(bin_dir=bin_dir)["ok"])

        # Tamper metadata sha256 -> ARCHIVE_DRIFT
        meta_path = bin_dir / ".roundtable" / "current.json"
        meta = read_json(meta_path)
        meta["sha256"] = "a" * 64
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        res_drift = verify_self(bin_dir=bin_dir)
        self.assertFalse(res_drift["ok"])
        self.assertTrue(any("ARCHIVE_DRIFT" in e for e in res_drift["errors"]))

        # Point metadata to nonexistent archive -> LAUNCHER_META_MISMATCH + ARCHIVE_MISSING
        meta["current"] = "roundtable-9.9.9-deadbeef0000.pyz"
        meta_path.write_text(json.dumps(meta), encoding="utf-8")
        res_mm = verify_self(bin_dir=bin_dir)
        self.assertFalse(res_mm["ok"])
        self.assertTrue(any("LAUNCHER_META_MISMATCH" in e for e in res_mm["errors"]))

    def test_verify_requires_the_complete_launcher_and_never_probes_metadata_python(self) -> None:
        bin_dir = self.tmp / "whole-launcher"
        installed = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        launcher = Path(installed["launcher"])
        original = launcher.read_bytes().decode("utf-8")
        # The line that actually runs the archive: `exec ...` (sh) or `"%PY%" ... %*` (cmd.exe).
        run_line = '"%PY%" -I -B "%ARCHIVE%" %*' if IS_WINDOWS else "exec "
        self.assertIn(run_line, original.splitlines()[-2 if IS_WINDOWS else -1])
        launcher.write_bytes(original.rsplit(run_line, 1)[0].encode("utf-8"))
        with mock.patch("roundtable_rt.packaging._probe_python") as probe:
            self.assertFalse(verify_self(bin_dir=bin_dir)["ok"])
            probe.assert_not_called()
        launcher.write_bytes(original.encode("utf-8"))
        with mock.patch("roundtable_rt.packaging._probe_python") as probe:
            self.assertTrue(verify_self(bin_dir=bin_dir)["ok"])
            probe.assert_not_called()

    def test_installed_zipapp_runs_install_outside_checkout(self) -> None:
        bin_dir = self.tmp / "standalone-bin"
        inst = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        outside_cwd = self.tmp / "outside-cwd"
        outside_cwd.mkdir()

        # Run `roundtable install` from installed zipapp outside the source checkout
        p_inst = subprocess.run(
            [inst["launcher"], "install", "--bin-dir", str(bin_dir)],
            cwd=outside_cwd,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p_inst.returncode, 0, p_inst.stderr)
        for sdir in global_skill_dirs():
            self.assertTrue((sdir / "SKILL.md").is_file())
            self.assertTrue((sdir / "rules" / "authentication.md").is_file())
            self.assertEqual(find_executable_entries(sdir), [])

    def test_installed_zipapp_rejects_removed_local_install_and_migration(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "old-developer-checkout")
        old_skill = repo / ".agents" / "skills" / "roundtable"
        old_skill.mkdir(parents=True)
        marker = old_skill / "SKILL.md"
        marker.write_text("Development skill", encoding="utf-8")
        legacy_bin = self.tmp / "standalone-bin"
        launcher = install_runtime(skill_source=SKILL_SRC, bin_dir=legacy_bin)["launcher"]
        for args in (["install", "local", str(repo)], ["migrate-local", "--repo", str(repo)]):
            with self.subTest(args=args):
                result = subprocess.run([launcher, *args], cwd=repo, capture_output=True, text=True, timeout=30)
                self.assertEqual(result.returncode, 2, result.stderr)
                self.assertIn("error:", result.stderr)
        self.assertEqual(marker.read_text(encoding="utf-8"), "Development skill")
        self.assertFalse(any(directory.exists() for directory in global_skill_dirs()))

    def test_replacing_global_skills_uses_pinned_directory_descriptors(self) -> None:
        bin_dir = self.tmp / "fd-bin"
        run_sync_or_install(skill_source=SKILL_SRC, bin_dir=bin_dir)
        with (
            mock.patch("roundtable_rt.packaging._exchange_dirs", return_value=False),
            mock.patch("roundtable_rt.packaging.os.rename", wraps=os.rename) as rename,
        ):
            result = run_sync_or_install(skill_source=SKILL_SRC, bin_dir=bin_dir, skill_only=True)
        self.assertEqual(set(result["synced_skills"]), {str(path) for path in global_skill_dirs()})
        self.assertEqual(len(rename.call_args_list), 6)
        if IS_WINDOWS:
            # No dir_fd: each target is moved aside into its private staging dir, then replaced.
            for target in global_skill_dirs():
                calls = [c.args for c in rename.call_args_list if Path(c.args[1]) == target or Path(c.args[0]) == target]
                self.assertEqual(len(calls), 2, target)
                self.assertEqual(list(target.parent.glob(".roundtable-sync-*")), [])
        else:
            for call in rename.call_args_list:
                self.assertIsInstance(call.kwargs["src_dir_fd"], int)
                self.assertIsInstance(call.kwargs["dst_dir_fd"], int)

    def test_pep517_wheel_bundles_runtime_code_and_all_data_files(self) -> None:
        packaging_dir = WORKSPACE_ROOT / "packaging"
        sys.path.insert(0, str(packaging_dir))
        try:
            import pep517_backend
            out_dir = self.tmp / "wheel-out"
            out_dir.mkdir()
            whl_name = pep517_backend.build_wheel(str(out_dir))
            whl_path = out_dir / whl_name
            self.assertTrue(whl_path.is_file())
            with zipfile.ZipFile(whl_path, "r") as zf:
                names = set(zf.namelist())
                self.assertIn("roundtable_rt/cli.py", names)
                self.assertIn("roundtable_rt/_data/SKILL.md", names)
                self.assertIn("roundtable_rt/_data/rules/authentication.md", names)
                self.assertIn("roundtable_rt/_data/prompts/reviewer.md", names)
                self.assertIn("roundtable_rt/_data/schemas/speech_act.schema.json", names)
                self.assertIn("roundtable_rt/_data/templates/config.toml", names)
                self.assertIn("roundtable_rt/_data/manifest.json", names)
                wheel_site = self.tmp / "wheel-site"
                zf.extractall(wheel_site)

            repo = init_hermetic_git_repo(self.tmp / "wheel-consumer")
            bin_dir = self.tmp / "wheel-bin"
            entry_point = (
                "import sys; from importlib.metadata import entry_points; "
                "sys.path.insert(0, sys.argv.pop(1)); "
                "raise SystemExit(next(iter(entry_points(group='console_scripts', name='roundtable'))).load()())"
            )
            command = [sys.executable, "-I", "-B", "-c", entry_point, str(wheel_site)]
            result = subprocess.run(
                [*command, "install", "--bin-dir", str(bin_dir), "--json"],
                cwd=repo, capture_output=True, text=True, timeout=30,
            )
            self.assertEqual(result.returncode, 0, result.stderr)
            self.assertTrue(launcher_path_for(bin_dir).is_file())
            self.assertEqual(len(json.loads(result.stdout)["synced_skills"]), 3)
        finally:
            sys.path.remove(str(packaging_dir))

    def test_launcher_fails_fast_when_python_missing_or_outdated(self) -> None:
        bin_dir = self.tmp / "pycheck-bin"
        r1 = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        launcher = Path(r1["launcher"])
        orig = launcher.read_text(encoding="utf-8")

        # Missing Python interpreter
        launcher.write_text(orig.replace(r1["python"], "/nonexistent/python3"), encoding="utf-8")
        p_miss = subprocess.run([str(launcher), "capabilities"], capture_output=True, text=True)
        self.assertEqual(p_miss.returncode, 127)
        self.assertIn("Python 3.10+", p_miss.stderr)

        # Outdated (<3.10) Python stub
        old_py = make_executable_script(self.tmp / "old_python3", "#!/bin/sh\nexit 1\n")
        launcher.write_text(orig.replace(r1["python"], str(old_py)), encoding="utf-8")
        p_old = subprocess.run([str(launcher), "capabilities"], capture_output=True, text=True)
        self.assertEqual(p_old.returncode, 127)
        self.assertIn("Python 3.10+ is required", p_old.stderr)

    def test_thin_skill_install_and_verify_self_detects_checkout_shadowing(self) -> None:
        bin_dir = self.tmp / "global-bin"
        repo = init_hermetic_git_repo(self.tmp / "target-repo")

        # Global install installs runtime + markdown-only thin skills (zero executables)
        res = run_sync_or_install(skill_source=SKILL_SRC, bin_dir=bin_dir)
        self.assertTrue(res["ok"])
        for sdir in global_skill_dirs():
            self.assertTrue((sdir / "SKILL.md").is_file())
            self.assertEqual(find_executable_entries(sdir), [])

        # verify --self passes from installed zipapp
        ver_proc = subprocess.run(
            [res["runtime"]["launcher"], "verify", "--self", "--bin-dir", str(bin_dir), "--repo", str(repo), "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        self.assertEqual(ver_proc.returncode, 0, ver_proc.stderr)
        ver_json = json.loads(ver_proc.stdout)
        self.assertTrue(ver_json["ok"])
        self.assertTrue(ver_json["is_zipapp"])
        self.assertEqual(ver_json["manifest"]["drifted_files"], [])
        self.assertEqual(ver_json["repo_shadowing"], [])

        checkout_skill = repo / ".agents" / "skills" / "roundtable"
        checkout_skill.mkdir(parents=True)
        (checkout_skill / "SKILL.md").write_text("Project-provided skill", encoding="utf-8")
        ver_shadow = verify_self(bin_dir=bin_dir, repo_root=repo)
        self.assertTrue(any("REPO_LOCAL_SKILL_SHADOWING" in warning for warning in ver_shadow["warnings"]))
        self.assertEqual(ver_shadow["repo_shadowing"][0]["path"], str(checkout_skill))

        # Planting an executable in a global skill dir fails verify --self
        planted = global_skill_dirs()[0] / "scripts" / "evil.sh"
        make_executable_script(planted, "#!/bin/sh\n")
        ver_fail = verify_self(bin_dir=bin_dir, repo_root=repo)
        self.assertFalse(ver_fail["ok"])
        self.assertTrue(any("SKILL_CONTAINS_EXECUTABLES" in e for e in ver_fail["errors"]))

    def test_zipapp_run_sub_cli_materializes_0600_schema_for_agy_and_codex_and_inline_for_claude(self) -> None:
        bin_dir = self.tmp / "subcli-bin"
        inst = install_runtime(skill_source=SKILL_SRC, bin_dir=bin_dir)
        repo = init_hermetic_git_repo(self.tmp / "subcli-repo")
        schema_obs = self.tmp / "schema_obs.json"

        # Fake agy / codex / claude binaries that inspect schema argument & permissions and return valid speech_act
        speech_act = {
            "type": "PASS",
            "summary": "ok",
            "content": "ok",
            "target": None,
            "reply_to": None,
            "evidence": [],
            "block_reason": None,
            "unblock_condition": None,
            "requested_action": None,
            "knowledge_updates": [],
            "review": None,
        }
        make_executable_script(
            self.fake_bin / "agy",
            f"#!/usr/bin/env python3\n"
            f"import json, os, stat, sys\n"
            f"idx = sys.argv.index('--json-schema') + 1\n"
            f"sp = sys.argv[idx]\n"
            f"mode = stat.S_IMODE(os.stat(sp).st_mode)\n"
            f"json.loads(open(sp).read())\n"
            f"open({str(schema_obs)!r}, 'w').write(json.dumps({{'path': sp, 'mode': mode}}))\n"
            f"print(json.dumps({{'event': 'init', 'conversation_id': 'agy-1'}}))\n"
            f"print(json.dumps({{'event': 'result', 'result': {{'conversation_id': 'agy-1', 'status': 'SUCCESS', 'response': json.dumps({speech_act!r}), 'structured_output': {speech_act!r}}}}}))\n",
        )
        make_executable_script(
            self.fake_bin / "codex",
            f"#!/usr/bin/env python3\n"
            f"import json, os, stat, sys\n"
            f"idx = sys.argv.index('--output-schema') + 1\n"
            f"sp = sys.argv[idx]\n"
            f"mode = stat.S_IMODE(os.stat(sp).st_mode)\n"
            f"json.loads(open(sp).read())\n"
            f"open({str(schema_obs)!r}, 'w').write(json.dumps({{'path': sp, 'mode': mode}}))\n"
            f"o_idx = sys.argv.index('-o') + 1\n"
            f"open(sys.argv[o_idx], 'w').write(json.dumps({speech_act!r}))\n"
            f"print(json.dumps({{'type': 'thread.started', 'thread_id': 'codex-1'}}))\n",
        )
        make_executable_script(
            self.fake_bin / "claude",
            f"#!/usr/bin/env python3\n"
            f"import json, sys\n"
            f"idx = sys.argv.index('--json-schema') + 1\n"
            f"parsed = json.loads(sys.argv[idx])\n"
            f"assert 'properties' in parsed\n"
            f"print(json.dumps({{'type': 'result', 'session_id': 'claude-1', 'is_error': False, 'structured_output': {speech_act!r}}}))\n",
        )

        # Init session and invoke each participant through the built zipapp launcher
        init_out = json.loads(
            subprocess.check_output(
                [inst["launcher"], "init", "--repo", str(repo), "--title", "Zipapp SubCLI", "--agenda", "Test", "--host", "agy"],
                text=True,
            )
        )
        sid = init_out["session_id"]

        for part in ("codex", "claude"):
            out = json.loads(
                subprocess.check_output(
                    [inst["launcher"], "invoke", sid, "--participant", part, "--role", "participant", "--mode", "read-only"],
                    text=True,
                )
            )
            self.assertTrue(out["ok"], f"{part} failed: {out}")
            if part == "codex":
                obs = json.loads(schema_obs.read_text(encoding="utf-8"))
                if IS_WINDOWS:
                    from roundtable_rt.platform_compat import private_dir_problem

                    # Created inside the protected per-user temp dir, never the shared %TEMP%.
                    self.assertIsNone(private_dir_problem(Path(obs["path"]).parent))
                else:
                    self.assertEqual(obs["mode"], 0o600)
                self.assertFalse(Path(obs["path"]).exists(), "Temp schema file must be cleaned up after invoke")

        # Also test AGY as sub-CLI (hosted by codex)
        init_agy = json.loads(
            subprocess.check_output(
                [inst["launcher"], "init", "--repo", str(repo), "--title", "Zipapp AGY", "--agenda", "Test", "--host", "codex"],
                text=True,
            )
        )
        out_agy = json.loads(
            subprocess.check_output(
                [inst["launcher"], "invoke", init_agy["session_id"], "--participant", "agy", "--role", "participant", "--mode", "read-only"],
                text=True,
            )
        )
        self.assertTrue(out_agy["ok"], f"agy failed: {out_agy}")
        obs_agy = json.loads(schema_obs.read_text(encoding="utf-8"))
        if IS_WINDOWS:
            from roundtable_rt.platform_compat import private_dir_problem

            self.assertIsNone(private_dir_problem(Path(obs_agy["path"]).parent))
        else:
            self.assertEqual(obs_agy["mode"], 0o600)
        self.assertFalse(Path(obs_agy["path"]).exists(), "AGY temp schema file must be cleaned up after invoke")


if __name__ == "__main__":
    unittest.main()
