"""`_product.py` 的对外行为测试（#121）。

验证领队脚本无论在产品检出内还是从已投递副本目录运行，导入 `_product` 后都能
把产品检出放到 `sys.path` 末尾以导入 `orc.base`，找不到时按直接执行脚本或被
外部加载分别以退出码 2 或 `ImportError` 收尾。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import run

SOURCE_SCRIPT = run.CHECKOUT / "skills" / "lead" / "scripts" / "_product.py"
EXPECTED_ORC_BASE = os.path.realpath(run.CHECKOUT / "orc" / "base")
EXPECTED_CHECKOUT = os.path.realpath(run.CHECKOUT)
EXPECTED_ERROR = "error: 找不到 OrcBoard 检出：设 ORCBOARD_HOME 或装 orcboard 链接"

IMPORT_AND_PRINT_BASE = (
    "import os, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import _product, orc.base\n"
    "print(os.path.realpath(os.path.dirname(orc.base.__file__)))\n"
)

PROBE_BODY = (
    "import os, sys\n"
    "sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))\n"
    "import _product\n"
    'print("loaded")\n'
)


def shown(done: run.Done) -> str:
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}标准错误：\n{done.err}"


class ProductLocateTest(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-product-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.cwd = self.tmp / "cwd"
        self.cwd.mkdir()
        self.home = self.tmp / "hm"
        self.deployed_scripts = self.home / "skills" / "lead" / "scripts"
        self.deployed_scripts.mkdir(parents=True)
        self.deployed_product = self.deployed_scripts / "_product.py"
        shutil.copy2(SOURCE_SCRIPT, self.deployed_product)

    def run_python(self, args, *, env=None, path_first=()):
        child_env = {"HOME": str(self.home), "ORCBOARD_HOME": ""}
        if env:
            child_env.update(env)
        return run.run(
            [sys.executable, "-I", *args],
            cwd=self.cwd,
            env=child_env,
            path_first=path_first,
        )

    def write_probe(self) -> Path:
        probe = self.deployed_scripts / "probe.py"
        probe.write_text(PROBE_BODY, encoding="utf-8")
        return probe

    def make_orcboard_link(self, directory: Path) -> Path:
        directory.mkdir(parents=True, exist_ok=True)
        link = directory / "orcboard"
        link.symlink_to(run.CHECKOUT / "orcboard")
        return link

    def test_1_checkout_direct_run_finds_own_checkout(self):
        """检出里直接跑：ORCBOARD_HOME 给空串，应从自身路径找到 run.CHECKOUT。"""
        scripts_dir = run.CHECKOUT / "skills" / "lead" / "scripts"
        done = self.run_python(["-c", IMPORT_AND_PRINT_BASE, str(scripts_dir)])
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        self.assertEqual(done.out.strip(), EXPECTED_ORC_BASE, shown(done))

    def test_2_deployed_copy_uses_orcboard_home(self):
        """已投递副本 + ORCBOARD_HOME=<run.CHECKOUT>（含 ~ 展开）：找到 run.CHECKOUT。"""
        with self.subTest("绝对路径"):
            done = self.run_python(
                ["-c", IMPORT_AND_PRINT_BASE, str(self.deployed_scripts)],
                env={"ORCBOARD_HOME": str(run.CHECKOUT)},
            )
            self.assertEqual(done.code, 0, shown(done))
            self.assertEqual(done.err, "", shown(done))
            self.assertEqual(done.out.strip(), EXPECTED_ORC_BASE, shown(done))

        with self.subTest("expanduser 展开"):
            link_home = self.home / "checkout-link"
            link_home.symlink_to(run.CHECKOUT)
            done = self.run_python(
                ["-c", IMPORT_AND_PRINT_BASE, str(self.deployed_scripts)],
                env={"ORCBOARD_HOME": "~/checkout-link"},
            )
            self.assertEqual(done.code, 0, shown(done))
            self.assertEqual(done.err, "", shown(done))
            self.assertEqual(done.out.strip(), EXPECTED_ORC_BASE, shown(done))

    def test_3_invalid_orcboard_home_stops_even_with_path_link(self):
        """已投递副本 + ORCBOARD_HOME 指向非检出目录，同时 PATH 上有链接：只认它，抛 ImportError 并退出 1。"""
        not_checkout = self.tmp / "not-checkout"
        not_checkout.mkdir()
        bin_dir = self.tmp / "bin"
        self.make_orcboard_link(bin_dir)

        done = self.run_python(
            ["-c", IMPORT_AND_PRINT_BASE, str(self.deployed_scripts)],
            env={"ORCBOARD_HOME": str(not_checkout)},
            path_first=[bin_dir],
        )
        self.assertEqual(done.code, 1, shown(done))
        self.assertEqual(done.out, "", shown(done))
        self.assertIn("ImportError", done.err, shown(done))
        self.assertIn(EXPECTED_ERROR, done.err, shown(done))

    def test_4_deployed_copy_with_empty_orcboard_home_uses_path_link(self):
        """已投递副本 + ORCBOARD_HOME 空串 + path_first 里的 orcboard 链接：解析真实路径找到 run.CHECKOUT。"""
        bin_dir = self.tmp / "bin"
        self.make_orcboard_link(bin_dir)

        done = self.run_python(
            ["-c", IMPORT_AND_PRINT_BASE, str(self.deployed_scripts)],
            path_first=[bin_dir],
        )
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        self.assertEqual(done.out.strip(), EXPECTED_ORC_BASE, shown(done))

    def test_5_deployed_copy_uses_home_local_bin_link(self):
        """已投递副本 + 只有 <hm>/.local/bin/orcboard 链接：找到 run.CHECKOUT。"""
        self.make_orcboard_link(self.home / ".local" / "bin")

        done = self.run_python(["-c", IMPORT_AND_PRINT_BASE, str(self.deployed_scripts)])
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        self.assertEqual(done.out.strip(), EXPECTED_ORC_BASE, shown(done))

    def test_6_direct_script_missing_checkout_prints_error_and_exits_2(self):
        """已投递副本 + 无检出来源，直接跑领队脚本：退出 2，stderr 首行精确为错误提示，stdout 为空。"""
        probe = self.write_probe()

        done = self.run_python([str(probe)])
        self.assertEqual(done.code, 2, shown(done))
        self.assertEqual(done.out, "", shown(done))
        lines = done.err.splitlines()
        self.assertEqual(lines, [EXPECTED_ERROR], shown(done))

    def test_7_loaded_by_path_missing_checkout_raises_import_error(self):
        """已投递副本 + 无检出来源，被别的进程按路径加载：except Exception 接住 ImportError，进程退出 0。"""
        probe = self.write_probe()
        code = (
            "import importlib.util, sys\n"
            'spec = importlib.util.spec_from_file_location("probe", sys.argv[1])\n'
            "mod = importlib.util.module_from_spec(spec)\n"
            'sys.modules["probe"] = mod\n'
            "try:\n"
            "    spec.loader.exec_module(mod)\n"
            "except Exception as exc:\n"
            "    print(type(exc).__name__)\n"
            "    print(str(exc))\n"
        )

        done = self.run_python(["-c", code, str(probe)])
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        self.assertEqual(done.out.splitlines(), ["ImportError", EXPECTED_ERROR], shown(done))

    def test_8_when_orc_already_importable_product_does_nothing(self):
        """orc 已经能导入时按路径加载副本里的 probe.py：打出 loaded，退出 0，sys.path 不重复且不在末尾。"""
        probe = self.write_probe()
        code = (
            "import importlib.util, json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            'spec = importlib.util.spec_from_file_location("probe", sys.argv[2])\n'
            "mod = importlib.util.module_from_spec(spec)\n"
            'sys.modules["probe"] = mod\n'
            "spec.loader.exec_module(mod)\n"
            "print(json.dumps(sys.path))\n"
        )

        for label, extra_env in (
            ("无检出来源", {}),
            ("同时设了 ORCBOARD_HOME", {"ORCBOARD_HOME": str(run.CHECKOUT)}),
        ):
            with self.subTest(label):
                done = self.run_python(["-c", code, str(run.CHECKOUT), str(probe)], env=extra_env)
                self.assertEqual(done.code, 0, shown(done))
                self.assertEqual(done.err, "", shown(done))
                lines = done.out.splitlines()
                self.assertEqual(len(lines), 2, shown(done))
                self.assertEqual(lines[0], "loaded", shown(done))
                sys_path = json.loads(lines[1])
                self.assertEqual(sys_path.count(str(run.CHECKOUT)), 1, shown(done))
                self.assertNotEqual(sys_path[-1], str(run.CHECKOUT), shown(done))

    def test_9_checkout_is_appended_after_skill_scripts(self):
        """副本目录放同名 server.py：导入 _product 后 import server 优先取副本，检出在 sys.path 末尾。"""
        (self.deployed_scripts / "server.py").write_text('NAME = "skill"\n', encoding="utf-8")
        code = (
            "import json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import _product, server, orc.base\n"
            "print(json.dumps({\n"
            '    "name": server.NAME,\n'
            '    "orc_base": os.path.realpath(os.path.dirname(orc.base.__file__)),\n'
            '    "last": os.path.realpath(sys.path[-1]),\n'
            "}))\n"
        )

        done = self.run_python(
            ["-c", code, str(self.deployed_scripts)],
            env={"ORCBOARD_HOME": str(run.CHECKOUT)},
        )
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertEqual(payload["name"], "skill", shown(done))
        self.assertEqual(payload["orc_base"], EXPECTED_ORC_BASE, shown(done))
        self.assertEqual(payload["last"], EXPECTED_CHECKOUT, shown(done))

    def test_10_reload_does_not_duplicate_checkout_in_sys_path(self):
        """导入 _product 后再 importlib.reload 一次：sys.path 里检出根只出现一次。"""
        code = (
            "import importlib, json, os, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import _product\n"
            "importlib.reload(_product)\n"
            "import orc.base\n"
            "resolved = [os.path.realpath(p) for p in sys.path]\n"
            "print(json.dumps({\n"
            '    "orc_base": os.path.realpath(os.path.dirname(orc.base.__file__)),\n'
            '    "count": resolved.count(os.path.realpath(sys.argv[2])),\n'
            "}))\n"
        )

        done = self.run_python(
            ["-c", code, str(self.deployed_scripts), str(run.CHECKOUT)],
            env={"ORCBOARD_HOME": str(run.CHECKOUT)},
        )
        self.assertEqual(done.code, 0, shown(done))
        self.assertEqual(done.err, "", shown(done))
        payload = json.loads(done.out)
        self.assertEqual(payload["orc_base"], EXPECTED_ORC_BASE, shown(done))
        self.assertEqual(payload["count"], 1, shown(done))


class MultiRootHelperTest(unittest.TestCase):
    def test_resolve_external_priority_and_detached_fallback(self):
        import subprocess
        from unittest import mock

        repo_root = Path(__file__).resolve().parents[2]
        scripts_dir = str(repo_root / "skills" / "lead" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import _product

        with tempfile.TemporaryDirectory(prefix="lead-prod-multi-") as tmp:
            root = Path(tmp)
            home = root / "home"
            home.mkdir()
            env_pool = root / "env-pool.py"
            env_pool.write_text("# env\n", encoding="utf-8")
            cfg_pool = root / "cfg-pool.py"
            cfg_pool.write_text("# cfg\n", encoding="utf-8")
            agents_pool = home / ".agents" / "skills" / "account-pool" / "scripts" / "pool.py"
            agents_pool.parent.mkdir(parents=True)
            agents_pool.write_text("# agents\n", encoding="utf-8")
            cfg_file = home / ".config" / "orcboard" / "skills.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"account-pool": str(cfg_pool)}), encoding="utf-8")

            r_env = _product.find_pool_script_resolution(home=home, env={"LEAD_POOL_SCRIPT": str(env_pool)})
            self.assertEqual((r_env.source, r_env.path), ("env", env_pool))
            r_cfg = _product.find_pool_script_resolution(home=home, env={})
            self.assertEqual((r_cfg.source, r_cfg.path), ("config", cfg_pool))
            cfg_file.unlink()
            r_agents = _product.find_pool_script_resolution(home=home, env={})
            self.assertEqual((r_agents.source, r_agents.path), ("installed", agents_pool))

            detached = home / ".codex" / "skills" / "lead"
            (detached / "scripts").mkdir(parents=True)
            shutil.copy2(repo_root / "skills" / "lead" / "scripts" / "_product.py", detached / "scripts" / "_product.py")
            codex_catchup = home / ".codex" / "skills" / "catch-up" / "scripts" / "catchup.py"
            codex_catchup.parent.mkdir(parents=True)
            codex_catchup.write_text("# catchup\n", encoding="utf-8")

            stub_pkg = root / "stub_pkg"
            (stub_pkg / "orc").mkdir(parents=True)
            (stub_pkg / "orc" / "__init__.py").write_text("", encoding="utf-8")

            probe = (
                "import json, sys; from pathlib import Path; "
                f"sys.path.insert(0, {str(stub_pkg)!r}); "
                f"sys.path.insert(0, {str(detached / 'scripts')!r}); "
                "import _product; "
                f"home = Path({str(home)!r}); "
                f"env_p = Path({str(env_pool)!r}); "
                f"cfg_p = Path({str(cfg_pool)!r}); "
                "cfg_f = home / '.config' / 'orcboard' / 'skills.json'; "
                "r0 = _product.resolve_external_skill('account-pool', 'scripts/pool.py', env_var='LEAD_POOL_SCRIPT', home=home, env={'LEAD_POOL_SCRIPT': str(env_p)}); "
                "cfg_f.parent.mkdir(parents=True, exist_ok=True); cfg_f.write_text(json.dumps({'account-pool': str(cfg_p)})); "
                "r_cfg = _product.resolve_external_skill('account-pool', 'scripts/pool.py', home=home, env={}); "
                "cfg_f.unlink(); "
                "r1 = _product.resolve_external_skill('account-pool', 'scripts/pool.py', home=home, env={}); "
                "r2 = _product.resolve_builtin_skill('catch-up', 'scripts/catchup.py', repo_dir=None, home=home, env={}); "
                "r3 = _product.resolve_external_skill('vault-project-secrets', 'scripts/vault_project_secrets.py', home=home, env={}); "
                "arg = _product.expand_skill_arg('~/.claude/skills/catch-up/scripts/catchup.py', repo_dir=None, home=home, env={}); "
                "print(json.dumps({'env': str(r0.path), 'cfg': str(r_cfg.path), 'pool': str(r1.path), 'catchup': str(r2.path), 'arg': arg, 'missing_found': r3.found, 'cands': len(r3.candidates)}))"
            )
            with mock.patch.dict(
                os.environ,
                {"HOME": str(home), "ORCBOARD_HOME": str(root / "no-checkout")},
                clear=False,
            ):
                out = subprocess.check_output([sys.executable, "-I", "-c", probe], text=True)
            data = json.loads(out)
            self.assertEqual(data["env"], str(env_pool))
            self.assertEqual(data["cfg"], str(cfg_pool))
            self.assertEqual(data["pool"], str(agents_pool))
            self.assertEqual(data["catchup"], str(codex_catchup))
            self.assertEqual(data["arg"], str(codex_catchup))
            self.assertFalse(data["missing_found"])
            self.assertEqual(data["cands"], 3)

    def test_expand_skill_arg_prefers_running_lead_skill_dir_over_checkout(self):
        from unittest import mock

        repo_root = Path(__file__).resolve().parents[2]
        scripts_dir = str(repo_root / "skills" / "lead" / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import _product

        with tempfile.TemporaryDirectory(prefix="lead-prod-skilldir-") as tmp:
            root = Path(tmp)
            home = root / "home"
            delivered_lead = home / ".codex" / "skills" / "lead"
            (delivered_lead / "scripts").mkdir(parents=True)
            (delivered_lead / "SKILL.md").write_text("# lead\n", encoding="utf-8")
            codex_catchup = home / ".codex" / "skills" / "catch-up" / "scripts" / "catchup.py"
            codex_catchup.parent.mkdir(parents=True)
            codex_catchup.write_text("# catchup\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(home), "ORCBOARD_HOME": str(repo_root)}, clear=False):
                self.assertEqual(
                    _product.expand_skill_arg("~/.claude/skills/lead", skill_dir=delivered_lead, home=home),
                    str(delivered_lead),
                )
                self.assertEqual(
                    _product.expand_skill_arg(
                        "~/.claude/skills/catch-up/scripts/catchup.py",
                        skill_dir=delivered_lead,
                        home=home,
                    ),
                    str(repo_root / "skills" / "catch-up" / "scripts" / "catchup.py"),
                )


if __name__ == "__main__":
    unittest.main()
