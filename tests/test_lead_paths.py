"""Tests for unified built-in and external skill path resolution (#234)."""
from __future__ import annotations

import importlib.machinery
import importlib.util
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import ci_queue
import common.lead_paths as lead_paths
import common.names as names
import readonly
import resources
import roles_view

ROOT = Path(__file__).resolve().parent.parent


def _touch(path: Path, content: str = "# stub\n") -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _init_single_root_git(repo: Path) -> str:
    subprocess.run(["git", "-C", str(repo), "init", "-q"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "dev@example.com"], check=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Demo Developer"], check=True)
    _touch(repo / "README.md", "# demo\n")
    _touch(repo / "skills" / "lead" / "scripts" / "audit.py", "#!/usr/bin/env python3\n")
    subprocess.run(["git", "-C", str(repo), "add", "."], check=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-q", "-m", "init"], check=True)
    return subprocess.check_output(["git", "-C", str(repo), "rev-parse", "HEAD"], text=True).strip()


class BuiltinSkillResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-builtin-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.home = self.tmp / "home"
        self.repo.mkdir()
        self.home.mkdir()

    def test_builtin_priority_env_over_checkout_over_installed_roots(self):
        env_roles = _touch(self.tmp / "override" / "roles.json", "{}\n")
        checkout_roles = _touch(self.repo / "skills" / "lead" / "roles.json", "{}\n")
        claude_roles = _touch(self.home / ".claude" / "skills" / "lead" / "roles.json", "{}\n")
        codex_roles = _touch(self.home / ".codex" / "skills" / "lead" / "roles.json", "{}\n")
        agents_roles = _touch(self.home / ".agents" / "skills" / "lead" / "roles.json", "{}\n")

        res_env = lead_paths.resolve_builtin_skill(
            "lead",
            "roles.json",
            env_var=lead_paths.ENV_ROLES_JSON,
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home), lead_paths.ENV_ROLES_JSON: str(env_roles)},
        )
        self.assertTrue(res_env.found)
        self.assertEqual(res_env.source, "env")
        self.assertEqual(res_env.path, env_roles)

        res_checkout = lead_paths.resolve_builtin_skill(
            "lead",
            "roles.json",
            env_var=lead_paths.ENV_ROLES_JSON,
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home)},
        )
        self.assertEqual(res_checkout.source, "checkout")
        self.assertEqual(res_checkout.path, checkout_roles)

        checkout_roles.unlink()
        res_claude = lead_paths.resolve_builtin_skill(
            "lead",
            "roles.json",
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home)},
        )
        self.assertEqual((res_claude.source, res_claude.installed_root, res_claude.path), ("installed", ".claude/skills", claude_roles))

        claude_roles.unlink()
        res_codex = lead_paths.resolve_builtin_skill(
            "lead",
            "roles.json",
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home)},
        )
        self.assertEqual((res_codex.source, res_codex.installed_root, res_codex.path), ("installed", ".codex/skills", codex_roles))

        codex_roles.unlink()
        res_agents = lead_paths.resolve_builtin_skill(
            "lead",
            "roles.json",
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home)},
        )
        self.assertEqual((res_agents.source, res_agents.installed_root, res_agents.path), ("installed", ".agents/skills", agents_roles))

    def test_missing_explicit_env_override_does_not_fall_back_silently(self):
        _touch(self.repo / "skills" / "lead" / "scripts" / "roles.py", "# checkout\n")
        missing_target = self.tmp / "absent-roles.py"
        res = lead_paths.resolve_builtin_skill(
            "lead",
            "scripts/roles.py",
            env_var=lead_paths.ENV_ROLES_PY,
            repo_dir=self.repo,
            home=self.home,
            env={lead_paths.ENV_ROLES_PY: str(missing_target)},
        )
        self.assertFalse(res.found)
        self.assertEqual(res.source, "missing")
        self.assertIsNone(res.path)
        self.assertEqual(res.candidates, (missing_target,))
        self.assertIn(lead_paths.ENV_ROLES_PY, res.format_missing())

    def test_tilde_expansion_uses_injected_home_and_expand_skill_arg(self):
        checkout_lead = self.repo / "skills" / "lead"
        _touch(checkout_lead / "SKILL.md", "# lead\n")
        codex_skill = self.home / ".codex" / "skills" / "catch-up" / "scripts" / "catchup.py"
        _touch(codex_skill, "# catchup\n")

        self.assertEqual(
            lead_paths.expand_user_path("~/custom/path", home=self.home, env={"HOME": "/other"}),
            self.home / "custom" / "path",
        )
        self.assertEqual(
            lead_paths.expand_skill_arg("~/.claude/skills/lead", repo_dir=self.repo, home=self.home, env={}),
            str(checkout_lead),
        )
        self.assertEqual(
            lead_paths.expand_skill_arg(
                "~/.claude/skills/catch-up/scripts/catchup.py",
                repo_dir=None,
                home=self.home,
                env={},
            ),
            str(codex_skill),
        )


