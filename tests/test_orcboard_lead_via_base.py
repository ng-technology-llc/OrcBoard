"""`orcboard lead` 起的每一次 herdr 都经底座（#130）：先写的红测试。

herdr 是 `tests/support/fake_herdr.py` 的假世界：它是真的被起的程序，每被起一次就往状态旁边的 `calls.jsonl`
记一行参数，不管调用方是经底座、`subprocess.run` 还是别的办法起的它。

验收条目在哪里：
- 每一次 herdr 都经 `orc.base._herdr._run`：`test_every_herdr_call_goes_through_the_base`。在测试进程里载入
  `orcboard`（照 `tests/test_orcboard_lead_guard.py` 的载法），`_run` 外面包一层只记录、照常往下调的替身，
  跑「已有工作区」和「新建工作区」各一遍；经 `_run` 的参数要和假世界记下的逐条对得上。
- `orcboard` 里不再有自己的 `herdr` 函数：`test_orcboard_has_no_herdr_function`。
- herdr 服务没起时只打一行话、退出 1、没有回溯：`test_herdr_down_prints_one_line`。经 `run.orcboard` 在子进程里起，
  标准输出和标准错误合起来看。改动前就是绿的，护着它不退步。

每条用例在临时目录里摆好：临时家目录下的 `project/<项目>` 是主检出（真 git 仓库，提交过一次），拦截设置是
`required`；领队技能的替身是 `<临时目录>/skill/scripts/roles.py`，旁边的 `shim/gh`、`shim/git` 是外壳目录里的两个
可执行文件。假世界里另有一个别的项目的工作区，上面坐着它自己的领队。
"""

import contextlib
import importlib
import importlib.machinery
import importlib.util
import inspect
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run

REPO_ROOT = Path(__file__).resolve().parent.parent

PROJECT = "shop-demo"
LEAD = "lead-shop-demo"
OTHER = "notes-app"

# 领队技能 roles.py 的替身：只会回答 `get lead`。
ROLES_PY = """import sys

if sys.argv[1:] == ["get", "lead"]:
    print("--kind claude -- --model test-model --effort high")
    raise SystemExit(0)
raise SystemExit(2)
"""
SHIM = "#!/bin/sh\nexit 0\n"

# Git 钩子会带上这些变量，留着会让临时仓库里的 git 认错仓库；另两个会改变 `orcboard lead` 读到的设置。
DROPPED_ENV = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
               "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES", "ORCBOARD_ROLES", "LEAD_PRIVACY")

# 开窗口、起 AI、发话：每一遍 `orcboard lead` 都少不了的三步，用来确认这一遍真的走到了头。
LAUNCH_STEPS = {
    "已有工作区": (("tab", "create"), ("agent", "start"), ("agent", "prompt")),
    "新建工作区": (("workspace", "create"), ("agent", "start"), ("agent", "prompt")),
}

_cli = None


