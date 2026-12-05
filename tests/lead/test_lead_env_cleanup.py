"""清理 `cleanup.py --close-finished` 认的工作区、`reclaim.lead_pane_ids` 认的调用者窗格，都经底座取并裁掉两头空白（#210）。

两处原来直接读 `HERDR_WORKSPACE_ID`、`HERDR_PANE_ID`，改成经底座 `terminal.current_place()`、`terminal.current_ref()`。
底座对全空白不裁（`orc/base/_herdr.py`），所以两处自己裁：全空白当没有。

- 清理：子进程里先把底座的当前工作区换成固定的值（`BASE_STUB`），再照命令行原样跑检出里的 `cleanup.py`；子进程的
  环境从零拼（`tests.support.run`），不带 `HERDR_WORKSPACE_ID`，除非用例明说。世界照搬 `test_base_audit_cleanup` 的
  `build_world`（工作区 `w1` 里做完的工人 `orc-x7` 在 `w1:t2`，另有领队、在干活的工人和前台跑着 node 的窗口），断言
  只看退出码、输出的整行和假 herdr 关掉的标签页。标「真路径」的子用例不打桩，经真的底座读环境变量，今天就绿。
- 领队窗格：在进程里调 `reclaim.lead_pane_ids`，只给 `terminal.current_ref` 打桩；测试进程里没有 `HERDR_*`
  （`tests/_isolation.py` 清掉了）。

改动前两处直接读环境变量，所以「底座报了、环境里没有」的几条今天红；底座报全空白时以底座为准，环境里另留着一个值
也不用（和 #209 钩子的做法一样），所以这几条也是今天红。
"""

import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

from tests.lead import test_base_audit_cleanup as world_kit
from tests.support import fake_herdr as fh
from tests.support.run import CHECKOUT, clear_fakes, lead, run

SCRIPTS = CHECKOUT / "skills" / "lead" / "scripts"
if str(SCRIPTS) not in sys.path:
    sys.path.insert(0, str(SCRIPTS))
import reclaim  # noqa: E402
from orc.base import terminal  # noqa: E402

# 子进程里先换掉底座的两个口子，再按 `__main__` 跑脚本。参数：检出根目录、脚本、当前窗格（JSON）、当前工作区（JSON）、
# 脚本自己的参数……
BASE_STUB = (
    "import json, runpy, sys\n"
    "root, script, ref, place = sys.argv[1:5]\n"
    "sys.path.insert(0, root)\n"
    "from orc.base import terminal\n"
    "terminal.current_ref = lambda: json.loads(ref)\n"
    "terminal.current_place = lambda: json.loads(place)\n"
    "sys.argv = [script, *sys.argv[5:]]\n"
    "runpy.run_path(script, run_name='__main__')\n"
)

MISSING_WORKSPACE = "missing: HERDR_WORKSPACE_ID"

# 这份世界里清理对 `w1` 各标签页的结论（和 `test_base_audit_cleanup` 的同一份世界一致）。
W1_TAB_LINES = [
    "kept: w1:t1 lead lead-pane",
    "closed: w1:t2 orc-x7",
    "kept: w1:t3 orc-x8 working",
    "kept: w1:t4 orc-x9 foreground-process",
]


def shown(done):
    return f"\n退出码 {done.code}\n标准输出：\n{done.out}\n标准错误：\n{done.err}"


