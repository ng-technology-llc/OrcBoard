"""`orcboard lead` 起领队窗口的安全网（#129）：新窗口里带了什么环境、谁收到了什么话。

只经 `run.orcboard` 在子进程里起入口，herdr 是 `tests/support/fake_herdr.py` 的假世界。断言只看两样：假世界里的
状态（工作区、标签页、窗格的环境、AI、收到的话、关掉的东西），和进程的退出码、输出。不 mock 产品代码。

每条用例在临时目录里摆好：临时家目录下的 `project/<项目>` 是主检出（真 git 仓库，提交过一次）；它的
`.scratch/coord/dispatch.json` 是拦截设置；领队技能的替身是 `<临时目录>/skill/scripts/roles.py`，旁边的
`shim/gh`、`shim/git` 是外壳目录里的两个可执行文件。
"""

import json
import os
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_herdr as fh
from tests.support import run

PROJECT = "shop-demo"
LEAD = "lead-shop-demo"

# 领队技能 roles.py 的替身：只会回答 `get lead`。
ROLES_PY = """import sys

if sys.argv[1:] == ["get", "lead"]:
    print("--kind claude -- --model test-model")
    raise SystemExit(0)
raise SystemExit(2)
"""
SHIM = "#!/bin/sh\nexit 0\n"
BROKEN_JSON = '{"privacy": "required"'


class LeadLaunchCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.root = Path(tempfile.mkdtemp(prefix="orcboard-lead-launch-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        self.home = self.root / "home"
        self.main = self.home / "project" / PROJECT
        self.main.mkdir(parents=True)
        self.git("init", "-q")
        (self.main / "README.md").write_text("# demo\n", encoding="utf-8")
        self.git("add", "-A")
        self.git("commit", "-q", "-m", "init")
        scripts = self.root / "skill" / "scripts"
        self.shim = str(scripts / "shim")
        (scripts / "shim").mkdir(parents=True)
        self.roles_py = scripts / "roles.py"
        self.roles_py.write_text(ROLES_PY, encoding="utf-8")
        for name in ("gh", "git"):
            shim = scripts / "shim" / name
            shim.write_text(SHIM, encoding="utf-8")
            shim.chmod(0o755)
        self.state = fh.new_world(self.root / "herdr")
        fh.install_fake_herdr(self.state)

    # ── 夹具 ──────────────────────────────────────────────────────────
    def git(self, *args):
        done = run.run(["git", "-c", "commit.gpgsign=false", "-c", "core.hooksPath=/dev/null", "-C", self.main,
                        *args], cwd=self.root, env={"HOME": str(self.home)})
        self.assertEqual(done.code, 0, f"夹具里的 git {' '.join(args)} 失败：{done.err}")

    def privacy(self, value):
        coord = self.main / ".scratch" / "coord"
        coord.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(json.dumps({"privacy": value}), encoding="utf-8")

    def broken_setting(self):
        coord = self.main / ".scratch" / "coord"
        coord.mkdir(parents=True, exist_ok=True)
        (coord / "dispatch.json").write_text(BROKEN_JSON, encoding="utf-8")

    def existing_workspace(self):
        """工作区 w1（名字是项目名），一个标签页里一个窗格，停在主检出。"""
        fh.add_workspace(self.state, "w1", label=PROJECT, cwd=self.main)
        fh.add_tab(self.state, "w1:t1", ws="w1", label="shell")
        fh.add_pane(self.state, "w1:p1", tab="w1:t1", cwd=self.main)

    # ── 被测调用 ──────────────────────────────────────────────────────
    def lead(self):
        done = run.orcboard("lead", PROJECT, cwd=self.root, env={
            "HOME": str(self.home),
            "ORCBOARD_ROLES_PY": str(self.roles_py),
            "GIT_CEILING_DIRECTORIES": str(self.root),
        })
        # 每条用例都核：外壳目录连着后面的 PATH 不出现在输出里。
        self.assertNotIn(self.shim + os.pathsep, done.out, "标准输出里带出了 PATH 的值")
        self.assertNotIn(self.shim + os.pathsep, done.err, "标准错误里带出了 PATH 的值")
        return done

    # ── 读假世界 ──────────────────────────────────────────────────────
    def world(self):
        return fh.load(self.state)["machines"][""]

    def agents(self):
        """{AI 名字: 窗格}。"""
        return {agent["name"]: pane for pane, agent in self.world()["agents"].items()}

    def panes_of(self, tab_id):
        return [pane for pane, entry in self.world()["panes"].items() if entry["tab"] == tab_id]

    def prompts(self):
        return [record for record in fh.load(self.state)["records"] if record["action"] == "prompt"]

    def new_tab(self, before):
        """比 before 多出来的唯一一个标签页。"""
        added = [tab for tab in fh.tabs(self.state) if tab["tab_id"] not in before]
        self.assertEqual(len(added), 1, f"应当多出一个标签页：{added}")
        return added[0]

    # ── 断言 ──────────────────────────────────────────────────────────
    def assert_guarded(self, pane):
        env = fh.env_of(self.state, pane)
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        path = env.get("PATH")
        self.assertIsNotNone(path, "新窗口没带 PATH")
        entries = path.split(os.pathsep)
        self.assertEqual(entries[0], self.shim, "外壳目录要排在 PATH 第一个")
        self.assertEqual(entries.count(self.shim), 1, "外壳目录在 PATH 里只出现一次")


class ExistingWorkspaceTest(LeadLaunchCase):
    def setUp(self):
        super().setUp()
        self.existing_workspace()

    def test_required_new_tab_carries_guard_and_lead_gets_prompt(self):
        """已有工作区、required：开一个 lead 标签页，窗格带拦截环境，上面的 lead-<项目> 收到 /lead。"""
        self.privacy("required")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        tab = self.new_tab({"w1:t1"})
        self.assertEqual(tab["label"], "lead")
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state, ws="w1")], ["w1:t1", tab["tab_id"]])
        panes = self.panes_of(tab["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assert_guarded(panes[0])
        self.assertEqual(self.agents().get(LEAD), panes[0], "lead-<项目> 要起在新窗格上")
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])

    def test_off_new_tab_has_no_privacy_env(self):
        """privacy 是 off：照常启动，新窗格的环境里没有 LEAD_PRIVACY。"""
        self.privacy("off")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        panes = self.panes_of(self.new_tab({"w1:t1"})["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assertNotIn("LEAD_PRIVACY", fh.env_of(self.state, panes[0]))

    def test_broken_setting_opens_nothing(self):
        """dispatch.json 不是合法 JSON：退出 1，不开工作区、不开标签页、不起 AI，输出里点出 dispatch.json。"""
        self.broken_setting()
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(list(self.world()["workspaces"]), ["w1"])
        self.assertEqual([t["tab_id"] for t in fh.tabs(self.state)], ["w1:t1"])
        self.assertEqual(self.agents(), {})
        self.assertIn("dispatch.json", done.out + done.err)

    def test_current_lead_is_succeeded_by_next_lead(self):
        """已有现任领队：新 AI 叫 next-lead-…，收到 /lead succeed <现任的窗格>；现任什么都没收到。"""
        self.privacy("required")
        fh.add_agent(self.state, "w1:p1", name=LEAD)
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        successors = [name for name in self.agents() if name.startswith("next-lead-")]
        self.assertEqual(len(successors), 1, f"应当起一个 next-lead-…：{sorted(self.agents())}")
        self.assertEqual(fh.received(self.state, successors[0]), ["/lead succeed w1:p1"])
        self.assertEqual(fh.received(self.state, LEAD), [])

    def test_agent_start_failure_keeps_tab_and_says_where(self):
        """起 AI 失败：退出 1，新标签页留着不关，输出里有新窗格的编号和 /lead，没人收到话。"""
        self.privacy("required")
        fh.add_failure(self.state, command="agent start", code="agent_not_ready")
        done = self.lead()
        self.assertEqual(done.code, 1, done.out + done.err)
        tab = self.new_tab({"w1:t1"})
        self.assertEqual(fh.closed(self.state), [])
        panes = self.panes_of(tab["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assertIn(panes[0], done.out + done.err)
        self.assertIn("/lead", done.out + done.err)
        self.assertEqual(self.prompts(), [])


class NewWorkspaceTest(LeadLaunchCase):
    def test_required_new_workspace_carries_guard_and_lead_gets_prompt(self):
        """没有工作区、required：新建一个名字是项目名的工作区，窗格带拦截环境，lead-<项目> 收到 /lead。"""
        self.privacy("required")
        done = self.lead()
        self.assertEqual(done.code, 0, done.out + done.err)
        spaces = self.world()["workspaces"]
        self.assertEqual([ws["label"] for ws in spaces.values()], [PROJECT])
        tabs = fh.tabs(self.state, ws=next(iter(spaces)))
        self.assertEqual(len(tabs), 1)
        panes = self.panes_of(tabs[0]["tab_id"])
        self.assertEqual(len(panes), 1)
        self.assert_guarded(panes[0])
        self.assertEqual(self.agents().get(LEAD), panes[0], "lead-<项目> 要起在新窗格上")
        self.assertEqual(fh.received(self.state, LEAD), ["/lead"])


if __name__ == "__main__":
    unittest.main()