def load_cli():
    """按文件路径载入没有 .py 后缀的 `orcboard`，不往检出里写字节码。"""
    global _cli
    if _cli is None:
        loader = importlib.machinery.SourceFileLoader("orcboard_lead_via_base_under_test", str(REPO_ROOT / "orcboard"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        keep = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = keep
        _cli = module
    return _cli


def herdr_argv(call):
    """`_run` 的一次调用换成 herdr 收到的参数：远程调用前面多一对 `--machine <机器>`。"""
    machine = call.kwargs.get("machine")
    return (["--machine", machine] if machine else []) + [str(arg) for arg in call.args]


def masked(argv):
    """失败信息里用：PATH 的值不往日志里打。"""
    return ["PATH=<略>" if word.startswith("PATH=") else word for word in argv]


class LeadViaBaseCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.root = Path(tempfile.mkdtemp(prefix="orcboard-lead-via-base-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.main = self.home / "project" / PROJECT
        self.main.mkdir(parents=True)
        self.git("init", "-q")
        (self.main / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        coord = self.main / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "dispatch.json").write_text(json.dumps({"privacy": "required"}), encoding="utf-8")
        scripts = self.root / "skill" / "scripts"
        (scripts / "shim").mkdir(parents=True)
        self.roles_py = scripts / "roles.py"
        self.roles_py.write_text(ROLES_PY, encoding="utf-8")
        for name in ("gh", "git"):
            shim = scripts / "shim" / name
            shim.write_text(SHIM, encoding="utf-8")
            shim.chmod(0o755)
        self.other = self.root / "elsewhere" / OTHER
        self.other.mkdir(parents=True)
        self.new_world("herdr")

    # ── 夹具 ──────────────────────────────────────────────────────────
    def new_world(self, folder):
        """换一个新的假世界（装好假 herdr），里面先有别的项目的工作区和它的领队：真机上不止一个工作区，要找的那个
        不排第一个。"""
        run.clear_fakes()
        world = self.root / folder
        world.mkdir()  # 状态文件和它旁边的 calls.jsonl 都放在这个世界自己的目录里，几个世界不共用一份记录
        self.state = fh.new_world(world)
        fh.install_fake_herdr(self.state)
        fh.add_workspace(self.state, "w2", label=OTHER, cwd=self.other)
        fh.add_tab(self.state, "w2:t1", ws="w2", label="lead")
        fh.add_pane(self.state, "w2:p1", tab="w2:t1", cwd=self.other)
        fh.add_agent(self.state, "w2:p1", name="lead-notes-app")

    def git(self, *args):
        done = run.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-C", self.main,
                        *args], cwd=self.root, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, f"夹具里的 git {' '.join(args)} 失败：{done.err}")

    def existing_workspace(self):
        """工作区 w1（名字是项目名）：一个标签页两个窗格，都停在主检出，第二个窗格上有一个工人。"""
        fh.add_workspace(self.state, "w1", label=PROJECT, cwd=self.main)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="work")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=self.main)
        fh.add_pane(self.state, "w1:p2", tab="w1:t1", cwd=self.main)
        fh.add_agent(self.state, "w1:p2", name="orc-x7", kind="codex")

    def env(self):
        return {"HOME": str(self.home), "ORCBOARD_ROLES_PY": str(self.roles_py),
                "GIT_CEILING_DIRECTORIES": str(self.root)}

    # ── 读假世界 ──────────────────────────────────────────────────────
    def fake_calls(self):
        """假 herdr 每被起一次记下的参数（不含开头的 herdr），依次。"""
        log = Path(self.state).parent / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    # ── 被测调用 ──────────────────────────────────────────────────────
    def lead_in_process(self):
        """在测试进程里跑一次 `orcboard lead <项目>`，`orc.base._herdr._run` 外面包一层只记录的替身。

        返回（退出码, 打印出来的全部文字, 经 `_run` 起的每次 herdr 的参数）。
        """
        cli = load_cli()
        backend = importlib.import_module("orc.base._herdr")
        out, err = io.StringIO(), io.StringIO()
        said = ""
        with mock.patch.dict(os.environ, {**run.fake_env(), **self.env()}), \
                mock.patch.object(backend, "_run", wraps=backend._run) as via_base, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for name in DROPPED_ENV:
                os.environ.pop(name, None)
            try:
                code = cli.main(["lead", PROJECT])
            except SystemExit as stop:  # sys.exit("…") 的字会打到 stderr，退出码是 1
                if stop.code is None or isinstance(stop.code, int):
                    code = stop.code or 0
                else:
                    code, said = 1, str(stop.code)
        text = "\n".join(part for part in (out.getvalue(), err.getvalue(), said) if part)
        return code, text, [herdr_argv(call) for call in via_base.call_args_list]


class EveryHerdrCallGoesThroughTheBaseTest(LeadViaBaseCase):
    def test_every_herdr_call_goes_through_the_base(self):
        """已有工作区、新建工作区各跑一遍：起的每一次 herdr 都经 `_run`，和假世界记下的逐条对得上。"""
        for number, case in enumerate(LAUNCH_STEPS):
            with self.subTest(case):
                self.new_world(f"herdr-{number}")
                if case == "已有工作区":
                    self.existing_workspace()
                code, text, via_base = self.lead_in_process()
                self.assertEqual(code, 0, text)
                self.assertEqual(fh.received(self.state, LEAD), ["/lead"], f"lead-<项目> 应当收到 /lead：\n{text}")
                started = self.fake_calls()
                heads = [tuple(argv[:2]) for argv in started]
                for step in LAUNCH_STEPS[case]:
                    self.assertIn(step, heads, f"这一遍没有起 herdr {' '.join(step)}：{heads}")
                self.assertEqual([masked(argv) for argv in via_base], [masked(argv) for argv in started],
                                 "orcboard lead 起的 herdr 要每一次都经 orc.base._herdr._run")


