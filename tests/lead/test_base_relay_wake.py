"""接力 `relay.py` 收实现者标签页、工人出错叫醒领队的对外行为（#80）。

接下来接力起 herdr 的地方要改调底座的终端口子。按名字收实现者标签页时认错一个，就会关掉别的单正在干的工人或领队；
认不出工人出错、或认出了却不叫醒，那张单就停在那里没人管。这里在改动前把这两件事钉住。

世界由 `tests.support.relay_world`（#62）摆：假 GitHub（#56）、假 herdr（#55）、临时目录里的真 git 仓库。接力照
`world.relay_argv()` 起、经 `tests.support.run`。断言只看退出码、输出的整行、协作目录里的状态文件、假 GitHub 的状态
和调用记录、假 herdr 关掉的标签页和现有的标签页。

两个坑：

- 第 2 条实现者一定要是 `working`。是 `idle` 时，候选全是 Claude，接力会原地等额度（日志 `QUOTA-WAIT start`），要等
  额度重置后再过 1 小时、或 6 小时硬上限才叫醒，都没有参数能缩，测试会挂到命令上限。
- 第 2 条今天走的路：认出额度用完 → 报告用完 → 想换人再派 → 旧标签页上的工人还在干，关不掉 → 再派时
  `roles.py dispatch implement --new-tab` 报 `failed: tab exists <标签页>` → 叫醒。所以只派了一次，没有真派出第二个
  工人。普通出错那条路打的是同一行 `wake: worker-error …`，要靠 `relay-7.json` 的 `auto_redispatches` 分辨。
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github, fake_herdr, relay_world
from tests.support.run import clear_fakes, run

# 第 1 条另摆的两样：领队自己的标签页（窗格是 `world.env` 里的 `HERDR_PANE_ID`），别的单的工人标签页。
LEAD_TAB = "w1:t1"
OTHER_ISSUE = 8
OTHER_TAB, OTHER_PANE, OTHER_NAME = "w1:t8", "w1:p8", "orc-x8"

# 编的「额度用完」画面，只用来对上接力认额度用完的规则。
QUOTA_LINE = "⎿  You've hit your usage limit · resets 3pm (UTC)"


def _explain(world, done):
    """断言失败时附上的排查材料：接力的输出尾巴、假评审脚本的输出。"""
    exec_log = world.herdr_state.parent / "exec.log"
    exec_text = exec_log.read_text(encoding="utf-8", errors="replace") if exec_log.exists() else ""
    return (f"\n--- relay stdout ---\n{done.out[-2000:]}\n--- relay stderr ---\n{done.err[-4000:]}"
            f"\n--- exec.log ---\n{exec_text[-2000:]}")


def _relay_state(world):
    return json.loads((world.coord / "relay-7.json").read_text(encoding="utf-8"))


class CloseOnlyOwnTabsCase(unittest.TestCase):
    """评审通过后接力按名字收实现者 `orc-x7` 的标签页，领队的、别的单的、接力自己的都不动，评审在干就留着。"""

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(clear_fakes)
        cls.tmp = Path(tempfile.mkdtemp(prefix="base-relay-wake-close-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        world = relay_world.build(cls.tmp)
        state = world.herdr_state
        lead_pane = world.env["HERDR_PANE_ID"]
        fake_herdr.add_tab(state, LEAD_TAB, ws=relay_world.WORKSPACE, label="lead")
        fake_herdr.add_pane(state, lead_pane, tab=LEAD_TAB, cwd=world.proj)
        fake_herdr.add_agent(state, lead_pane, kind="claude", status="working")
        fake_herdr.add_tab(state, OTHER_TAB, ws=relay_world.WORKSPACE, label=OTHER_NAME)
        fake_herdr.add_pane(state, OTHER_PANE, tab=OTHER_TAB, cwd=world.proj)
        fake_herdr.add_agent(state, OTHER_PANE, name=OTHER_NAME, kind="claude", status="working")
        fake_github.add_issue(world.github_state, OTHER_ISSUE, title="编的另一张单", body="编的正文")
        cls.world = world
        cls.done = run(world.relay_argv(), cwd=world.proj, env=world.env)

    def closed_tabs(self):
        return [r["tab"] for r in fake_herdr.closed(self.world.herdr_state) if r.get("what") == "tab"]

    def test_round_merges(self):
        self.assertEqual(self.done.code, 0, _explain(self.world, self.done))
        self.assertEqual(_relay_state(self.world).get("step"), "merged", _explain(self.world, self.done))

    def test_implementer_tab_closed(self):
        self.assertIn(relay_world.IMPLEMENTER_TAB, self.closed_tabs(), _explain(self.world, self.done))

    def test_other_tabs_untouched(self):
        closed = self.closed_tabs()
        for tab in (LEAD_TAB, OTHER_TAB, relay_world.RELAY_TAB):
            self.assertNotIn(tab, closed, _explain(self.world, self.done))
        closed_panes = [r["pane"] for r in fake_herdr.closed(self.world.herdr_state) if r.get("what") == "pane"]
        for pane in (self.world.env["HERDR_PANE_ID"], OTHER_PANE, relay_world.RELAY_PANE):
            self.assertNotIn(pane, closed_panes, _explain(self.world, self.done))

    def test_working_reviewer_kept(self):
        labels = [tab["label"] for tab in fake_herdr.tabs(self.world.herdr_state)]
        self.assertIn(relay_world.REVIEWER_NAME, labels, _explain(self.world, self.done))
        self.assertIn(OTHER_NAME, labels)
        self.assertIn(relay_world.RELAY_NAME, labels)
        self.assertNotIn(relay_world.IMPLEMENTER_NAME, labels)


class WorkerQuotaWakesLeadCase(unittest.TestCase):
    """实现者在干、屏幕停在额度用完、角色表里没有备用：接力认出额度用完，换不了人就叫醒领队，不合并。"""

    @classmethod
    def setUpClass(cls):
        cls.addClassCleanup(clear_fakes)
        cls.tmp = Path(tempfile.mkdtemp(prefix="base-relay-wake-quota-"))
        cls.addClassCleanup(shutil.rmtree, cls.tmp, ignore_errors=True)
        world = relay_world.build(cls.tmp, implementer_done=False)
        fake_herdr.set_status(world.herdr_state, relay_world.IMPLEMENTER_NAME, "working")
        fake_herdr.set_screen(world.herdr_state, world.implementer_pane, f"编的上一段输出\n{QUOTA_LINE}\n")
        cls.world = world
        cls.done = run(world.relay_argv(), cwd=world.proj, env=world.env)

    def test_exits_one_with_wake_line(self):
        self.assertEqual(self.done.code, 1, _explain(self.world, self.done))
        prefix = "wake: worker-error issue=7 role=implement agent=orc-x7 line="
        lines = [line for line in self.done.out.splitlines() if line.startswith(prefix)]
        self.assertEqual(len(lines), 1, _explain(self.world, self.done))

    def test_state_woken_after_quota_redispatch(self):
        state = _relay_state(self.world)
        self.assertEqual(state.get("step"), "woken", _explain(self.world, self.done))
        self.assertEqual(state.get("auto_redispatches"), {"implement": 1}, _explain(self.world, self.done))

    def test_nothing_merged(self):
        merges = [call["argv"] for call in fake_github.calls(self.world.github_state)
                  if call["argv"][:2] == ["pr", "merge"]]
        self.assertEqual(merges, [])
        github = fake_github.load(self.world.github_state)
        self.assertEqual(github["issues"]["7"]["state"], "OPEN")


if __name__ == "__main__":
    unittest.main()
