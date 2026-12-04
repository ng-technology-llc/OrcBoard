"""orc/base/procs.py 的行为与引用约束测试（#126）。"""

import importlib
import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import run


def _load(name: str):
    """按名字导入模块；模块不存在时返回 None，让用例显式失败。"""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as exc:
        if exc.name != name:
            raise
        return None


def _shown(done: run.Done) -> str:
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}标准错误：\n{done.err}"


class BaseProcsTest(unittest.TestCase):
    def _require_procs(self):
        procs = _load("orc.base.procs")
        if procs is None:
            self.fail("orc/base/procs.py 还没有：认进程的底座未建")
        return procs

    def test_shell_names_equals_expected_nine(self):
        """SHELL_NAMES 恰好是约定的九个 shell 名字。"""
        procs = self._require_procs()
        expected = frozenset({
            "bash",
            "zsh",
            "sh",
            "fish",
            "-zsh",
            "-bash",
            "-sh",
            "csh",
            "tcsh",
        })
        self.assertEqual(procs.SHELL_NAMES, expected)

    def test_is_worker_process(self):
        """is_worker_process 对典型工人命令、带空格应用路径、非工人、空串与未闭合引号的判定。"""
        procs = self._require_procs()
        node_bin = "/".join(["", "usr", "bin", "node"])
        chrome_bin = "/".join(["", "Applications", "Google Chrome.app", "Contents", "MacOS", "Google Chrome"])
        cases = (
            (" ".join(["python3", "x.py"]), True),
            (" ".join([node_bin, "server.js"]), True),
            (f'"{chrome_bin}" --headless', True),
            (" ".join([chrome_bin, "--headless"]), True),
            (" ".join(["vim", "notes.md"]), False),
            ("", False),
            ("'" + "unterminated", False),
        )
        for command_line, expected in cases:
            with self.subTest(command_line=command_line):
                self.assertIs(procs.is_worker_process(command_line), expected)

    def test_reexports_and_resources_share_same_objects(self):
        """reclaim、cleanup 与 resources 引用到的都是底座里的同一个对象。"""
        procs = self._require_procs()
        scripts_dir = str(run.CHECKOUT / "skills" / "lead" / "scripts")
        saved_path = list(sys.path)
        self.addCleanup(sys.path.__setitem__, slice(None), saved_path)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        import cleanup
        import reclaim
        import resources

        self.assertIs(reclaim.SHELL_NAMES, procs.SHELL_NAMES)
        self.assertIs(reclaim.WORKER_PROCESS_NAMES, procs.WORKER_PROCESS_NAMES)
        self.assertIs(reclaim.worker_name, procs.worker_name)
        self.assertIs(reclaim.is_worker_name, procs.is_worker_name)
        self.assertIs(reclaim.is_worker_process, procs.is_worker_process)
        self.assertIs(cleanup.SHELL_NAMES, procs.SHELL_NAMES)
        self.assertIs(cleanup.is_worker_process, procs.is_worker_process)
        self.assertIs(resources.SHELL_NAMES, procs.SHELL_NAMES)

    def test_process_info_dict_and_non_shell_foreground(self):
        """process_info_dict 将 ProcInfo 转回字典，且 non_shell_foreground 只保留非 shell 前台进程。"""
        procs = self._require_procs()
        from orc.base.terminal import Proc, ProcInfo

        scripts_dir = str(run.CHECKOUT / "skills" / "lead" / "scripts")
        saved_path = list(sys.path)
        self.addCleanup(sys.path.__setitem__, slice(None), saved_path)
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)
        import reclaim

        info = ProcInfo(
            shell_pid=4194400,
            foreground=(
                Proc(4194400, "zsh", ("zsh",), "/w"),
                Proc(4194401, "node", ("node", "a.js"), "/w"),
            ),
        )
        got = procs.process_info_dict(info)
        self.assertEqual(
            got,
            {
                "shell_pid": 4194400,
                "foreground_processes": [
                    {"pid": 4194400, "name": "zsh", "argv": ["zsh"], "cwd": "/w"},
                    {"pid": 4194401, "name": "node", "argv": ["node", "a.js"], "cwd": "/w"},
                ],
            },
        )
        self.assertEqual(
            reclaim.non_shell_foreground(got),
            [{"pid": 4194401, "name": "node", "argv": ["node", "a.js"], "cwd": "/w"}],
        )

    def test_board_loads_deployed_reclaim_by_path(self):
        """看板子进程按路径加载无上层 orc/ 的已投递 reclaim.py，照常可用且共享 SHELL_NAMES。"""
        tmp = Path(tempfile.mkdtemp(prefix="base-procs-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        cwd = tmp / "cwd"
        cwd.mkdir()
        home = tmp / "hm"
        home.mkdir()
        deployed_scripts = tmp / "d1" / "d2" / "d3" / "scripts"
        shutil.copytree(
            run.CHECKOUT / "skills" / "lead" / "scripts",
            deployed_scripts,
            ignore=shutil.ignore_patterns("__pycache__"),
        )

        code = (
            "import json, os, shutil, sys\n"
            "os.environ.pop('ORCBOARD_HOME', None)\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import resources\n"
            "from orc.base import procs\n"
            "mod = resources._load_reclaim(sys.argv[2])\n"
            "print(json.dumps({\n"
            "    'env_home': os.environ.get('ORCBOARD_HOME'),\n"
            "    'which_orcboard': shutil.which('orcboard'),\n"
            "    'loaded': mod is not None,\n"
            "    'same_shells': mod is not None and mod.SHELL_NAMES is procs.SHELL_NAMES,\n"
            "}))\n"
        )
        done = run.run(
            [sys.executable, "-I", "-c", code, str(run.CHECKOUT), str(deployed_scripts / "audit.py")],
            cwd=cwd,
            env={"HOME": str(home), "ORCBOARD_HOME": ""},
        )
        self.assertEqual(done.code, 0, _shown(done))
        self.assertEqual(done.err, "", _shown(done))
        payload = json.loads(done.out)
        self.assertIsNone(payload["env_home"], payload)
        self.assertIsNone(payload["which_orcboard"], payload)
        self.assertTrue(payload["loaded"], payload)
        self.assertTrue(payload["same_shells"], payload)


if __name__ == "__main__":
    unittest.main()
