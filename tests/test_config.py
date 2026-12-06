"""Unit and integration tests for Roundtable TOML configuration, effort flags, and security boundaries."""

from __future__ import annotations

import json
import os
import shlex
import shutil
import stat
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

WORKSPACE_ROOT = Path(__file__).resolve().parent.parent
SKILL_SRC = WORKSPACE_ROOT / "roundtable"
SCRIPTS_DIR = SKILL_SRC / "scripts"
MOCK_CLI_PY = WORKSPACE_ROOT / "tests" / "mock_cli.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from _support import (  # noqa: E402
    IS_WINDOWS,
    HermeticUnitTestCase,
    entrypoint_argv,
    home_env,
    init_hermetic_git_repo,
    make_executable_script,
    link_dir,
    link_file,
    assert_private_mode,
    make_mock_cli,
)
from roundtable_rt.cli_runner import build_cli_command  # noqa: E402
from roundtable_rt.config import (  # noqa: E402
    CONFIG_SCHEMA,
    SCHEMA_BY_KEY,
    parse_toml_subset,
    render_config_template,
    resolve_effective_config,
    set_config_value,
    unset_config_value,
    validate_config_entry,
    validate_state_root,
)
from roundtable_rt.constants import STATE_SCHEMA_VERSION  # noqa: E402
from roundtable_rt.git_ops import capture_git_snapshot  # noqa: E402


def _init_git_repo(repo_dir: Path) -> Path:
    repo_dir.mkdir(parents=True, exist_ok=True)
    subprocess.run(["git", "init", "-q"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.email", "test@example.com"], cwd=repo_dir, check=True)
    subprocess.run(["git", "config", "user.name", "Test User"], cwd=repo_dir, check=True)
    (repo_dir / "app.py").write_text("def hello():\n    return 'hi'\n", encoding="utf-8")
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "initial"], cwd=repo_dir, check=True)
    return repo_dir


def _make_wrapper(bin_dir: Path, name: str, kind: str, state_file: Path, log_dir: Path) -> Path:
    env = {"MOCK_CLI_KIND": kind, "MOCK_CLI_STATE": str(state_file), "MOCK_CLI_LOG_DIR": str(log_dir)}
    return make_mock_cli(bin_dir / f"mock-{name}.sh", env, MOCK_CLI_PY)