class NoOwnHerdrFunctionTest(unittest.TestCase):
    def test_orcboard_has_no_herdr_function(self):
        """`orcboard` 不再有自己的 herdr 外包装：载入后的模块里没有叫 `herdr` 的函数。"""
        own = getattr(load_cli(), "herdr", None)
        self.assertFalse(inspect.isfunction(own), "orcboard 里还有自己的 herdr() 函数")


class HerdrDownTest(LeadViaBaseCase):
    def test_herdr_down_prints_one_line(self):
        """herdr 服务没起：退出 1，只打一行带「失败：」和原因的话，没有回溯。"""
        self.existing_workspace()
        fh.set_down(self.state)
        done = run.orcboard("lead", PROJECT, cwd=self.root, env=self.env())
        text = done.out + done.err
        self.assertEqual(done.code, 1, text)
        self.assertNotIn("Traceback", text)
        lines = [line for line in text.splitlines() if line.strip()]
        self.assertEqual(len(lines), 1, f"应当只打一行：\n{text}")
        self.assertIn("失败：", lines[-1])
        self.assertIn("herdr server is not running", lines[-1])


class HcLeadViaBaseTest(LeadViaBaseCase):
    """hc 端 `orcboard lead` 全程经底座 `_hc._run` 调 hc。"""

    def test_every_hc_call_goes_through_the_base_and_down_prints_one_line(self):
        run.clear_fakes()
        hc_state = self.root / "hc" / "state.json"
        fhc.init_state(hc_state)
        fhc.install_fake_hc(hc_state)
        cli = load_cli()
        terminal_mod = importlib.import_module("orc.base.terminal")
        terminal_mod._reset_hc_cooldown()
        hc_backend = importlib.import_module("orc.base._hc")
        out, err = io.StringIO(), io.StringIO()
        with mock.patch.dict(os.environ, {**run.fake_env(), **self.env()}), \
                mock.patch.object(hc_backend, "_run", wraps=hc_backend._run) as via_hc, \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            for name in DROPPED_ENV:
                os.environ.pop(name, None)
            code = cli.main(["lead", PROJECT])
        self.assertEqual(code, 0, out.getvalue() + err.getvalue())
        self.assertGreaterEqual(via_hc.call_count, 3)
        self.assertEqual(fhc.received(hc_state, LEAD), ["/lead"])

        fhc.set_down(hc_state, True)
        down = run.orcboard("lead", PROJECT, cwd=self.root, env={**self.env(), "HC_TERMINAL_ID": "t1"})
        text = down.out + down.err
        self.assertEqual(down.code, 1, text)
        self.assertNotIn("Traceback", text)
        self.assertEqual(len([line for line in text.splitlines() if line.strip()]), 1, text)


class OrcboardCheckoutLeadFallbackTest(unittest.TestCase):
    def test_lead_args_uses_checkout_defaults_and_expands_add_dir(self):
        repo_root = Path(__file__).resolve().parents[1]
        loader = importlib.machinery.SourceFileLoader("orcboard_via_base_def", str(repo_root / "orcboard"))
        spec = importlib.util.spec_from_loader("orcboard_via_base_def", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        clean_env = {
            k: v for k, v in os.environ.items()
            if k not in ("ORCBOARD_ROLES", "ORCBOARD_ROLES_PY", "LEAD_ROLES_LOCAL")
        }
        with mock.patch.dict(os.environ, clean_env, clear=True):
            args, err = mod._lead_args_from_roles_py()
            json_args = mod._lead_args_from_roles_json()
        self.assertIsNone(err, args)
        self.assertIsNotNone(args)
        self.assertIn(str(repo_root / "skills" / "lead"), args)
        self.assertIsNotNone(json_args)
        self.assertIn(str(repo_root / "skills" / "lead"), json_args)


if __name__ == "__main__":
    unittest.main()
