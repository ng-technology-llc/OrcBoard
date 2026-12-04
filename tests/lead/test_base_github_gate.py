"""派前的闸 `ticket-gate.py` 的对外行为：读 GitHub 上的单、经 herdr 数在跑的单、全量输出、单查一张的退出码、
读不到时不放行（#61）。

接下来领队脚本起 `gh` 要改成经底座一处起，闸经 herdr 数在跑的单（`ticket-gate.py:132`、`:166`）要改调底座的终端
口子，出错时的退出码也要统一。派活前 `go.py start` 跑 `ticket-gate.py --check <N>`，退出码不是 0 就不派
（`go.py:12-14`）。这里的用例在改动前把这些行为钉住，尤其是出错时的退出码和「读不到就不放行」。

脚本经 `tests.support.run.lead` 从命令行起；`gh` 是 `tests.support.fake_github` 的假 gh，`herdr` 是
`tests.support.fake_herdr` 的假 herdr（两个都装，闸每次都经 herdr 数在跑的单）。断言只看退出码、输出的整行、
协作目录的文件、假 GitHub 的调用记录。仓库名、单子正文都是编的。

当前目录是一个临时目录（不是 git 仓库），协作目录是 `<tmp>/coord`，经 `--coord-dir` 传。六张单都建在
2026-12-01，晚于闸开始查 `值得做`、`负责`、`先后理由` 的时间。
"""

import json
import shutil
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_github as fg
from tests.support import fake_herdr as fh
from tests.support.run import clear_fakes, lead

REPO = "example-org/demo"
CREATED = "2026-12-01T08:00:00Z"
LABEL = "ready-for-agent"

# 六张单的单号。
A, B, C, D, E, F = 11, 12, 13, 14, 15, 16

C_REASON = "要用 A 写下的说明页"
F_NOTE = "以下文件按需要再定"


def body(owner, *, files, deps=("- 无",), reasons=(), risk="低：只改一处", source="来源：R1"):
    """照今天闸要的格式写一张单的正文。`deps=None` 时整节 `## 依赖` 不写；`reasons` 为空时 `## 先后理由` 不写。"""
    parts = [source, "", "## 负责", "", f"- {owner}", "", "## 要做的事", "", "- 编的事", "",
             "## 验收", "", "- 编的验收", ""]
    if deps is not None:
        parts += ["## 依赖", "", *deps, ""]
    if reasons:
        parts += ["## 先后理由", "", *reasons, ""]
    parts += ["## 可写的文件", "", *files, "", "## 风险", "", risk, "", "## 合入后确认", "", "- 编的确认", ""]
    return "\n".join(parts)


TICKETS = {
    A: ("编的说明页", body("说明页的第一节", files=["- `docs/a.md`"])),
    B: ("编的缺节单", body("缺依赖的那一节", files=["- `docs/b.md`"], deps=None)),
    C: ("编的后手单", body("说明页的第二节", files=["- `docs/c.md`"], deps=[f"- #{A}"],
                         reasons=[f"- #{A}：{C_REASON}"])),
    D: ("编的代码单一", body("代码的前半", files=["- `src/x.py`"])),
    E: ("编的代码单二", body("代码的后半", files=["- `src/x.py`"])),
    F: ("编的混写单", body("文件清单混了说明", files=["- `docs/f.md`", f"- {F_NOTE}"])),
}

WAIT_C = f"wait: #{C} 等 #{A} 合入：{C_REASON}"
WAIT_E = f"wait: #{E} 同车道 #{D} src/x.py"
MISSING_B = f"missing: #{B} 依赖"
MISSING_F = f"missing: #{F} 可写的文件"
BAD_F = f"bad-line: #{F} 可写的文件 「- {F_NOTE}」 应为 - `<路径>` 或仅一行 - 无"
RISK_D = f"risk: #{D} low but writes code src/x.py"
RISK_E = f"risk: #{E} low but writes code src/x.py"

# 第 1 条：没有在跑的单时的全量输出（照今天的代码在临时目录里跑出来的样子，手写）。
FULL_LINES = [
    f"overlap: #{D} #{E} src/x.py",
    f"merge: #{D} #{E} src/x.py",
    f"order: #{D} before #{E}",
    WAIT_C,
    WAIT_E,
    f"startable: #{A}",
    f"startable: #{D}",
    MISSING_B,
    MISSING_F,
    BAD_F,
    RISK_D,
    RISK_E,
]

# 第 3 条：D 在跑时的全量输出。D 不再是候选：没有 startable: #D，没有 merge: 那一行，E 排在 D 后面。
RUNNING_D_LINES = [
    f"overlap: #{D} #{E} src/x.py",
    f"order: #{D} before #{E}",
    WAIT_C,
    WAIT_E,
    f"startable: #{A}",
    MISSING_B,
    MISSING_F,
    BAD_F,
    RISK_D,
    RISK_E,
]

# gate-last.json 里各项（`ticket-gate.py:754-790`），和上面的输出行一一对应，手写。
SNAPSHOT_KEYS = ["at", "missing", "repo", "review_needed", "running", "startable", "version", "wait"]
SNAPSHOT_WAIT = [
    {"issue": C, "reason": f"等 #{A} 合入：{C_REASON}"},
    {"issue": E, "reason": f"同车道 #{D} src/x.py"},
]
SNAPSHOT_MISSING = [{"issue": B, "what": "依赖"}, {"issue": F, "what": "可写的文件"}]


class GateCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-github-gate-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.work = self.tmp / "work"
        self.work.mkdir()
        self.coord = self.tmp / "coord"
        self.coord.mkdir()
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.state = fg.new_world(self.tmp / "world" / "state.json", repo=REPO)
        for number, (title, text) in TICKETS.items():
            fg.add_issue(self.state, number, title=title, body=text, labels=[LABEL], created_at=CREATED)
        fg.install_fake_gh(self.state)
        self.herdr = fh.new_world(self.tmp / "herdr")
        fh.add_workspace(self.herdr, "w1", label="编的工作区", cwd=self.work)
        fh.install_fake_herdr(self.herdr)
        self.snapshot = self.coord / "gate-last.json"

    # ------------------------------------------------------------------ 夹具

    def gate(self, *args):
        return lead("ticket-gate.py", "--repo", REPO, *args, "--coord-dir", self.coord,
                    cwd=self.work, env={"HOME": str(self.home)})

    def read_snapshot(self):
        return json.loads(self.snapshot.read_text(encoding="utf-8"))

    def assert_snapshot(self, *, startable, running):
        snap = self.read_snapshot()
        self.assertEqual(sorted(snap), SNAPSHOT_KEYS)
        self.assertEqual(snap["version"], 1)
        self.assertEqual(snap["repo"], REPO)
        self.assertEqual(snap["running"], running)
        self.assertEqual(snap["startable"], startable)
        self.assertEqual(snap["review_needed"], [])
        self.assertEqual(snap["wait"], SNAPSHOT_WAIT)
        self.assertEqual(snap["missing"], SNAPSHOT_MISSING)

    def assert_full_run(self, done, lines):
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), lines)
        self.assertEqual(done.err, "")

    # ------------------------------------------------------------------ 用例

    def test_1_full_run_prints_every_line_and_writes_the_snapshot(self):
        """全量输出：`ticket-gate.py:1739-1787` 按固定先后打印，`:1680-1691` 写 `gate-last.json`。"""
        done = self.gate()
        self.assert_full_run(done, FULL_LINES)
        self.assert_snapshot(startable=[A, D], running=[])
        # 快照里的等待、缺节和输出里 wait:、missing: 那几行说的是一回事。
        snap = self.read_snapshot()
        self.assertEqual([f"wait: #{w['issue']} {w['reason']}" for w in snap["wait"]], [WAIT_C, WAIT_E])
        self.assertEqual([f"missing: #{m['issue']} {m['what']}" for m in snap["missing"]], [MISSING_B, MISSING_F])

    def test_2_check_exits_0_or_3_and_issue_always_exits_0(self):
        """单查一张：`--check` 能派退出 0、不能派退出 3（`ticket-gate.py:1698-1734`），都写快照（`:1686`）；
        `--issue` 走全量打印那条路，固定退出 0（`:1789`），不写快照。"""
        done = self.gate("--check", str(A))
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"startable: #{A}"])
        self.assert_snapshot(startable=[A, D], running=[])

        self.snapshot.unlink()
        done = self.gate("--check", str(B))
        self.assertEqual(done.code, 3, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [MISSING_B])
        self.assert_snapshot(startable=[A, D], running=[])

        self.snapshot.unlink()
        done = self.gate("--issue", str(A))
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"startable: #{A}"])
        self.assertFalse(self.snapshot.exists())

        done = self.gate("--issue", str(B))
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [MISSING_B])
        self.assertFalse(self.snapshot.exists())

    def test_3_running_ticket_holds_its_lane(self):
        """在跑的单占车道：herdr 里的标签页 `orc-x<D>`（`ticket-gate.py:107-124`、`:132`）让 D 不再能派，
        E 排在 D 后面（`:1646-1652`）；`--check <D>` 打 `running: #D`、退出 3（`:1700-1702`）。"""
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label=f"orc-x{D}")
        done = self.gate()
        self.assert_full_run(done, RUNNING_D_LINES)
        self.assert_snapshot(startable=[A], running=[D])

        done = self.gate("--check", str(D))
        self.assertEqual(done.code, 3, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"running: #{D}"])

    def test_3b_running_ticket_known_only_by_agent_name(self):
        """只靠 AI 名认出的在跑单：标签页名和单号无关，窗格上 AI 的名字是 `orc-x<D>`（`ticket-gate.py:166`
        的 `herdr agent list`）；`--check <D>` 打 `running: #D`、退出 3（`:1700-1702`）。"""
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="编的标签页")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.work)
        fh.add_agent(self.herdr, "w1:p1", name=f"orc-x{D}")
        done = self.gate("--check", str(D))
        self.assertEqual(done.code, 3, done.out + done.err)
        self.assertEqual(done.out.splitlines(), [f"running: #{D}"])

    def test_4_unreadable_github_lets_nothing_through(self):
        """GitHub 读不到时不放行：`ticket-gate.py:488-512` 抛 `GhError`，`:1314-1323` 打到标准错误、退出 2，
        不打任何 `startable:`，也不写快照。"""
        fg.set_quota(self.state, "graphql", remaining=0)
        for args in ((), ("--check", str(A))):
            with self.subTest(args=args):
                done = self.gate(*args)
                self.assertEqual(done.code, 2, done.out + done.err)
                self.assertTrue(done.err.startswith("error: gh issue list: "), done.err)
                self.assertEqual(len(done.err.splitlines()), 1, done.err)
                self.assertNotIn("startable:", done.out)
                self.assertEqual(done.out, "")
                self.assertFalse(self.snapshot.exists())
        # 确实问过 GitHub：每次调用都是读单子的 `issue list`，都因额度用完失败。
        calls = fg.calls(self.state)
        self.assertTrue(calls)
        for call in calls:
            self.assertEqual(call["argv"][:2], ["issue", "list"], call)
            self.assertNotEqual(call["exit"], 0, call)


if __name__ == "__main__":
    unittest.main()