class CloseFinishedWorkspaceTest(unittest.TestCase):
    """`cleanup.py --close-finished --yes` 认的工作区：经底座取、裁空白，全空白拒停（#210）。"""

    maxDiff = None

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-env-cleanup-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.w = world_kit.build_world(self.tmp)
        self.runs = 0

    # ------------------------------------------------------------------ 跑

    def argv_tail(self):
        return ["--prefix", "orc", "--repo", str(self.w.project), "--close-finished", "--yes",
                "--coord-dir", str(self.w.coord)]

    def child_env(self, extra):
        """子进程的环境：照 `test_base_audit_cleanup`，不带 `HERDR_*`；extra 明说要带的。每次一份新的空 fake-bin 日志。"""
        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        env = {"AUDIT_SESSION_TEMP_DIR": str(self.w.session_temps), "ORCBOARD_FAKE_BIN_LOG": str(log)}
        env.update(extra)
        return env, log

    def cleanup_via_base(self, *, place, **extra):
        """跑检出里的 `cleanup.py`，底座的当前工作区是 `place`（当前窗格说不在终端里）。"""
        env, log = self.child_env(extra)
        argv = [sys.executable, "-I", "-c", BASE_STUB, CHECKOUT, SCRIPTS / "cleanup.py", json.dumps(None),
                json.dumps(place), *self.argv_tail()]
        done = run(argv, cwd=self.w.project, env=env, path_first=[self.w.stand_ins])
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        return done

    def cleanup_real(self, **extra):
        """真路径：不打桩，底座照常读子进程环境里的 `HERDR_WORKSPACE_ID`。"""
        env, log = self.child_env(extra)
        done = lead("cleanup.py", *self.argv_tail(), cwd=self.w.project, env=env, path_first=[self.w.stand_ins])
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        return done

    # ------------------------------------------------------------------ 问

    def closed_tabs(self):
        return [r["tab"] for r in fh.closed(self.w.herdr) if r["what"] == "tab"]

    @staticmethod
    def tab_lines(lines):
        """输出里关于 `w1` 标签页的那几行（第二个词是标签页编号）。先后跟着假 herdr 列出的先后，用例不比。"""
        return [line for line in lines if line.split()[1:2] and line.split()[1].startswith("w1:t")]

    def assert_closed_only_the_finished_worker(self, done):
        self.assertEqual(done.code, 0, shown(done))
        self.assertCountEqual(self.tab_lines(done.out.splitlines()), W1_TAB_LINES, shown(done))
        self.assertEqual(self.closed_tabs(), ["w1:t2"], shown(done))

    # ------------------------------------------------------------------ 用例

    def test_workspace_comes_from_the_base(self):
        """底座报当前工作区 `w1`、环境里没有 `HERDR_WORKSPACE_ID`：照常收 `w1`，只关做完的 `orc-x7`。"""
        self.assert_closed_only_the_finished_worker(self.cleanup_via_base(place="w1"))

    def test_workspace_with_spaces_is_trimmed(self):
        """底座报的工作区两头带空白（`"  w1  "`）：裁成 `w1`，照常收，只关做完的 `orc-x7`。"""
        self.assert_closed_only_the_finished_worker(self.cleanup_via_base(place="  w1  "))

    def test_blank_workspace_is_refused(self):
        """底座报全空白工作区：报 `missing: HERDR_WORKSPACE_ID`、退出 1，什么都不关；环境里另留着的 `w1` 不用。"""
        done = self.cleanup_via_base(place="   ", HERDR_WORKSPACE_ID="w1")
        self.assertEqual(done.code, 1, shown(done))
        self.assertIn(MISSING_WORKSPACE, done.out.splitlines(), shown(done))
        self.assertEqual(self.closed_tabs(), [], shown(done))

        with self.subTest("真路径：HERDR_WORKSPACE_ID 全空白"):
            real = self.cleanup_real(HERDR_WORKSPACE_ID="   ")
            self.assertEqual(real.code, 1, shown(real))
            self.assertIn(MISSING_WORKSPACE, real.out.splitlines(), shown(real))
            self.assertEqual(self.closed_tabs(), [], shown(real))


class LeadPaneIdsTest(unittest.TestCase):
    """`reclaim.lead_pane_ids`：seat.json 里记的领队窗格，加上底座报的调用者窗格（裁空白，全空白不算）（#210）。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-env-reclaim-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

    def base_says(self, ref):
        """本条用例余下的部分，底座的当前窗格是 `ref`。"""
        patcher = mock.patch.object(terminal, "current_ref", return_value=ref)
        patcher.start()
        self.addCleanup(patcher.stop)

    def repo_with_seat(self, name, pane):
        """一个检出，协作目录 `.scratch/coord/seat.json` 记着领队窗格 `pane`。"""
        repo = self.tmp / name
        coord = repo / ".scratch" / "coord"
        coord.mkdir(parents=True)
        (coord / "seat.json").write_text(json.dumps({"pane_id": pane, "workspace_id": pane.split(":")[0]}),
                                         encoding="utf-8")
        return repo

    def test_caller_pane_comes_from_the_base(self):
        """环境里没有 `HERDR_PANE_ID`、底座报调用者窗格 `w1:p9`：集合里有它。"""
        self.assertNotIn("HERDR_PANE_ID", os.environ, "夹具：测试进程里不该有 HERDR_PANE_ID")
        self.base_says("w1:p9")
        self.assertEqual(reclaim.lead_pane_ids([]), {"w1:p9"})

    def test_caller_pane_with_spaces_is_trimmed(self):
        """底座报的调用者窗格两头带空白（`"  w1:p9  "`）：裁成 `w1:p9` 加进集合。"""
        self.base_says("  w1:p9  ")
        self.assertEqual(reclaim.lead_pane_ids([]), {"w1:p9"})

    def test_blank_caller_pane_is_not_added(self):
        """底座报全空白：不加进集合（集合为空）；环境里另留着的 `w1:p2` 不用。"""
        self.base_says("   ")
        with mock.patch.dict(os.environ, {"HERDR_PANE_ID": "w1:p2"}):
            self.assertEqual(reclaim.lead_pane_ids([]), set())

    def test_caller_pane_joins_the_seat_panes(self):
        """两个检出的 seat.json 各记一个领队窗格（`w1:p1`、`w2:p4`），底座报调用者窗格 `w3:p2`：三个都在。"""
        repos = [self.repo_with_seat("storefront", "w1:p1"), self.repo_with_seat("billing", "w2:p4")]
        self.base_says("w3:p2")
        self.assertEqual(reclaim.lead_pane_ids(repos), {"w1:p1", "w2:p4", "w3:p2"})


if __name__ == "__main__":
    unittest.main()