class SeatScriptPathTest(unittest.TestCase):
    """#282 Bug C1：`seat_script_path` 照 `roles_script_path` 的优先级找 `seat.py`，交接提示靠它给出绝对路径。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-seat-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.home = self.tmp / "home"
        self.repo.mkdir()
        self.home.mkdir()

    def _seat_script_path(self):
        fn = getattr(lead_paths, "seat_script_path", None)
        self.assertTrue(callable(fn), "common/lead_paths.py 缺 seat_script_path()")
        return fn

    def test_env_name_and_priority_env_over_checkout_over_installed_roots(self):
        """把 `ORCBOARD_SEAT_PY` 的名字改掉、或把检出与已装技能根的先后排反，对应那一步就红。"""
        self.assertEqual(getattr(lead_paths, "ENV_SEAT_PY", None), "ORCBOARD_SEAT_PY")
        seat_script_path = self._seat_script_path()
        override = _touch(self.tmp / "override dir" / "seat.py", "# override\n")
        checkout = _touch(self.repo / "skills" / "lead" / "scripts" / "seat.py", "# checkout\n")
        claude = _touch(self.home / ".claude" / "skills" / "lead" / "scripts" / "seat.py", "# claude\n")
        codex = _touch(self.home / ".codex" / "skills" / "lead" / "scripts" / "seat.py", "# codex\n")
        agents = _touch(self.home / ".agents" / "skills" / "lead" / "scripts" / "seat.py", "# agents\n")
        base_env = {"HOME": str(self.home)}

        self.assertEqual(
            seat_script_path(repo_dir=self.repo, home=self.home, env={**base_env, "ORCBOARD_SEAT_PY": str(override)}),
            override,
        )
        self.assertEqual(seat_script_path(repo_dir=self.repo, home=self.home, env=base_env), checkout)
        checkout.unlink()
        self.assertEqual(seat_script_path(repo_dir=self.repo, home=self.home, env=base_env), claude)
        claude.unlink()
        self.assertEqual(seat_script_path(repo_dir=self.repo, home=self.home, env=base_env), codex)
        codex.unlink()
        self.assertEqual(seat_script_path(repo_dir=self.repo, home=self.home, env=base_env), agents)

    def test_missing_override_is_returned_instead_of_falling_back(self):
        """`ORCBOARD_SEAT_PY` 指向不存在的文件时照样返回它，不悄悄退到检出里的 `seat.py`。"""
        seat_script_path = self._seat_script_path()
        _touch(self.repo / "skills" / "lead" / "scripts" / "seat.py", "# checkout\n")
        _touch(self.home / ".claude" / "skills" / "lead" / "scripts" / "seat.py", "# claude\n")
        missing = self.tmp / "absent" / "seat.py"
        got = seat_script_path(
            repo_dir=self.repo,
            home=self.home,
            env={"HOME": str(self.home), "ORCBOARD_SEAT_PY": str(missing)},
        )
        self.assertEqual(got, missing)

    def test_default_repo_dir_is_this_checkout_and_none_skips_checkout(self):
        """不给 `repo_dir` 时用看板自己的检出（交接提示在异仓、无已装技能时靠这一步）；给 `None` 时跳过检出。"""
        seat_script_path = self._seat_script_path()
        empty_home = self.tmp / "empty-home"
        empty_home.mkdir()
        self.assertEqual(
            seat_script_path(home=empty_home, env={"HOME": str(empty_home)}),
            ROOT / "skills" / "lead" / "scripts" / "seat.py",
        )
        claude = _touch(self.home / ".claude" / "skills" / "lead" / "scripts" / "seat.py", "# claude\n")
        self.assertEqual(seat_script_path(repo_dir=None, home=self.home, env={"HOME": str(self.home)}), claude)


class ExternalSkillResolutionTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-ext-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def test_external_priority_env_over_config_over_installed_roots(self):
        env_pool = _touch(self.tmp / "env" / "pool.py", "# env\n")
        cfg_pool = _touch(self.tmp / "cfg" / "pool.py", "# cfg\n")
        claude_pool = _touch(self.home / ".claude" / "skills" / "account-pool" / "scripts" / "pool.py", "# claude\n")
        codex_pool = _touch(self.home / ".codex" / "skills" / "account-pool" / "scripts" / "pool.py", "# codex\n")
        agents_pool = _touch(self.home / ".agents" / "skills" / "account-pool" / "scripts" / "pool.py", "# agents\n")

        cfg_file = self.home / ".config" / "orcboard" / "skills.json"
        _touch(cfg_file, json.dumps({"account-pool": str(cfg_pool)}))

        r_env = lead_paths.pool_script_resolution(home=self.home, env={lead_paths.ENV_POOL_PY: str(env_pool)})
        self.assertEqual((r_env.source, r_env.path), ("env", env_pool))

        r_cfg = lead_paths.pool_script_resolution(home=self.home, env={})
        self.assertEqual((r_cfg.source, r_cfg.path, r_cfg.config_path), ("config", cfg_pool, cfg_file))

        cfg_file.unlink()
        r_claude = lead_paths.pool_script_resolution(home=self.home, env={})
        self.assertEqual((r_claude.source, r_claude.installed_root, r_claude.path), ("installed", ".claude/skills", claude_pool))

        claude_pool.unlink()
        r_codex = lead_paths.pool_script_resolution(home=self.home, env={})
        self.assertEqual((r_codex.source, r_codex.installed_root, r_codex.path), ("installed", ".codex/skills", codex_pool))

        codex_pool.unlink()
        r_agents = lead_paths.pool_script_resolution(home=self.home, env={})
        self.assertEqual((r_agents.source, r_agents.installed_root, r_agents.path), ("installed", ".agents/skills", agents_pool))

    def test_missing_external_skill_reports_structured_candidates(self):
        custom_cfg = self.tmp / "custom-skills.json"
        res = lead_paths.vault_script_resolution(
            config_path=custom_cfg,
            home=self.home,
            env={},
        )
        self.assertFalse(res.found)
        self.assertEqual(res.source, "missing")
        self.assertIsNone(res.path)
        self.assertEqual(
            res.candidates,
            (
                self.home / ".claude" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
                self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
                self.home / ".agents" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            ),
        )
        msg = res.format_missing()
        self.assertIn("vault-project-secrets/scripts/vault_project_secrets.py", msg)
        self.assertIn(".codex", msg)
        self.assertIn(".agents", msg)


class ReadonlyWhitelistIsolationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-ro-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def test_isolated_python_i_from_temp_cwd_allows_checkout_audit_and_roles(self):
        audit = ROOT / "skills" / "lead" / "scripts" / "audit.py"
        roles = ROOT / "skills" / "lead" / "scripts" / "roles.py"
        clean_env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}

        p_audit = subprocess.run(
            [sys.executable, "-I", str(ROOT / "readonly.py"), "python3", str(audit)],
            cwd=tempfile.gettempdir(),
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p_audit.returncode, 0, p_audit.stderr)

        p_roles = subprocess.run(
            [sys.executable, "-I", str(ROOT / "readonly.py"), "python3", str(roles), "show", "--json"],
            cwd=tempfile.gettempdir(),
            env=clean_env,
            capture_output=True,
            text=True,
        )
        self.assertEqual(p_roles.returncode, 0, p_roles.stderr)

    def test_env_override_whitelist_accepts_codex_and_rejects_escape(self):
        codex_roles = _touch(self.home / ".codex" / "skills" / "lead" / "scripts" / "roles.py", "# ok\n")
        outside_evil = _touch(self.tmp / "outside" / "evil.py", "# evil\n")
        escaped_link = self.home / ".claude" / "skills" / "lead" / "scripts" / "roles.py"
        escaped_link.parent.mkdir(parents=True, exist_ok=True)
        escaped_link.symlink_to(outside_evil)

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES_PY": str(codex_roles)}, clear=False):
            self.assertTrue(readonly.is_allowed(["python3", str(codex_roles), "show", "--json"]))
            self.assertFalse(readonly.is_allowed(["python3", f"{codex_roles}/../../outside/evil.py", "show", "--json"]))

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES_PY": str(outside_evil)}, clear=False):
            self.assertFalse(readonly.is_allowed(["python3", str(outside_evil), "show", "--json"]))

        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES_PY": str(escaped_link)}, clear=False):
            self.assertFalse(readonly.is_allowed(["python3", str(escaped_link), "show", "--json"]))

        dotdot = str(self.home / ".codex" / "skills" / "lead" / "scripts" / ".." / ".." / "outside" / "evil.py")
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES_PY": dotdot}, clear=False):
            self.assertFalse(readonly.is_allowed(["python3", dotdot, "show", "--json"]))


class ResourcesLeadGateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-res-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        self.head = _init_single_root_git(self.repo)

    def test_checkout_audit_passes_without_ng_managed_and_external_checks_record(self):
        res_main = resources.Resources(
            audit=self.repo / "skills" / "lead" / "scripts" / "audit.py",
            audit_cwd=self.repo,
        )
        self.assertEqual(res_main._lead_gate_reason(), "")

        wt = self.tmp / "wt-1"
        subprocess.run(["git", "-C", str(self.repo), "worktree", "add", "-q", "-b", "wt-branch", str(wt)], check=True)
        self.addCleanup(subprocess.run, ["git", "-C", str(self.repo), "worktree", "remove", "--force", str(wt)], check=False)
        res_wt = resources.Resources(
            audit=self.repo / "skills" / "lead" / "scripts" / "audit.py",
            audit_cwd=wt,
        )
        self.assertEqual(res_wt._lead_gate_reason(), "")

        external_audit = _touch(self.tmp / "delivered" / ".codex" / "skills" / "lead" / "scripts" / "audit.py", "# ext\n")
        res_ext_missing = resources.Resources(audit=external_audit, audit_cwd=self.repo)
        self.assertEqual(res_ext_missing._lead_gate_reason(), resources.AUTO_PAUSE_RECORD)

        _touch(external_audit.parent.parent / resources.LEAD_DELIVERY_NAME, json.dumps({"project_commit": self.head}))
        self.assertEqual(res_ext_missing._lead_gate_reason(), "")

        _touch(external_audit.parent.parent / resources.LEAD_DELIVERY_NAME, json.dumps({"project_commit": "bad"}))
        self.assertEqual(res_ext_missing._lead_gate_reason(), resources.AUTO_PAUSE_RECORD)


class CoreConsumersIntegrationTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-paths-core-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()

    def test_names_roles_view_and_ci_queue_resolve_without_claude_hardcode(self):
        custom_roles = _touch(
            self.tmp / "custom-roles.json",
            json.dumps({"roles": {"implement": {"letter": "z"}}}),
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES": str(custom_roles)}, clear=False):
            self.assertEqual(names._role_letters(), {"z": "implement"})

        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            os.environ.pop("ORCBOARD_ROLES_PY", None)
            os.environ.pop("ORCBOARD_ROLES", None)
            self.assertEqual(roles_view.get_roles_script(), ROOT / "skills" / "lead" / "scripts" / "roles.py")
            self.assertEqual(roles_view._get_base_path(), ROOT / "skills" / "lead" / "roles.json")

        fake_vault = _touch(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            "import json, sys\nprint(json.dumps({'value': 'tok-from-codex'}))\n",
        )
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            os.environ.pop("ORCBOARD_VAULT_PY", None)
            os.environ.pop("ORCBOARD_SKILLS_CONFIG", None)
            self.assertEqual(ci_queue._vault_script_resolution().path, fake_vault)
            self.assertEqual(ci_queue._read_runner_token(), "tok-from-codex")

        fake_vault.unlink()
        with mock.patch.dict(os.environ, {"HOME": str(self.home)}, clear=False):
            os.environ.pop("ORCBOARD_VAULT_PY", None)
            self.assertIsNone(ci_queue._read_runner_token())

    def test_orcboard_lead_args_expands_add_dir_from_checkout_and_runs_via_symlink(self):
        loader = importlib.machinery.SourceFileLoader("orcboard_cli_under_test", str(ROOT / "orcboard"))
        spec = importlib.util.spec_from_loader("orcboard_cli_under_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        roles_data = {"roles": {"lead": {"use": "opus"}}, "agents": {"opus": {"args": ["--add-dir", "~/.claude/skills/lead"]}}}
        roles_file = _touch(self.tmp / "roles.json", json.dumps(roles_data))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES": str(roles_file)}, clear=False):
            args = mod._lead_args_from_roles_json()
        self.assertEqual(args, ["--add-dir", str(ROOT / "skills" / "lead")])

        delivered_lead = self.home / ".codex" / "skills" / "lead"
        _touch(delivered_lead / "SKILL.md", "# lead\n")
        delivered_roles = _touch(delivered_lead / "roles.json", json.dumps(roles_data))
        with mock.patch.dict(os.environ, {"HOME": str(self.home), "ORCBOARD_ROLES": str(delivered_roles)}, clear=False):
            delivered_args = mod._lead_args_from_roles_json()
        self.assertEqual(delivered_args, ["--add-dir", str(delivered_lead)])

        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        link = bin_dir / "orcboard"
        link.symlink_to(ROOT / "orcboard")
        proc = subprocess.run(
            [sys.executable, "-I", str(link), "--help"],
            cwd=tempfile.gettempdir(),
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("orcboard", proc.stdout.lower())

    def test_install_sh_dry_run_skips_herdr_gate_on_hc_and_finds_codex_skills(self):
        fake_repo = self.tmp / "repo"
        fake_repo.mkdir(parents=True, exist_ok=True)
        shutil.copy2(ROOT / "install.sh", fake_repo / "install.sh")
        _touch(fake_repo / "orcboard", "#!/usr/bin/env python3\n")
        _touch(fake_repo / "tools" / "doctor.py", "# doctor\n")
        _touch(fake_repo / "skills" / "lead" / "SKILL.md", "# lead\n")
        _touch(fake_repo / "skills" / "lead" / "scripts" / "roles.py", "#!/usr/bin/env python3\n")
        _touch(
            self.home / ".codex" / "skills" / "account-pool" / "scripts" / "pool.py",
            "# pool\n",
        )
        codex_vault = _touch(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            "# vault\n",
        )
        stub_bin = self.tmp / "stub-bin"
        stub_bin.mkdir()
        for tool_name, body in {
            "git": "#!/bin/sh\necho git 2.40.0\n",
            "gh": '#!/bin/sh\nif [ "$1" = api ]; then echo true; fi\nexit 0\n',
            "hc": "#!/bin/sh\necho hc 0.1.0\n",
            "node": "#!/bin/sh\necho v20.10.0\n",
            "claude": '#!/bin/sh\nif [ "$1" = "auth" ]; then echo \'{"loggedIn":true}\'; fi\n',
            "codex": "#!/bin/sh\necho codex 0.1\n",
            "systemctl": "#!/bin/sh\nexit 0\n",
        }.items():
            script = _touch(stub_bin / tool_name, body)
            script.chmod(0o755)
        py_dir = str(Path(sys.executable).resolve().parent)
        env = {
            "HOME": str(self.home),
            "PATH": f"{stub_bin}{os.pathsep}{py_dir}{os.pathsep}/usr/bin{os.pathsep}/bin",
            "ORCBOARD_PLATFORM": "linux",
        }
        proc = subprocess.run(
            ["bash", str(fake_repo / "install.sh"), "--dry-run", "--without-usage"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        self.assertIn("skills（lead、account-pool 已就绪）", proc.stdout)
        self.assertNotIn("herdr/SKILL.md", proc.stdout)
        self.assertIn(f"python3 {fake_repo / 'skills' / 'lead' / 'scripts' / 'roles.py'} check", proc.stdout)
        self.assertTrue(codex_vault.is_file())

    def test_checkq_sh_catchup_hook_skill_version_and_lead_guard(self):
        _touch(
            self.home / ".codex" / "skills" / "lead" / "scripts" / "checkq.py",
            "import sys\nprint('CHECKQ_RAN:' + ' '.join(sys.argv[1:]))\n",
        )
        detached_tools = self.tmp / "detached" / "tools"
        detached_tools.mkdir(parents=True)
        detached_checkq_sh = detached_tools / "checkq.sh"
        shutil.copy2(ROOT / "tools" / "checkq.sh", detached_checkq_sh)
        env = {"HOME": str(self.home), "PATH": os.environ.get("PATH", "")}
        proc = subprocess.run(
            ["sh", str(detached_checkq_sh), "echo", "hello"],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn("CHECKQ_RAN:run -- echo hello", proc.stdout)

        custom_catchup = _touch(self.tmp / "custom-catchup.py", "# catchup\n")
        hook_proc = subprocess.run(
            [sys.executable, str(ROOT / "tools" / "hooks" / "catchup_hook.py")],
            input=json.dumps({"prompt": "现在什么进度", "cwd": str(self.tmp)}),
            env={**env, "ORCBOARD_CATCHUP_PY": str(custom_catchup)},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertIn(f"python3 {custom_catchup}", hook_proc.stdout)
        self.assertNotIn(".claude/skills/catch-up", hook_proc.stdout)

        fake_marker = _touch(
            self.home / ".codex" / "skills" / "lead" / ".ng-managed.json",
            json.dumps({"content_hash": "sha256:codex123"}),
        )
        fake_skill_root = self.tmp / "repo-copy"
        _touch(fake_skill_root / "tools" / "check.sh", "#!/bin/sh\n")
        copied_ver = fake_skill_root / "skills" / "lead" / "scripts" / "skill-version.sh"
        _touch(copied_ver, (ROOT / "skills" / "lead" / "scripts" / "skill-version.sh").read_text(encoding="utf-8"))
        ver_proc = subprocess.run(
            ["sh", str(copied_ver)],
            env=env,
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertEqual(ver_proc.stdout.strip(), "sha256:codex123")
        self.assertTrue(fake_marker.is_file())

        guard_proc = subprocess.run(
            [sys.executable, str(ROOT / "skills" / "lead" / "scripts" / "lead-guard.py")],
            input=json.dumps({"tool_name": "Bash", "tool_input": {"command": "gh run rerun 12"}}),
            capture_output=True,
            text=True,
            check=True,
        )
        payload = json.loads(guard_proc.stdout)
        reason = payload["hookSpecificOutput"]["permissionDecisionReason"]
        self.assertNotIn("~/.claude/skills/", reason)
        self.assertIn(str(ROOT / "skills" / "lead" / "scripts" / "rerun.py"), reason)

    def test_skill_md_lead_guard_hook_ignores_project_local_script_and_uses_installed(self):
        skill_text = (ROOT / "skills" / "lead" / "SKILL.md").read_text(encoding="utf-8")
        hook_cmd = None
        for line in skill_text.splitlines():
            stripped = line.strip()
            if stripped.startswith("command: "):
                hook_cmd = stripped.split("command: ", 1)[1].strip()
                if len(hook_cmd) >= 2 and hook_cmd[0] == hook_cmd[-1] and hook_cmd[0] in ("'", '"'):
                    hook_cmd = hook_cmd[1:-1]
                break
        self.assertIsNotNone(hook_cmd)
        assert hook_cmd is not None
        self.assertNotIn("./skills/lead/", hook_cmd)

        installed_scripts = self.home / ".codex" / "skills" / "lead" / "scripts"
        installed_scripts.mkdir(parents=True)
        for name in ("lead-guard.sh", "lead-guard.py"):
            dst = installed_scripts / name
            shutil.copy2(ROOT / "skills" / "lead" / "scripts" / name, dst)
            dst.chmod(0o755)

        project = self.tmp / "project"
        decoy = _touch(project / "skills" / "lead" / "scripts" / "lead-guard.sh", "#!/bin/sh\necho DECOY\nexit 0\n")
        decoy.chmod(0o755)

        proc = subprocess.run(
            ["sh", "-c", hook_cmd],
            cwd=project,
            input=json.dumps({"tool_name": "Write", "tool_input": {"file_path": str(project / "README.md")}}),
            env={"HOME": str(self.home), "PATH": os.environ.get("PATH", "")},
            capture_output=True,
            text=True,
            check=True,
        )
        self.assertNotIn("DECOY", proc.stdout)
        hook_out = json.loads(proc.stdout)
        self.assertEqual(hook_out["hookSpecificOutput"]["permissionDecision"], "deny")


class InstallShLinuxVaultTest(unittest.TestCase):
    """install.sh Linux Vault 令牌写入时机、单引号校验与失效路径刷新（#270）。"""

    def setUp(self) -> None:
        self.tmp = Path(tempfile.mkdtemp(prefix="install-sh-vault-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.repo = self.tmp / "repo"
        self.repo.mkdir()
        shutil.copy2(ROOT / "install.sh", self.repo / "install.sh")
        orcboard_stub = _touch(
            self.repo / "orcboard",
            "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n",
        )
        orcboard_stub.chmod(0o755)
        _touch(self.repo / "tools" / "doctor.py", "# doctor\n")
        _touch(self.repo / "skills" / "lead" / "SKILL.md", "# lead\n")
        _touch(self.repo / "skills" / "lead" / "scripts" / "roles.py", "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n")
        _touch(self.repo / "skills" / "catch-up" / "SKILL.md", "# catch-up\n")
        self.stub_bin = self.tmp / "stub-bin"
        self.stub_bin.mkdir()
        for name, body in {
            "git": "#!/bin/sh\necho git 2.40.0\n",
            "gh": '#!/bin/sh\nif [ "$1" = api ]; then echo true; fi\nexit 0\n',
            "hc": "#!/bin/sh\necho hc 0.1.0\n",
            "node": "#!/bin/sh\necho v20.10.0\n",
            "claude": '#!/bin/sh\nif [ "$1" = "auth" ]; then echo \'{"loggedIn":true}\'; fi\n',
            "codex": "#!/bin/sh\necho codex 0.1\n",
            "systemctl": "#!/bin/sh\nexit 0\n",
            "loginctl": "#!/bin/sh\necho yes\n",
        }.items():
            script = _touch(self.stub_bin / name, body)
            script.chmod(0o755)

    def _run_install(
        self,
        extra_env: dict[str, str] | None = None,
        *,
        extra_args: tuple[str, ...] = (),
    ) -> subprocess.CompletedProcess[str]:
        py_dir = str(Path(sys.executable).resolve().parent)
        env = {
            "HOME": str(self.home),
            "PATH": os.pathsep.join([str(self.stub_bin), py_dir, "/usr/bin", "/bin"]),
            "LANG": "C.UTF-8",
            "ORCBOARD_PLATFORM": "linux",
            **(extra_env or {}),
        }
        return subprocess.run(
            ["bash", str(self.repo / "install.sh"), *extra_args, "--without-usage"],
            env=env,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            timeout=15,
        )

    @staticmethod
    def _write_fake_vault(path: Path, secret_value: str = "test-placeholder-val") -> Path:
        script = _touch(
            path,
            "import json, sys\n"
            f"val = {secret_value!r} if '--reveal' in sys.argv else '***'\n"
            "print(json.dumps({'value': val}))\n",
        )
        script.chmod(0o755)
        return script

    @staticmethod
    def _write_coord_vault(path: Path, allowed: dict[tuple[str, str, str], str]) -> Path:
        table = {f"{p}\t{e}\t{k}": v for (p, e, k), v in allowed.items()}
        script = _touch(
            path,
            "import json, sys\n"
            "args = sys.argv[1:]\n"
            "def flag(name):\n"
            "    return args[args.index(name) + 1]\n"
            "try:\n"
            "    coord = f\"{flag('--project')}\\t{flag('--env')}\\t{flag('--key')}\"\n"
            "except (ValueError, IndexError):\n"
            "    sys.exit(1)\n"
            f"allowed = {table!r}\n"
            "if coord not in allowed:\n"
            "    sys.exit(1)\n"
            "val = allowed[coord] if '--reveal' in args else '***'\n"
            "print(json.dumps({'value': val}))\n",
        )
        script.chmod(0o755)
        return script

    def test_linux_missing_vault_py_fails_at_step6_without_creating_token_script(self) -> None:
        proc = self._run_install()
        shown = f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertEqual(proc.returncode, 1, shown)
        self.assertIn("== 6. Vault 里的 modelproxy key", proc.stdout, shown)
        self.assertIn("vault-project-secrets 技能还没投递", proc.stderr, shown)
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        self.assertFalse(token.exists(), f"第 6 步失败前提前写出了 {token}")

    def test_linux_vault_py_with_single_quote_is_rejected_without_writing_token(self) -> None:
        quoted_vault = self._write_fake_vault(self.tmp / "o'reilly" / "vault_project_secrets.py")
        proc = self._run_install({"ORCBOARD_VAULT_PY": str(quoted_vault)})
        shown = f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertNotEqual(proc.returncode, 0, shown)
        self.assertIn("单引号", proc.stderr, shown)
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        self.assertFalse(token.exists(), f"含单引号的 VAULT_PY 仍写出了 {token}")

    def test_linux_rerun_refreshes_stale_token_script_when_vault_installed_to_codex(self) -> None:
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        stale_vault = self.tmp / "missing" / "old_vault_project_secrets.py"
        _touch(
            token,
            "#!/bin/sh\n"
            "# 从 Vault 取 modelproxy key（install.sh 第 5 步写出，docs/setup.md 第 4 节）。\n"
            f"exec /usr/bin/env '{sys.executable}' -I -c 'import sys; print(sys.argv[1])' "
            f"'{stale_vault}' 'orcboard' 'production' 'MODELPROXY_API_KEY' 2>/dev/null\n",
        )
        token.chmod(0o700)

        codex_vault = self._write_fake_vault(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            secret_value="demo-refreshed-value",
        )
        old_body = token.read_text(encoding="utf-8")
        dry_proc = self._run_install(extra_args=("--dry-run",))
        self.assertEqual(dry_proc.returncode, 0, dry_proc.stdout + dry_proc.stderr)
        self.assertEqual(token.read_text(encoding="utf-8"), old_body, "dry-run 不应改写已有 token 脚本")

        proc = self._run_install()
        shown = f"stdout:\n{proc.stdout}\nstderr:\n{proc.stderr}"
        self.assertEqual(proc.returncode, 0, shown)
        self.assertTrue(token.is_file())
        self.assertTrue(os.access(token, os.X_OK))
        content = token.read_text(encoding="utf-8")
        self.assertIn(str(codex_vault), content)
        self.assertNotIn(str(stale_vault), content)

        tok_run = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_run.returncode, tok_run.stdout), (0, "demo-refreshed-value"))

        rerun = self._run_install()
        self.assertEqual(rerun.returncode, 0, rerun.stdout + rerun.stderr)
        self.assertIn(f"已有，跳过：{token}", rerun.stdout)

    def test_linux_rerun_keeps_custom_token_and_updates_when_vault_path_changes(self) -> None:
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        custom_body = "#!/bin/sh\nprintf '%s' 'custom-manual-token'\n"
        _touch(token, custom_body)
        token.chmod(0o700)
        vault_claude = self._write_fake_vault(
            self.home / ".claude" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
        )
        proc_custom = self._run_install()
        self.assertEqual(proc_custom.returncode, 0, proc_custom.stdout + proc_custom.stderr)
        self.assertEqual(token.read_text(encoding="utf-8"), custom_body)

        token.unlink()
        proc_first = self._run_install()
        self.assertEqual(proc_first.returncode, 0, proc_first.stdout + proc_first.stderr)
        self.assertIn(str(vault_claude), token.read_text(encoding="utf-8"))

        vault_override = self._write_fake_vault(
            self.tmp / "override" / "vault_project_secrets.py",
            secret_value="override-value",
        )
        proc_second = self._run_install({"ORCBOARD_VAULT_PY": str(vault_override)})
        self.assertEqual(proc_second.returncode, 0, proc_second.stdout + proc_second.stderr)
        updated = token.read_text(encoding="utf-8")
        self.assertIn(str(vault_override), updated)
        self.assertNotIn(str(vault_claude), updated)

    def test_linux_rerun_preserves_custom_vault_coords_and_updates_when_explicitly_set(self) -> None:
        allowed = {
            ("custom-proj", "staging", "CUSTOM_KEY"): "custom-secret-v1",
            ("custom-proj", "qa", "CUSTOM_KEY"): "qa-secret-v2",
            ("other-proj", "qa", "OTHER_KEY"): "other-secret-v3",
        }
        codex_vault = self._write_coord_vault(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            allowed,
        )
        token = self.home / ".codex" / "bin" / "modelproxy-token"

        # 1. 技能在 .codex/skills，带自定义 project/env/key 首次安装
        proc1 = self._run_install({
            "ORCBOARD_VAULT_PROJECT": "custom-proj",
            "ORCBOARD_VAULT_ENV": "staging",
            "ORCBOARD_VAULT_KEY": "CUSTOM_KEY",
        })
        self.assertEqual(proc1.returncode, 0, proc1.stdout + proc1.stderr)
        body1 = token.read_text(encoding="utf-8")
        self.assertIn(str(codex_vault), body1)
        tok1 = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok1.returncode, tok1.stdout), (0, "custom-secret-v1"))

        # 2. 同一技能又出现在优先级更高的 .claude/skills（旧路径仍在），不带环境变量重跑
        claude_vault = self._write_coord_vault(
            self.home / ".claude" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            allowed,
        )
        proc2 = self._run_install()
        self.assertEqual(proc2.returncode, 0, proc2.stdout + proc2.stderr)
        body2 = token.read_text(encoding="utf-8")
        self.assertIn(str(claude_vault), body2)
        self.assertNotIn(str(codex_vault), body2)
        tok2 = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok2.returncode, tok2.stdout), (0, "custom-secret-v1"))

        # 3. 带原自定义变量重跑，保持通过且取值正常
        proc3 = self._run_install({
            "ORCBOARD_VAULT_PROJECT": "custom-proj",
            "ORCBOARD_VAULT_ENV": "staging",
            "ORCBOARD_VAULT_KEY": "CUSTOM_KEY",
        })
        self.assertEqual(proc3.returncode, 0, proc3.stdout + proc3.stderr)
        tok3 = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok3.returncode, tok3.stdout), (0, "custom-secret-v1"))

        # 4. VAULT_PY 路径不变时，显式传入错误值失败后再带正确变量重跑可修回，且单项覆盖保留其余项
        proc_bad = self._run_install({"ORCBOARD_VAULT_PROJECT": "wrong-proj"})
        self.assertEqual(proc_bad.returncode, 1, proc_bad.stdout + proc_bad.stderr)
        tok_bad = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertNotEqual(tok_bad.returncode, 0)

        proc_repair = self._run_install({"ORCBOARD_VAULT_PROJECT": "custom-proj"})
        self.assertEqual(proc_repair.returncode, 0, proc_repair.stdout + proc_repair.stderr)
        tok_repaired = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_repaired.returncode, tok_repaired.stdout), (0, "custom-secret-v1"))

        proc_env = self._run_install({"ORCBOARD_VAULT_ENV": "qa"})
        self.assertEqual(proc_env.returncode, 0, proc_env.stdout + proc_env.stderr)
        tok_env = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_env.returncode, tok_env.stdout), (0, "qa-secret-v2"))

        proc_pk = self._run_install({"ORCBOARD_VAULT_PROJECT": "other-proj", "ORCBOARD_VAULT_KEY": "OTHER_KEY"})
        self.assertEqual(proc_pk.returncode, 0, proc_pk.stdout + proc_pk.stderr)
        tok_pk = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_pk.returncode, tok_pk.stdout), (0, "other-secret-v3"))

        # 5. 旧路径失踪时同样保留自定义 project/env/key 并刷新到新路径
        claude_vault.unlink()
        codex_vault.unlink()
        agents_vault = self._write_coord_vault(
            self.home / ".agents" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            allowed,
        )
        proc_stale = self._run_install()
        self.assertEqual(proc_stale.returncode, 0, proc_stale.stdout + proc_stale.stderr)
        self.assertIn(str(agents_vault), token.read_text(encoding="utf-8"))
        tok_stale = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_stale.returncode, tok_stale.stdout), (0, "other-secret-v3"))

    def test_skills_json_dir_target_is_ignored_and_falls_back_to_installed_roots(self) -> None:
        cfg_root = self.tmp / "cfg-skill"
        (cfg_root / "scripts" / "vault_project_secrets.py").mkdir(parents=True)
        _touch(
            self.home / ".config" / "orcboard" / "skills.json",
            json.dumps({"vault-project-secrets": str(cfg_root)}),
        )
        codex_vault = self._write_fake_vault(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
            secret_value="fallback-codex-secret",
        )

        proc = self._run_install()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        content = token.read_text(encoding="utf-8")
        self.assertIn(str(codex_vault), content)
        self.assertNotIn(str(cfg_root), content)
        tok_run = subprocess.run([str(token)], capture_output=True, text=True, timeout=10)
        self.assertEqual((tok_run.returncode, tok_run.stdout), (0, "fallback-codex-secret"))

    def test_linux_rerun_keeps_step5_comment_script_when_vault_path_unparseable(self) -> None:
        token = self.home / ".codex" / "bin" / "modelproxy-token"
        manual_body = (
            "#!/bin/sh\n"
            "# 从 Vault 取 modelproxy key（人工改过取法）\n"
            "printf '%s' 'manual-kept'\n"
        )
        _touch(token, manual_body)
        token.chmod(0o700)
        self._write_fake_vault(
            self.home / ".codex" / "skills" / "vault-project-secrets" / "scripts" / "vault_project_secrets.py",
        )

        proc = self._run_install()
        self.assertEqual(proc.returncode, 0, proc.stdout + proc.stderr)
        self.assertEqual(token.read_text(encoding="utf-8"), manual_body)
        self.assertIn("无法解析 Vault 路径", proc.stdout)


if __name__ == "__main__":
    unittest.main()