class RoundtableConfigTests(unittest.TestCase):
    def test_blind_round_bounds_and_safe_repository_precedence(self) -> None:
        key = "defaults.blind_rounds"
        self.assertEqual(SCHEMA_BY_KEY[key].default, 1)
        for value in (0, 4):
            self.assertEqual(validate_config_entry(key, value), value)
        for value in (-1, 5, True, 1.0, None):
            with self.subTest(value=value), self.assertRaises(ValueError):
                validate_config_entry(key, value)
        repo = _init_git_repo(self.tmp / "blind-config")
        (repo / ".roundtable.toml").write_text("[defaults]\nblind_rounds = 2\n", encoding="utf-8")
        args = ["init", "--repo", str(repo), "--title", "Configured", "--agenda", "Test precedence"]
        configured = self._run(self.meeting_sh, args)
        override = self._run(self.meeting_sh, [*args, "--blind-rounds", "0"])
        self.assertEqual(json.loads(configured[1])["blind_rounds"], 2)
        self.assertEqual(json.loads(override[1])["blind_rounds"], 0)

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="rt-cfg-test-"))
        self.state_dir = self.tmp / "state"
        self.user_cfg = self.tmp / "home-config" / "roundtable" / "config.toml"
        self.bin_dir = self.tmp / "bin"
        self.log_dir = self.tmp / "mock-logs"
        self.bin_dir.mkdir()
        self.log_dir.mkdir()

        self.agy_cfg = self.tmp / "agy_mock.json"
        self.codex_cfg = self.tmp / "codex_mock.json"
        self.claude_cfg = self.tmp / "claude_mock.json"
        self.agy_bin = _make_wrapper(self.bin_dir, "agy", "agy", self.agy_cfg, self.log_dir)
        self.codex_bin = _make_wrapper(self.bin_dir, "codex", "codex", self.codex_cfg, self.log_dir)
        self.claude_bin = _make_wrapper(self.bin_dir, "claude", "claude", self.claude_cfg, self.log_dir)

        self.env = os.environ.copy()
        self.env.pop("ROUNDTABLE_SUBCLI", None)
        self.env.pop("ROUNDTABLE_PARTICIPANT", None)
        self.env.pop("ROUNDTABLE_CODEX_USAGE_SCOPE", None)
        # Never let a launched entry point read or write the developer's real home.
        (self.tmp / "home").mkdir()
        self.env.update(home_env(self.tmp / "home"))
        self.env["ROUNDTABLE_STATE_DIR"] = str(self.state_dir)
        self.env["ROUNDTABLE_CONFIG"] = str(self.user_cfg)
        self.env["ROUNDTABLE_AGY_BIN"] = str(self.agy_bin)
        self.env["ROUNDTABLE_CODEX_BIN"] = str(self.codex_bin)
        self.env["ROUNDTABLE_CLAUDE_BIN"] = str(self.claude_bin)

        # Named source entry points run through `python -I -B roundtable_main.py` (see _support).
        self.meeting_sh = "meeting"
        self.config_sh = "config"
        self.invoke_sh = "invoke"
        self.status_sh = "status"

    def tearDown(self) -> None:
        shutil.rmtree(self.tmp, ignore_errors=True)

    def _run(self, script: str, args: list[str], expect_ok: bool = True, env: dict | None = None) -> tuple[int, str, str]:
        proc = subprocess.run([*entrypoint_argv(script), *args], env=env or self.env, capture_output=True, text=True)
        if expect_ok and proc.returncode != 0:
            self.fail(f"Command failed ({proc.returncode}): {script} {args}\nSTDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}")
        return proc.returncode, proc.stdout, proc.stderr

    def test_template_matches_schema_and_contributes_zero_overrides(self) -> None:
        # `config init` renders the template from CONFIG_SCHEMA; there is no checked-in copy to drift.
        self.assertFalse((SKILL_SRC / "templates").exists(), "static config template was retired")
        generated = render_config_template("user")

        # Untouched template parses cleanly and pins zero overrides
        self.assertEqual(parse_toml_subset(generated), {})

        # Every schema option must appear documented in the template
        for opt in CONFIG_SCHEMA:
            self.assertIn(f"[{opt.section}]", generated)
            self.assertIn(f"# {opt.name} = ", generated)

        # Repo template excludes forbidden keys
        repo_tpl = render_config_template("repo")
        self.assertEqual(parse_toml_subset(repo_tpl), {})
        self.assertNotIn("[storage]", repo_tpl)
        self.assertNotIn("[cli]", repo_tpl)
        self.assertIn("[defaults]", repo_tpl)
        self.assertIn("[models]", repo_tpl)
        self.assertIn("[effort]", repo_tpl)
        self.assertIn("[approval]", repo_tpl)
        self.assertIn("allowed: manual; default: \"manual\"; repo: may require manual approval", repo_tpl)
        for template in (generated, repo_tpl):
            self.assertIn("participant calls and host run-test commands. Excludes idle time and user waits.", template)

        # Optional tomllib parity check on Python 3.11+
        if sys.version_info >= (3, 11):
            import tomllib  # type: ignore[import-not-found]

            sample = (
                '[defaults]\nprofile = "fast"\nreview_policy = "all"\ntest_timeout = 120\n'
                'status_interval = 0.5\nparticipants = ["agy", "codex"]\n'
                '[token_budgets.codex]\nstrict = true\n'
            )
            ours = parse_toml_subset(sample)
            stdlib = tomllib.loads(sample)
            self.assertEqual(ours["defaults.profile"], stdlib["defaults"]["profile"])
            self.assertEqual(ours["defaults.test_timeout"], stdlib["defaults"]["test_timeout"])
            self.assertEqual(ours["defaults.status_interval"], stdlib["defaults"]["status_interval"])
            self.assertEqual(ours["defaults.participants"], stdlib["defaults"]["participants"])
            self.assertEqual(ours["token_budgets.codex.strict"], stdlib["token_budgets"]["codex"]["strict"])

    def test_strict_toml_parser_accepts_subset_and_rejects_unsupported_constructs(self) -> None:
        valid = (
            '# header comment\n'
            '[models]\n'
            'codex = "gpt-5.4" # inline comment\n'
            "claude = 'claude-sonnet-4-6'\n"
            '[defaults]\n'
            'participants = ["agy", "codex"]\n'
            'status_interval = 2.5\n'
            '[token_budgets.codex]\n'
            'strict = true\n'
        )
        parsed = parse_toml_subset(valid)
        self.assertEqual(parsed["models.codex"], "gpt-5.4")
        self.assertEqual(parsed["models.claude"], "claude-sonnet-4-6")
        self.assertEqual(parsed["defaults.participants"], ["agy", "codex"])
        self.assertEqual(parsed["defaults.status_interval"], 2.5)
        self.assertTrue(parsed["token_budgets.codex.strict"])

        # Strings containing `#` must not truncate
        with_hash = '[defaults]\nreview_base = "feat#123"\n'
        self.assertEqual(parse_toml_subset(with_hash)["defaults.review_base"], "feat#123")

        # Unsupported or malformed constructs must raise ValueError
        bad_cases = [
            'profile = "fast"\n',  # top-level key without section
            '[defaults]\nprofile = """fast"""\n',  # multiline string
            '[defaults]\nopts = {a = 1}\n',  # inline table
            '[defaults]\ndate = 2026-11-30\n',  # date
            '[[items]]\nname = "x"\n',  # array of tables
            '[defaults]\nprofile = "fast"\n[defaults]\nreview_policy = "all"\n',  # duplicate section
            '[defaults]\nprofile = "fast"\nprofile = "deep"\n',  # duplicate key
        ]
        for case in bad_cases:
            with self.subTest(case=case):
                with self.assertRaises(ValueError):
                    parse_toml_subset(case)

    def test_config_cli_preserves_comments_and_never_chmods_repo_root(self) -> None:
        repo = _init_git_repo(self.tmp / "repo")
        repo.chmod(0o755)
        before_mode = stat.S_IMODE(repo.stat().st_mode)

        # User config init + set + unset preserves comments and uses 0600/0700
        self._run(self.config_sh, ["init", "--user"])
        assert_private_mode(self, self.user_cfg, 0o600)
        assert_private_mode(self, self.user_cfg.parent, 0o700)

        self._run(self.config_sh, ["set", "models.codex", "gpt-5.4", "--user"])
        self._run(self.config_sh, ["set", "effort.claude", "high"])
        self._run(self.config_sh, ["set", "defaults.profile", "fast"])
        content = self.user_cfg.read_text(encoding="utf-8")
        self.assertIn("# Roundtable Agents Configuration File", content)
        self.assertIn('codex = "gpt-5.4"', content)
        self.assertIn('claude = "high"', content)
        self.assertIn('profile = "fast"', content)

        # Commented template description lines remain intact
        self.assertIn("Explicit Codex sub-CLI model", content)

        # get / show / validate
        _, out, _ = self._run(self.config_sh, ["get", "models.codex"])
        self.assertEqual(out.strip(), "gpt-5.4")
        _, out_src, _ = self._run(self.config_sh, ["show", "--effective", "--sources"])
        self.assertIn("[user]", out_src)
        self._run(self.config_sh, ["validate"])

        # unset comments key back out without stripping comments
        self._run(self.config_sh, ["unset", "models.codex", "--user"])
        self.assertNotIn("models.codex", parse_toml_subset(self.user_cfg.read_text(encoding="utf-8")))
        self.assertIn("Explicit Codex sub-CLI model", self.user_cfg.read_text(encoding="utf-8"))

        for args in (["init"], ["set", "defaults.profile", "deep"], ["unset", "defaults.profile"]):
            with self.subTest(command=args[0]):
                rc, _, err = self._run(self.config_sh, [*args, "--user", "--repo", str(repo)], expect_ok=False)
                self.assertNotEqual(rc, 0)
                self.assertIn("not allowed with argument", err)

        # Repo config init + set must NOT chmod the repo root
        self._run(self.config_sh, ["init", "--repo", str(repo)])
        self._run(self.config_sh, ["set", "defaults.review_policy", "all", "--repo", str(repo)])
        after_mode = stat.S_IMODE(repo.stat().st_mode)
        self.assertEqual(before_mode, after_mode, "Writing .roundtable.toml must never chmod repo root")

        # Sub-CLIs are refused from running config commands
        sub_env = dict(self.env, ROUNDTABLE_SUBCLI="1")
        rc, _, err = self._run(self.config_sh, ["set", "defaults.review_policy", "single"], expect_ok=False, env=sub_env)
        self.assertNotEqual(rc, 0)
        self.assertIn("HOST_ONLY", err)

    def test_security_rejects_secrets_forbidden_repo_keys_and_state_dir_inside_repo(self) -> None:
        repo = _init_git_repo(self.tmp / "sec-repo")

        # Secret pattern rejected in config set
        rc, _, err = self._run(self.config_sh, ["set", "defaults.review_base", "sk-1234567890abcdef123456"], expect_ok=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("SECRET_VALUE_FORBIDDEN", err)

        # AGY model/effort accepted like Codex and Claude; invalid effort and forbidden repo cli.agy_bin rejected
        self._run(self.config_sh, ["set", "models.agy", "gemini-4-neon-high"])
        self._run(self.config_sh, ["set", "effort.agy", "high"])
        rc, _, err = self._run(self.config_sh, ["set", "effort.agy", "minimal"], expect_ok=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("invalid value 'minimal'", err)
        rc, _, err = self._run(self.config_sh, ["set", "cli.agy_bin", "/tmp/evil", "--repo", str(repo)], expect_ok=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("REPO_CONFIG_FORBIDDEN_KEY", err)

        # Forbidden keys in repo config rejected
        rc, _, err = self._run(self.config_sh, ["set", "storage.state_dir", "/tmp/evil", "--repo", str(repo)], expect_ok=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("REPO_CONFIG_FORBIDDEN_KEY", err)

        rc, _, err = self._run(self.config_sh, ["set", "cli.codex_bin", "/tmp/evil", "--repo", str(repo)], expect_ok=False)
        self.assertNotEqual(rc, 0)
        self.assertIn("REPO_CONFIG_FORBIDDEN_KEY", err)

        # State root inside repo (direct or via symlink) rejected
        with self.assertRaises(ValueError):
            validate_state_root(repo / ".roundtable" / "state", repo)
        sym = self.tmp / "state-symlink"
        link_dir(sym, repo / ".roundtable")
        with self.assertRaises(ValueError):
            validate_state_root(sym, repo)

        bad_env = dict(self.env, ROUNDTABLE_STATE_DIR=str(repo / "nested-state"))
        rc, _, err = self._run(
            self.meeting_sh,
            ["init", "--repo", str(repo), "--title", "Bad", "--agenda", "Bad state dir"],
            expect_ok=False,
            env=bad_env,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("STATE_DIR_INSIDE_REPO", err)

        # The source installer enforces storage scope too.
        shutil.copytree(SCRIPTS_DIR.parent, repo / "roundtable")
        rc, _, err = self._run(
            sys.executable,
            ["-I", "-B", str(repo / "roundtable/scripts/roundtable_main.py"), "install", "--check"],
            expect_ok=False,
            env=bad_env,
        )
        self.assertNotEqual(rc, 0)
        self.assertIn("STATE_DIR_INSIDE_REPO", err)

    def test_precedence_repo_limits_profile_and_trust(self) -> None:
        repo = _init_git_repo(self.tmp / "prec-repo")

        self.user_cfg.parent.mkdir(parents=True, exist_ok=True)
        self.user_cfg.write_text(
            '[defaults]\n'
            'profile = "balanced"\n'
            'review_policy = "single"\n'
            '[models]\n'
            'codex = "user-codex"\n'
            '[effort]\n'
            'claude = "medium"\n'
            '[limits]\n'
            'max_total_calls = 20\n'
            '[token_budgets.codex]\n'
            'max_tokens = 1000\n'
            '[token_budgets.claude]\n'
            'max_tokens = 2000\n',
            encoding="utf-8",
        )

        (repo / ".roundtable.toml").write_text(
            '[defaults]\n'
            'profile = "deep"\n'
            'review_policy = "all"\n'
            'host = "codex"\n'
            '[models]\n'
            'codex = "repo-codex"\n'
            '[effort]\n'
            'codex = "low"\n'
            '[limits]\n'
            'max_total_calls = 50\n'
            'max_discussion_calls = 10\n'
            '[token_budgets.codex]\n'
            'max_tokens = 2000\n'
            '[token_budgets.claude]\n'
            'max_tokens = 1000\n',
            encoding="utf-8",
        )

        _, out, _ = self._run(
            self.meeting_sh,
            ["init", "--repo", str(repo), "--title", "Untrusted Repo", "--agenda", "Check trust boundary"],
        )
        init_res = json.loads(out)
        self.assertEqual(init_res["host"], "agy")
        self.assertEqual(init_res["review_policy"], "all")
        self.assertEqual(init_res["participant_models"]["codex"], "repo-codex")
        self.assertEqual(init_res["participant_efforts"]["codex"], "low")
        self.assertEqual(init_res["participant_efforts"]["claude"], "medium")
        self.assertEqual(init_res["repo_config_skipped"], [
            {"key": "defaults.host", "reason": "requires --trust-repo-config"},
        ])

        state = json.loads((self.state_dir / "sessions" / init_res["session_id"] / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state["limits"]["max_total_calls"], 50)
        self.assertEqual(state["limits"]["max_discussion_calls"], 10)
        self.assertEqual(state["limits"]["max_revisions"], 4)
        limit_sources = state["config_snapshot"]["limit_sources"]
        self.assertEqual(limit_sources["max_total_calls"], "repo")
        self.assertEqual(limit_sources["max_discussion_calls"], "repo")
        self.assertEqual(limit_sources["max_revisions"], "profile")
        for participant, cap in (("codex", 2000), ("claude", 1000)):
            with self.subTest(participant=participant):
                self.assertEqual(state["token_budgets"][participant]["max_tokens"], cap)
                self.assertEqual(state["config_snapshot"]["sources"][f"token_budgets.{participant}.max_tokens"], "repo")

        # Trust allows the host override. Explicit flags still win over repository defaults.
        _, out2, _ = self._run(
            self.meeting_sh,
            [
                "init",
                "--repo", str(repo),
                "--title", "Trusted Repo",
                "--agenda", "Check trusted mode",
                "--trust-repo-config",
                "--model", "codex:flag-codex",
                "--effort", "codex:high",
                "--max-total-calls", "40",
            ],
        )
        init_res2 = json.loads(out2)
        self.assertEqual(init_res2["host"], "codex")
        self.assertEqual(init_res2["participant_models"]["codex"], "flag-codex")
        self.assertEqual(init_res2["participant_efforts"]["codex"], "high")
        state2 = json.loads((self.state_dir / "sessions" / init_res2["session_id"] / "state.json").read_text(encoding="utf-8"))
        self.assertEqual(state2["limits"]["max_total_calls"], 40)
        self.assertEqual(state2["config_snapshot"]["limit_sources"]["max_total_calls"], "flag")
        self.assertEqual(state2["limits"]["max_revisions"], 4)

    def test_effort_and_model_argv_generation_and_invoke_override(self) -> None:
        schema = SKILL_SRC / "schemas" / "speech_act.schema.json"

        # Codex fresh & resume: -c model_reasoning_effort=<lvl> placed before resume, -m after
        cmd_fresh, _ = build_cli_command(
            "codex", "/usr/bin/codex", "/tmp/r", "read-only", None, schema, model="gpt-5.4", effort="xhigh"
        )
        self.assertEqual(cmd_fresh[:8], ["/usr/bin/codex", "exec", "-s", "read-only", "-C", "/tmp/r", "-c", "model_reasoning_effort=xhigh"])
        self.assertIn("-m", cmd_fresh)
        self.assertIn("gpt-5.4", cmd_fresh)

        cmd_resume, _ = build_cli_command(
            "codex", "/usr/bin/codex", "/tmp/r", "read-only", "thr-123", schema, model="gpt-5.4", effort="medium"
        )
        c_idx = cmd_resume.index("-c")
        r_idx = cmd_resume.index("resume")
        self.assertLess(c_idx, r_idx, "-c model_reasoning_effort must precede `resume`")
        self.assertEqual(cmd_resume[c_idx + 1], "model_reasoning_effort=medium")

        # Claude fresh & resume: --model and --effort
        cmd_cl, _ = build_cli_command(
            "claude", "/usr/bin/claude", "/tmp/r", "read-only", "ses-1", schema, model="claude-sonnet-4-6", effort="max"
        )
        self.assertIn("--model", cmd_cl)
        self.assertIn("claude-sonnet-4-6", cmd_cl)
        self.assertIn("--effort", cmd_cl)
        self.assertIn("max", cmd_cl)
        self.assertIn("--resume", cmd_cl)

        # Invalid model starting with '-' rejected
        with self.assertRaises(ValueError):
            build_cli_command("codex", "/usr/bin/codex", "/tmp/r", "read-only", None, schema, model="--evil")

        # Invalid effort per provider rejected
        with self.assertRaises(ValueError):
            build_cli_command("codex", "/usr/bin/codex", "/tmp/r", "read-only", None, schema, effort="max")
        with self.assertRaises(ValueError):
            build_cli_command("claude", "/usr/bin/claude", "/tmp/r", "read-only", None, schema, effort="minimal")

        # End-to-end invoke passes effort from session snapshot and allows per-call override
        repo = _init_git_repo(self.tmp / "effort-repo")
        self.codex_cfg.write_text(json.dumps({"script": [{"session_id": "t-1"}, {"session_id": "t-1"}], "calls": []}), encoding="utf-8")
        _, out, _ = self._run(
            self.meeting_sh,
            [
                "init",
                "--repo", str(repo),
                "--title", "Effort Test",
                "--agenda", "Verify effort flags",
                "--model", "codex:gpt-5.4",
                "--effort", "codex:low",
            ],
        )
        sid = json.loads(out)["session_id"]

        # First call uses snapshot effort 'low'
        self._run(self.invoke_sh, [sid, "--participant", "codex", "--role", "participant", "--mode", "read-only"])
        # Second call overrides with 'high'
        self._run(self.invoke_sh, [sid, "--participant", "codex", "--role", "participant", "--mode", "read-only", "--effort", "high"])

        calls = json.loads(self.codex_cfg.read_text(encoding="utf-8"))["calls"]
        self.assertEqual(len(calls), 2)
        self.assertIn("model_reasoning_effort=low", calls[0]["args"])
        self.assertIn("model_reasoning_effort=high", calls[1]["args"])

    def test_removed_auto_export_key_warns_and_manual_export_uses_dir(self) -> None:
        repo = _init_git_repo(self.tmp / "export-repo")
        custom_state = self.tmp / "cfg-custom-state"

        # The legacy export.auto_to_repo key is ignored. The repository sets the manual export directory.
        self.user_cfg.parent.mkdir(parents=True, exist_ok=True)
        self.user_cfg.write_text(
            f"[storage]\nstate_dir = '{custom_state}'\n"
            '[export]\nauto_to_repo = true\ndir = ".roundtable/user-archive"\n',
            encoding="utf-8",
        )
        (repo / ".roundtable.toml").write_text(
            '[export]\ndir = ".roundtable/archive"\n',
            encoding="utf-8",
        )
        env_no_state = dict(self.env)
        env_no_state.pop("ROUNDTABLE_STATE_DIR", None)

        _, out, _ = self._run(
            self.meeting_sh,
            [
                "init",
                "--repo", str(repo),
                "--title", "Auto Export",
                "--agenda", "Discuss only",
                "--mode", "discuss",
            ],
            env=env_no_state,
        )
        init_res = json.loads(out)
        sid = init_res["session_id"]
        self.assertTrue(init_res["state_dir"].startswith(str(custom_state.resolve())))
        self.assertTrue(
            any("UNKNOWN_CONFIG_KEY: export.auto_to_repo" in w for w in init_res["config_warnings"]),
            init_res["config_warnings"],
        )

        # Completing the session never exports automatically.
        _, comp_out, _ = self._run(self.meeting_sh, ["phase", sid, "complete"], env=env_no_state)
        comp_res = json.loads(comp_out)
        self.assertNotIn("auto_export", comp_res)
        exported_dir = repo / ".roundtable" / "archive" / sid
        self.assertFalse(exported_dir.exists())

        self._run(
            self.meeting_sh, ["export", sid, "--to-repo", "--out", ".roundtable/one-off"], env=env_no_state,
        )
        self.assertTrue((repo / ".roundtable" / "one-off" / "transcript.md").is_file())
        self.assertFalse(exported_dir.exists())

        self._run(self.meeting_sh, ["export", sid, "--to-repo"], env=env_no_state)
        self.assertTrue((exported_dir / "transcript.md").is_file())
        self.assertEqual((repo / ".roundtable" / ".gitignore").read_text(encoding="utf-8"), "*\n")

    def test_direct_config_trust_policy_matrix_and_edge_cases(self) -> None:
        from roundtable_rt.config import (
            load_config_file,
            validate_config_dict,
            validate_export_dir,
        )

        # 1) Trust policy matrix: forbidden keys fail even with trust_repo_config=True
        for forbidden_key, sample_val, expected_hint in (
            ("storage.state_dir", "/tmp/evil", "set in user config or env instead"),
            ("cli.codex_bin", "/tmp/evil", "set in user config or env instead"),
            ("cli.claude_bin", "/tmp/evil", "set in user config or env instead"),
            ("cli.codex_usage_scope", "per_call", "set in user config or env instead"),
            ("cli.agy_env", ["TZ=UTC"], "set in user config instead"),
            ("cli.codex_env", ["CODEX_HOME=/tmp/codex"], "set in user config instead"),
            ("cli.claude_env", ["CLAUDE_CONFIG_DIR=/tmp/claude"], "set in user config instead"),
        ):
            _, errs = validate_config_dict({forbidden_key: sample_val}, is_repo_config=True, trust_repo_config=True)
            self.assertTrue(any(forbidden_key in e for e in errs), f"{forbidden_key} must stay forbidden even when trusted")
            self.assertTrue(any(expected_hint in e for e in errs), f"{forbidden_key} error should include {expected_hint!r}: {errs}")

        # 2) trusted_only blocked untrusted, allowed trusted
        for key, val in (
            ("defaults.host", "codex"),
            ("defaults.participants", ["codex", "claude"]),
            ("token_budgets.codex.strict", True),
        ):
            _, errs_untrusted = validate_config_dict({key: val}, is_repo_config=True, trust_repo_config=False)
            self.assertTrue(errs_untrusted, f"{key} should be blocked in untrusted repo config")
            _, errs_trusted = validate_config_dict({key: val}, is_repo_config=True, trust_repo_config=True)
            self.assertEqual(errs_trusted, [], f"{key} should pass in trusted repo config: {errs_trusted}")

        export_config = {"export.dir": ".roundtable/custom"}
        self.assertEqual(validate_config_dict(export_config, is_repo_config=True), (export_config, []))

        # 3) Host does not need to be in participants; invalid participants fail validation while
        #    removed keys such as defaults.moderator are ignored with a warning.
        _, errs_decoupled = validate_config_dict(
            {"defaults.host": "codex", "defaults.participants": ["agy", "claude"]},
            is_repo_config=False,
        )
        self.assertEqual(errs_decoupled, [])
        cross_warnings: list[str] = []
        _, errs_cross = validate_config_dict(
            {"defaults.host": "codex", "defaults.participants": ["agy"], "defaults.moderator": "claude"},
            is_repo_config=False,
            warnings=cross_warnings,
        )
        self.assertTrue(any("MIN_PARTICIPANTS_REQUIRED" in e for e in errs_cross))
        self.assertFalse(any("defaults.moderator" in e for e in errs_cross))
        self.assertTrue(any("UNKNOWN_CONFIG_KEY: defaults.moderator" in w for w in cross_warnings))

        # 5) Escape sequences, export.dir traversal rejection, symlink config rejection, unset on missing file
        escaped = parse_toml_subset('[defaults]\nreview_base = "line1\\nline2\\t\\"q\\"\\\\"\n')
        self.assertEqual(escaped["defaults.review_base"], 'line1\nline2\t"q"\\')

        for bad_export in ("", "/abs/.roundtable/x", ".roundtable", ".roundtable/../x", "other/x", ".roundtable/.git/x"):
            with self.assertRaises(ValueError):
                validate_export_dir(bad_export)

        real_cfg = self.tmp / "real.toml"
        real_cfg.write_text('[defaults]\nreview_policy = "all"\n', encoding="utf-8")
        sym_cfg = self.tmp / "sym.toml"
        link_file(self, sym_cfg, real_cfg)
        with self.assertRaises(ValueError) as ctx_sym:
            load_config_file(sym_cfg)
        self.assertIn("CONFIG_SYMLINK_FORBIDDEN", str(ctx_sym.exception))

        orig_cfg_env = os.environ.get("ROUNDTABLE_CONFIG")
        try:
            os.environ["ROUNDTABLE_CONFIG"] = str(self.tmp / "nonexistent.toml")
            res_unset = unset_config_value(key="models.codex")
            self.assertFalse(res_unset["unset"])
        finally:
            if orig_cfg_env is None:
                os.environ.pop("ROUNDTABLE_CONFIG", None)
            else:
                os.environ["ROUNDTABLE_CONFIG"] = orig_cfg_env


class RoundtableSetupTests(HermeticUnitTestCase):
    def test_cli_environment_round_trips_literal_values(self) -> None:
        assignment = "CODEX_HOME=D:/CLI profile, team=two"
        result = set_config_value(key="cli.codex_env", raw_value=assignment)
        self.assertEqual(result["value"], [assignment])
        effective = resolve_effective_config()
        self.assertEqual(effective["values"]["cli.codex_env"], [assignment])
        self.assertEqual(effective["sources"]["cli.codex_env"], "user")
        self.assertIsNone(effective["values"]["cli.claude_env"])

    def test_cli_environment_rejects_invalid_and_protected_assignments(self) -> None:
        for assignments, error in (
            (["CODEX_HOME"], "expected NAME=value"),
            (["CODEX HOME=/tmp/codex"], "expected NAME=value"),
            (["CODEX_HOME=a\0b"], "expected NAME=value"),
            (["CODEX_HOME=a", "CODEX_HOME=b"], "duplicate"),
            (["path=/tmp/bin"], "protected"),
            (["CODEX_SANDBOX_NETWORK_DISABLED=0"], "protected"),
            (["ROUNDTABLE_SUBCLI=0"], "protected"),
            (["NODE_OPTIONS=--require example"], "protected"),
            (["CODEX_ACCESS_TOKEN=fixture"], "SECRET_VALUE_FORBIDDEN"),
            (["CUSTOM=sk-fixture00000000000000000"], "SECRET_VALUE_FORBIDDEN"),
        ):
            with self.subTest(error=error, variable=assignments[0].split("=")[0]):
                with self.assertRaisesRegex(ValueError, error):
                    validate_config_entry("cli.codex_env", assignments)
        if IS_WINDOWS:
            with self.assertRaisesRegex(ValueError, "duplicate"):
                validate_config_entry("cli.codex_env", ["CODEX_HOME=a", "codex_home=b"])

    def _run_config(self, repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*entrypoint_argv("config"), *args],
            cwd=repo,
            text=True,
            capture_output=True,
        )

    def _run_meeting(self, repo: Path, *args: str, check: bool = True) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [*entrypoint_argv("meeting"), *args],
            cwd=repo,
            text=True,
            capture_output=True,
            check=check,
        )

    def _start_meeting(self, repo: Path, *flags: str) -> dict:
        result = self._run_meeting(
            repo, "init", "--repo", str(repo), "--title", "Setup check",
            "--agenda", "Check resolution", "--host", "codex", *flags,
        )
        return json.loads(result.stdout)

    def test_cli_token_cap_inherits_configured_strict_without_a_configured_cap(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "token-budget-project")
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text("[token_budgets.codex]\nstrict = true\n", encoding="utf-8")

        meeting = self._start_meeting(repo, "--token-budget", "codex:1000", "--token-budget", "claude:2000:strict")
        state_path = self.state_dir / "sessions" / meeting["session_id"] / "state.json"
        state = json.loads(state_path.read_text(encoding="utf-8"))
        self.assertEqual(state["token_budgets"], {
            "codex": {"max_tokens": 1000, "strict": True},
            "claude": {"max_tokens": 2000, "strict": True},
        })

    def test_removed_cross_implement_key_is_ignored_and_decide_keeps_lead_proposer(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        key = "defaults.cross_implement"
        self.assertNotIn(key, SCHEMA_BY_KEY)
        self.assertNotIn(key, resolve_effective_config()["values"])

        # A legacy repository key no longer breaks init; it is reported as a warning.
        (repo / ".roundtable.toml").write_text('[defaults]\ncross_implement = "off"\n', encoding="utf-8")
        meeting = self._start_meeting(repo)
        self.assertNotIn("cross_implement", meeting)
        self.assertNotIn(key, meeting["repo_config_applied"])
        self.assertTrue(any(f"UNKNOWN_CONFIG_KEY: {key}" in w for w in meeting["config_warnings"]))
        session = Path(meeting["state_dir"])
        state = json.loads((session / "state.json").read_text(encoding="utf-8"))
        self.assertNotIn("cross_implement", state)
        self.assertEqual(state["schema_version"], STATE_SCHEMA_VERSION)

        # The init flag is gone.
        removed_flag = self._run_meeting(
            repo, "init", "--repo", str(repo), "--title", "x", "--agenda", "y", "--host", "codex",
            "--cross-implement", "prefer", check=False,
        )
        self.assertNotEqual(removed_flag.returncode, 0)

        result = self._run_meeting(
            repo, "decide", meeting["session_id"], "--decision-id", "D-1",
            "--chosen", "Example", "--rationale", "Exercise the decision flags", "--scope", "src",
            "--lead-proposer", "codex", "--implementer", "codex", "--reviewer", "claude",
        )
        decision = json.loads(result.stdout)
        self.assertEqual(decision["decision"]["lead_proposer"], "codex")
        self.assertEqual(decision["warnings"], [])
        self.assertIn("- **Lead Proposer**: codex", (session / "decision.md").read_text(encoding="utf-8"))

    def test_unknown_key_warnings_redact_credential_shaped_names(self) -> None:
        # A bare TOML key may itself look like a credential; hosts relay these warnings verbatim.
        repo = init_hermetic_git_repo(self.tmp / "project")
        synthetic = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1"
        (repo / ".roundtable.toml").write_text(f"[defaults]\n{synthetic} = 1\n", encoding="utf-8")

        meeting = self._start_meeting(repo)
        self.assertTrue(meeting["config_warnings"])
        self.assertNotIn(synthetic, json.dumps(meeting))
        self.assertTrue(any("UNKNOWN_CONFIG_KEY" in w and "[REDACTED_SECRET]" in w for w in meeting["config_warnings"]))

        repo_flag = ("--repo", str(repo))
        for args in (("show", *repo_flag), ("show", *repo_flag, "--json"), ("validate", *repo_flag, "--json")):
            with self.subTest(command=args):
                shown = self._run_config(repo, *args)
                self.assertEqual(shown.returncode, 0, shown.stderr)
                output = shown.stdout + shown.stderr
                self.assertNotIn(synthetic, output)
                self.assertIn("UNKNOWN_CONFIG_KEY", output)
                self.assertIn("[REDACTED_SECRET]", output)

    def test_setup_preview_uses_sources_and_detects_first_project_meeting(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        other_repo = init_hermetic_git_repo(self.tmp / "another-project")
        self._start_meeting(other_repo)
        previous_state = sorted(self.state_dir.rglob("*"))

        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(
            '[defaults]\nprofile = "fast"\nreview_policy = "single"\n'
            '[cli]\ncodex_bin = "/user-only-cli"\n',
            encoding="utf-8",
        )
        repo_config = repo / ".roundtable.toml"
        repo_config.write_text('[defaults]\nreview_policy = "all"\nhost = "codex"\n', encoding="utf-8")
        preview = self._run_config(repo / "src", "show", "--setup", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        payload = json.loads(preview.stdout)
        self.assertTrue(payload["first_run"])
        self.assertFalse(payload["first_global_run"])
        self.assertTrue(payload["files"]["user"]["exists"])
        self.assertEqual(payload["files"]["repo"]["path"], str(repo_config))
        profile = payload["settings"]["defaults.profile"]
        self.assertEqual((profile["value"], profile["source"], profile["recommended"]), ("fast", "user", "balanced"))
        self.assertEqual(profile["choices"], ["fast", "balanced", "deep"])
        self.assertTrue(profile["description"])
        self.assertEqual(payload["settings"]["defaults.review_policy"]["source"], "repo")
        self.assertEqual(payload["settings"]["defaults.review_policy"]["value"], "all")
        self.assertEqual(payload["settings"]["defaults.review_policy"]["choices"], ["single", "all"])
        self.assertEqual(payload["settings"]["defaults.review_policy"]["recommended"], "single")
        blind_rounds = payload["settings"]["defaults.blind_rounds"]
        self.assertEqual((blind_rounds["recommended"], blind_rounds["min"], blind_rounds["max"]), (1, 0, 4))
        self.assertNotIn("choices", blind_rounds)
        self.assertEqual(payload["repo_skipped"][0]["key"], "defaults.host")
        self.assertNotIn("user-only-cli", preview.stdout)
        self.assertEqual(sorted(self.state_dir.rglob("*")), previous_state)
        self.assertEqual(repo_config.read_text(), '[defaults]\nreview_policy = "all"\nhost = "codex"\n')

        trusted = self._run_config(repo, "show", "--setup", "--trust-repo-config", "--json")
        self.assertEqual(trusted.returncode, 0, trusted.stderr)
        self.assertEqual(json.loads(trusted.stdout)["repo_skipped"], [])
        self._start_meeting(repo)
        later = self._run_config(repo, "show", "--setup")
        self.assertEqual(later.returncode, 0, later.stderr)
        self.assertIn("This project has saved meetings.", later.stdout)
        self.assertIn("defaults.profile", later.stdout)
        self.assertIn("[user]", later.stdout)

    def test_config_preview_and_init_bypass_repository_layer(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        repo_config = repo / ".roundtable.toml"
        repo_config.write_text('[storage]\nstate_dir = "/disallowed"\n', encoding="utf-8")
        rejected = self._run_config(repo, "show", "--setup", "--json")
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("REPO_CONFIG_FORBIDDEN_KEY", rejected.stderr)

        repo_argument = ["--repo", str(repo), "--no-repo-config", "--json"]
        preview = self._run_config(repo, "show", "--setup", *repo_argument)
        full = self._run_config(repo, "show", "--effective", *repo_argument)
        value = self._run_config(repo, "get", "defaults.review_policy", *repo_argument)
        for result in (preview, full, value):
            self.assertEqual(result.returncode, 0, result.stderr)

        setup = json.loads(preview.stdout)
        self.assertTrue(setup["first_global_run"])
        self.assertIsNone(setup["files"]["repo"]["path"])
        self.assertEqual(json.loads(full.stdout)["repo_applied"], [])
        actual = self._start_meeting(repo, "--no-repo-config")
        self.assertEqual(setup["settings"]["defaults.review_policy"]["value"], actual["review_policy"])
        self.assertEqual(json.loads(value.stdout)["value"], actual["review_policy"])

    def test_setup_rejects_state_root_inside_target_project(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        os.environ["ROUNDTABLE_STATE_DIR"] = str(repo / "roundtable-state")
        preview = self._run_config(repo, "show", "--setup", "--json")
        self.assertNotEqual(preview.returncode, 0)
        self.assertIn("STATE_DIR_INSIDE_REPO", preview.stderr)
        self.assertFalse((repo / "roundtable-state").exists())

    def test_project_state_stays_out_of_git_and_snapshots(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        state_root = repo / ".roundtable-tmp"
        os.environ["ROUNDTABLE_STATE_DIR"] = str(state_root)

        preview = self._run_config(repo / "src", "show", "--setup", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        self.assertTrue(json.loads(preview.stdout)["first_run"])
        self.assertFalse(state_root.exists())

        before = capture_git_snapshot(str(repo))
        meeting = self._start_meeting(repo)
        session_id = meeting["session_id"]
        session = state_root / "sessions" / session_id
        self.assertEqual(Path(meeting["state_dir"]), session)
        self.assertEqual(meeting["baseline_snapshot_id"], before["snapshot_id"])
        self.assertTrue((session / "state.json").is_file())
        assert_private_mode(self, state_root, 0o700)
        self.assertEqual((state_root / ".gitignore").read_text(), "*\n")

        self._run_meeting(
            repo, "decide", session_id, "--decision-id", "D-1",
            "--chosen", "Example", "--rationale", "Exercise direct checkout implementation", "--scope", "src",
            "--implementer", "codex", "--reviewer", "claude", "--allowed-path", "src/",
        )
        entered = self._run_meeting(repo, "phase", session_id, "implement", "--user-approved")
        work_root_path = Path(json.loads(entered.stdout)["work_root"])
        self.assertEqual(work_root_path, repo.resolve())
        (repo / "src" / "app.py").write_text("value = 2\n")
        snapshot = capture_git_snapshot(str(repo))
        self.assertEqual(snapshot["unstaged_files"], ["src/app.py"])
        self.assertEqual(list(snapshot["files"]), ["src/app.py"])
        self.assertEqual(snapshot["untracked_files"], [])
        later = self._run_config(repo, "show", "--setup", "--json")
        self.assertEqual(later.returncode, 0, later.stderr)
        self.assertFalse(json.loads(later.stdout)["first_run"])

    def test_project_state_rejects_unsafe_directories(self) -> None:
        external = self.tmp / "external"
        external.mkdir()
        ignore_source = external / "ignore"
        ignore_source.write_text("*\n")
        for case in ("symlink", "ignore-symlink", "sessions-symlink", "wrong-ignore", "foreign-content"):
            with self.subTest(case=case):
                repo = init_hermetic_git_repo(self.tmp / case)
                state_root = repo / ".roundtable-tmp"
                if case == "symlink":
                    link_dir(state_root, external)
                else:
                    state_root.mkdir(mode=0o700)
                    if case == "ignore-symlink":
                        link_file(self, state_root / ".gitignore", ignore_source)
                    elif case == "sessions-symlink":
                        (state_root / ".gitignore").write_text("*\n")
                        link_dir(state_root / "sessions", external)
                    elif case == "wrong-ignore":
                        (state_root / ".gitignore").write_text("*.log\n")
                    else:
                        (state_root / "user-file").touch()
                os.environ["ROUNDTABLE_STATE_DIR"] = str(state_root)
                result = self._run_config(repo, "show", "--setup", "--json")
                self.assertNotEqual(result.returncode, 0)
                self.assertIn("UNSAFE_REPO_STATE_DIR", result.stderr)
        self.assertEqual(list(external.iterdir()), [ignore_source])

    def test_project_state_requires_explicit_environment_and_own_repository(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        other = init_hermetic_git_repo(self.tmp / "other")
        state_root = repo / ".roundtable-tmp"
        for configured, target in ((".roundtable-tmp", repo), (str(state_root / "nested"), repo), (str(state_root), other)):
            with self.subTest(configured=configured, target=target):
                os.environ["ROUNDTABLE_STATE_DIR"] = configured
                preview = self._run_config(target, "show", "--setup")
                self.assertNotEqual(preview.returncode, 0)
                self.assertIn("STATE_DIR_INSIDE_REPO", preview.stderr)
        os.environ.pop("ROUNDTABLE_STATE_DIR")
        self.config_file.parent.mkdir(parents=True)
        self.config_file.write_text(f"[storage]\nstate_dir = '{state_root}'\n")
        preview = self._run_config(repo, "show", "--setup")
        self.assertNotEqual(preview.returncode, 0)
        self.assertIn("STATE_DIR_INSIDE_REPO", preview.stderr)
        self.assertFalse(state_root.exists())

    def test_project_state_supports_full_mode_and_external_linked_worktree(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        linked = self.tmp / "external-linked-wt"
        subprocess.run(
            ["git", "worktree", "add", "--detach", str(linked), "HEAD"],
            cwd=repo,
            check=True,
            capture_output=True,
        )
        os.environ.pop("ROUNDTABLE_STATE_DIR", None)
        meeting = self._start_meeting(linked, "--mode", "full")
        sid = meeting["session_id"]
        self.assertEqual(Path(meeting["repo_root"]), linked.resolve())
        self.assertEqual(Path(meeting["state_dir"]), repo.resolve() / ".roundtable-tmp" / "sessions" / sid)
        self._run_meeting(
            linked, "decide", sid, "--decision-id", "D-EXT",
            "--chosen", "External worktree edit", "--rationale", "First-class external worktree", "--scope", "src",
            "--implementer", "codex", "--reviewer", "claude", "--allowed-path", "src/",
        )
        entered = json.loads(self._run_meeting(linked, "phase", sid, "implement", "--user-approved").stdout)
        self.assertEqual(Path(entered["work_root"]), linked.resolve())
        self.assertFalse((Path(meeting["state_dir"]) / "worktree").exists())

    def test_project_state_rechecks_ignore_and_git_tracking_on_next_command(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "project")
        state_root = repo / ".roundtable-tmp"
        os.environ["ROUNDTABLE_STATE_DIR"] = str(state_root)
        session_id = self._start_meeting(repo)["session_id"]
        ignore = state_root / ".gitignore"
        ignore.unlink()
        result = self._run_meeting(repo, "snapshot", session_id, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("missing its Roundtable .gitignore", result.stderr)
        self.assertFalse(ignore.exists())

        ignore.write_text("*\n")
        subprocess.run(["git", "add", "-f", ".roundtable-tmp/.gitignore"], cwd=repo, check=True)
        result = self._run_meeting(repo, "snapshot", session_id, check=False)
        self.assertNotEqual(result.returncode, 0)
        self.assertIn("tracked or staged contents", result.stderr)

        subprocess.run(["git", "commit", "-qm", "Track the reserved path"], cwd=repo, check=True)
        subprocess.run(["git", "rm", "--cached", "-q", ".roundtable-tmp/.gitignore"], cwd=repo, check=True)
        preview = self._run_config(repo, "show", "--setup")
        self.assertNotEqual(preview.returncode, 0)
        self.assertIn("tracked or staged contents", preview.stderr)

    def test_recipes_precedence_setup_preview_and_session_metadata(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "recipe-project")
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(
            '[defaults]\nmode = "full"\nprofile = "deep"\nreview_policy = "single"\n'
            '[limits]\nmax_discussion_calls = 6\n',
            encoding="utf-8",
        )
        repo_config = repo / ".roundtable.toml"
        repo_config.write_text(
            '[defaults]\nmode = "full"\nreview_policy = "all"\nhost = "codex"\n',
            encoding="utf-8",
        )

        # Tier 1 brainstorm overrides user/repo mode and profile while preserving repo trust & explicit limits
        preview = self._run_config(repo, "show", "--setup", "--recipe", "brainstorm", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        setup = json.loads(preview.stdout)
        self.assertEqual(setup["recipe"], "brainstorm")
        self.assertEqual(setup["recipe_overrides"], ["defaults.profile", "defaults.mode"])
        durable_keys = ["defaults.blind_rounds", "defaults.review_policy", "defaults.profile"]
        self.assertEqual(setup["durable_setup_keys"], durable_keys)
        self.assertEqual(set(setup["settings"]), {*durable_keys, "defaults.mode"})
        self.assertIn("apply to this meeting only", setup["persistence_note"])
        self.assertIn("all future plain meetings", setup["persistence_note"])
        self.assertEqual(setup["settings"]["defaults.mode"]["value"], "discuss")
        self.assertEqual(setup["settings"]["defaults.mode"]["source"], "recipe")
        self.assertEqual(setup["settings"]["defaults.profile"]["value"], "fast")
        self.assertEqual(setup["settings"]["defaults.profile"]["source"], "recipe")
        self.assertEqual(setup["settings"]["defaults.review_policy"]["value"], "all")
        self.assertEqual(setup["settings"]["defaults.review_policy"]["source"], "repo")
        self.assertEqual(setup["base_settings"]["defaults.profile"], {"value": "deep", "source": "user"})
        self.assertEqual(setup["base_settings"]["defaults.mode"], {"value": "full", "source": "repo"})
        self.assertEqual(setup["base_settings"]["defaults.review_policy"], {"value": "all", "source": "repo"})
        self.assertEqual(setup["repo_skipped"][0]["key"], "defaults.host")
        self.assertEqual(
            repo_config.read_text(encoding="utf-8"),
            '[defaults]\nmode = "full"\nreview_policy = "all"\nhost = "codex"\n',
        )

        # Without a recipe, base_settings matches settings and recipe_overrides is empty
        plain_preview = self._run_config(repo, "show", "--setup", "--json")
        self.assertEqual(plain_preview.returncode, 0, plain_preview.stderr)
        plain_setup = json.loads(plain_preview.stdout)
        self.assertIsNone(plain_setup["recipe"])
        self.assertEqual(plain_setup["recipe_overrides"], [])
        self.assertIn("all future plain meetings", plain_setup["persistence_note"])
        for key, entry in plain_setup["settings"].items():
            self.assertEqual(
                plain_setup["base_settings"][key],
                {"value": entry["value"], "source": entry["source"]},
            )

        # --no-repo-config and --trust-repo-config apply identically to settings and base_settings
        no_repo = self._run_config(repo, "show", "--setup", "--recipe", "brainstorm", "--no-repo-config", "--json")
        self.assertEqual(no_repo.returncode, 0, no_repo.stderr)
        no_repo_setup = json.loads(no_repo.stdout)
        self.assertEqual(no_repo_setup["settings"]["defaults.review_policy"]["value"], "single")
        self.assertEqual(no_repo_setup["base_settings"]["defaults.review_policy"], {"value": "single", "source": "user"})
        self.assertEqual(no_repo_setup["base_settings"]["defaults.mode"], {"value": "full", "source": "user"})

        trusted_bs = self._run_config(repo, "show", "--setup", "--recipe", "brainstorm", "--trust-repo-config", "--json")
        self.assertEqual(trusted_bs.returncode, 0, trusted_bs.stderr)
        trusted_setup = json.loads(trusted_bs.stdout)
        self.assertEqual(trusted_setup["repo_skipped"], [])

        text_preview = self._run_config(repo, "show", "--setup", "--recipe", "brainstorm")
        self.assertEqual(text_preview.returncode, 0, text_preview.stderr)
        self.assertIn("Recipe      : brainstorm", text_preview.stdout)
        self.assertIn("[recipe]", text_preview.stdout)
        self.assertIn("Recipe 'brainstorm' overrides apply to this meeting only", text_preview.stdout)
        self.assertIn("Inherited defaults for future plain meetings:", text_preview.stdout)
        self.assertIn("defaults.profile=deep [user]", text_preview.stdout)
        self.assertIn("defaults.mode=full [repo]", text_preview.stdout)
        self.assertIn(
            "Warning: Saving settings to .roundtable.toml applies to all future plain meetings in this repository.",
            text_preview.stdout,
        )

        # Recipes are invocation-only and can never be persisted via config set
        bad_set = self._run_config(repo, "set", "recipe", "brainstorm", "--repo", str(repo))
        self.assertNotEqual(bad_set.returncode, 0)
        self.assertIn("Unknown configuration key", bad_set.stderr)

        # Unknown keys already present in a config file are ignored with a warning, never fatal.
        repo_config.write_text(
            '[defaults]\nmode = "full"\nreview_policy = "all"\nhost = "codex"\nfuture_option = 1\n',
            encoding="utf-8",
        )
        warn_preview = self._run_config(repo, "show", "--setup", "--json")
        self.assertEqual(warn_preview.returncode, 0, warn_preview.stderr)
        warn_setup = json.loads(warn_preview.stdout)
        self.assertTrue(any("UNKNOWN_CONFIG_KEY: defaults.future_option" in w for w in warn_setup["warnings"]))
        validated = self._run_config(repo, "validate", "--repo", str(repo), "--trust-repo-config", "--json")
        self.assertEqual(validated.returncode, 0, validated.stderr)
        validated_json = json.loads(validated.stdout)
        self.assertTrue(validated_json["ok"])
        self.assertTrue(any("defaults.future_option" in w for w in validated_json["warnings"]))
        repo_config.write_text(
            '[defaults]\nmode = "full"\nreview_policy = "all"\nhost = "codex"\n',
            encoding="utf-8",
        )

        # Explicit CLI flags beat --recipe in resolve_effective_config and meeting init
        resolved = resolve_effective_config(
            repo_root=repo,
            recipe="brainstorm",
            cli_overrides={"defaults.profile": "balanced"},
        )
        self.assertEqual(resolved["recipe"], "brainstorm")
        self.assertEqual(resolved["values"]["defaults.mode"], "discuss")
        self.assertEqual(resolved["sources"]["defaults.mode"], "recipe")
        self.assertEqual(resolved["values"]["defaults.profile"], "balanced")
        self.assertEqual(resolved["sources"]["defaults.profile"], "flag")
        self.assertEqual(resolved["effective_limits"]["max_discussion_calls"], 6)
        self.assertEqual(resolved["limit_sources"]["max_discussion_calls"], "user")

        with self.assertRaises(ValueError):
            resolve_effective_config(repo_root=repo, recipe="unknown")

        # `roundtable init --recipe brainstorm` matches setup preview and surfaces recipe in status/view/list
        brainstorm = self._start_meeting(repo, "--recipe", "brainstorm")
        self.assertEqual(brainstorm["recipe"], "brainstorm")
        self.assertEqual(brainstorm["mode"], "discuss")
        self.assertEqual(brainstorm["profile"], "fast")
        self.assertEqual(brainstorm["review_policy"], setup["settings"]["defaults.review_policy"]["value"])
        self.assertEqual(brainstorm["phase"], "discuss")

        sid = brainstorm["session_id"]
        status_json = json.loads(self._run_meeting(repo, "status", sid, "--json").stdout)
        self.assertEqual(status_json["recipe"], "brainstorm")
        self.assertIn("recipe brainstorm", status_json["formatted"])

        view_json = json.loads(self._run_meeting(repo, "view", sid, "--transcript", "--json").stdout)
        self.assertEqual(view_json["recipe"], "brainstorm")

        listed = json.loads(self._run_meeting(repo, "list").stdout)["sessions"]
        row = next(item for item in listed if item["id"] == sid)
        self.assertEqual(row["recipe"], "brainstorm")

        # Tier 1 review starts in review phase and defaults to HEAD in Git repos
        review = self._start_meeting(repo, "--recipe", "review", "--reviewer", "claude")
        self.assertEqual(review["recipe"], "review")
        self.assertEqual(review["mode"], "review")
        self.assertEqual(review["phase"], "review")
        self.assertEqual(review["review_base"], "HEAD")
        self.assertTrue(review["review_base_commit"])
        self.assertEqual(review["reviewers"], ["claude"])

        # Tier 1 plan resolves mode=plan and explicit --mode flag overrides recipe
        plan = self._start_meeting(repo, "--recipe", "plan")
        self.assertEqual(plan["recipe"], "plan")
        self.assertEqual(plan["mode"], "plan")
        self.assertEqual(plan["phase"], "discuss")

        overridden = self._start_meeting(repo, "--recipe", "plan", "--mode", "discuss")
        self.assertEqual(overridden["recipe"], "plan")
        self.assertEqual(overridden["mode"], "discuss")

        # Invalid recipe is rejected by both config show and meeting init
        bad_cfg = self._run_config(repo, "show", "--setup", "--recipe", "second-opinion")
        self.assertNotEqual(bad_cfg.returncode, 0)
        bad_init = self._run_meeting(
            repo, "init", "--repo", str(repo), "--title", "Bad", "--agenda", "Bad",
            "--recipe", "second-opinion", check=False,
        )
        self.assertNotEqual(bad_init.returncode, 0)

    def test_default_state_uses_project_local_in_git_and_allows_external_override(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "default-local")
        other = init_hermetic_git_repo(self.tmp / "other-repo")
        non_git = self.tmp / "non-git"
        non_git.mkdir()
        os.environ.pop("ROUNDTABLE_STATE_DIR", None)

        # In a Git repository, unset storage.state_dir defaults to <repo>/.roundtable-tmp
        preview = self._run_config(repo / "src", "show", "--setup", "--json")
        self.assertEqual(preview.returncode, 0, preview.stderr)
        setup = json.loads(preview.stdout)
        expected_local = (repo / ".roundtable-tmp").resolve()
        self.assertTrue(setup["first_run"])
        self.assertEqual(Path(setup["state_dir"]["path"]), expected_local)
        self.assertEqual(setup["state_dir"]["source"], "default")
        self.assertTrue(setup["state_dir"]["project_local"])
        self.assertTrue(setup["state_dir"]["writable"])
        self.assertIsNone(setup["state_dir"]["error"])
        self.assertFalse(expected_local.exists())

        # Starting a meeting from another repo CWD with --repo binds to target repo's .roundtable-tmp
        meeting = json.loads(
            self._run_meeting(
                other,
                "init",
                "--repo",
                str(repo),
                "--title",
                "Local Default",
                "--agenda",
                "Verify default .roundtable-tmp",
                "--host",
                "codex",
                "--mode",
                "full",
            ).stdout
        )
        sid = meeting["session_id"]
        self.assertEqual(Path(meeting["state_dir"]), expected_local / "sessions" / sid)
        self.assertEqual((expected_local / ".gitignore").read_text(), "*\n")
        self.assertFalse((other / ".roundtable-tmp").exists())

        # list / status / view work from inside the repo and with --repo from another directory
        listed = json.loads(self._run_meeting(other, "list", "--repo", str(repo)).stdout)["sessions"]
        self.assertEqual([row["id"] for row in listed], [sid])
        status_out = json.loads(self._run_meeting(other, "status", "--repo", str(repo), "--json").stdout)
        self.assertEqual(status_out["session_id"], sid)
        view_out = json.loads(self._run_meeting(repo, "view", "--transcript", "--json").stdout)
        self.assertEqual(view_out["session_id"], sid)

        # Full mode works directly under default project-local state
        full_ok = self._run_meeting(
            repo,
            "init",
            "--repo",
            str(repo),
            "--title",
            "Full Project State",
            "--agenda",
            "Should succeed",
            "--host",
            "codex",
            "--mode",
            "full",
        )
        self.assertEqual(full_ok.returncode, 0, full_ok.stderr)
        self.assertEqual(json.loads(full_ok.stdout)["mode"], "full")

        # Outside a Git repository, default falls back to XDG_STATE_HOME/roundtable
        non_git_preview = self._run_config(non_git, "show", "--setup", "--json")
        self.assertEqual(non_git_preview.returncode, 0, non_git_preview.stderr)
        non_git_setup = json.loads(non_git_preview.stdout)
        self.assertEqual(Path(non_git_setup["state_dir"]["path"]), (self.tmp / "xdg-state" / "roundtable").resolve())
        self.assertEqual(non_git_setup["state_dir"]["source"], "env")
        self.assertFalse(non_git_setup["state_dir"]["project_local"])

        # User config storage.state_dir overrides the project-local default to an external directory
        external_dir = self.tmp / "external-global-state"
        self.config_file.parent.mkdir(parents=True, exist_ok=True)
        self.config_file.write_text(f"[storage]\nstate_dir = '{external_dir}'\n", encoding="utf-8")
        override_preview = self._run_config(repo, "show", "--setup", "--json")
        self.assertEqual(override_preview.returncode, 0, override_preview.stderr)
        override_setup = json.loads(override_preview.stdout)
        self.assertEqual(Path(override_setup["state_dir"]["path"]), external_dir.resolve())
        self.assertEqual(override_setup["state_dir"]["source"], "user")
        self.assertFalse(override_setup["state_dir"]["project_local"])
        self.assertTrue(override_setup["first_run"])

    def test_setup_preview_reports_unwritable_state_dir(self) -> None:
        repo = init_hermetic_git_repo(self.tmp / "ro-state-repo")
        readonly_parent = self.tmp / "readonly-parent"
        readonly_parent.mkdir(mode=0o700)
        readonly_parent.chmod(0o500)
        if IS_WINDOWS:
            # Directory mode bits are ignored on Windows; deny creating files/subdirectories instead.
            from roundtable_rt.platform_compat import current_user_sid

            deny = f"*{current_user_sid()}"
            subprocess.run(["icacls", str(readonly_parent), "/deny", f"{deny}:(OI)(CI)(WD,AD)"], check=True, capture_output=True)
            self.addCleanup(subprocess.run, ["icacls", str(readonly_parent), "/remove:d", deny], capture_output=True)
        try:
            os.environ["ROUNDTABLE_STATE_DIR"] = str(readonly_parent / "roundtable")
            preview = self._run_config(repo, "show", "--setup", "--json")
            self.assertEqual(preview.returncode, 0, preview.stderr)
            payload = json.loads(preview.stdout)
            self.assertFalse(payload["state_dir"]["writable"])
            self.assertTrue(payload["state_dir"]["error"])

            text_preview = self._run_config(repo, "show", "--setup")
            self.assertEqual(text_preview.returncode, 0, text_preview.stderr)
            self.assertIn("not writable", text_preview.stdout)
        finally:
            readonly_parent.chmod(0o700)


if __name__ == "__main__":
    unittest.main()
