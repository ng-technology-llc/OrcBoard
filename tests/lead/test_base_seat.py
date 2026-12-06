"""领队位子 `seat.py check`、`claim`、`mine` 的对外行为，和「我是谁」怎么决定结果（#59）。

接下来 `seat.py` 调 herdr 的地方和读 `HERDR_PANE_ID`、`HERDR_WORKSPACE_ID` 的地方要改成底座的终端口子和
「我是谁」。位子决定一个项目里谁是领队：查错了会两个领队同时干活，认错了「我」会把自己当成别人。这里的用例在改动前
把行为钉住。

脚本经 `tests.support.run.lead` 从命令行起，`herdr` 是 `tests.support.fake_herdr` 的假 herdr。「我是谁」只经子进程
环境给（`HERDR_PANE_ID`、`HERDR_WORKSPACE_ID`），测试进程自己的环境不动。断言只看退出码、输出的整行、假 herdr 的
状态、协作目录里的 `seat.json`。

夹具：一个临时 git 仓库当项目（一个提交，没有远程），一律以项目为当前目录跑，协作目录是 `<项目>/.scratch/coord/`
（建好）。假 herdr 里两个工作区：`w1`（标签 `demo`，目录是项目）、`w2`（标签 `other`，目录在项目外）；调用者窗格
`w1:p1` 上一个 AI，名字 `lead-demo`，会话编号 `s-1`。
"""

import json
import shutil
import sys
import tempfile
import unittest
from pathlib import Path

from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support.run import CHECKOUT, clear_fakes, lead, run

ME = {"HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"}


class SeatWorld(unittest.TestCase):
    """夹具：临时项目和假 herdr 的世界。这一层不放用例。"""

    # 调用者窗格 w1:p1 上有没有 AI（`agent get w1:p1` 查不查得到）。
    CALLER_AI = True

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-seat-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "project"
        self.project.mkdir()
        self.elsewhere = self.tmp / "elsewhere"
        self.elsewhere.mkdir()
        self.git("init", "-q")
        (self.project / "README.md").write_text("编的项目\n", encoding="utf-8")
        self.git("add", "README.md")
        self.git("commit", "-q", "-m", "init")
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.seat_file = self.coord / "seat.json"

        self.herdr = fh.new_world(self.tmp / "herdr")
        fh.add_workspace(self.herdr, "w1", label="demo", cwd=self.project)
        fh.add_workspace(self.herdr, "w2", label="other", cwd=self.elsewhere)
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="lead")
        fh.add_tab(self.herdr, "w2:t1", ws="w2", label="other")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.project)
        if self.CALLER_AI:
            fh.add_agent(self.herdr, "w1:p1", name="lead-demo", session="s-1")
        fh.install_fake_herdr(self.herdr)

    # ------------------------------------------------------------------ 夹具

    def git(self, *args):
        done = run(["git", *args], cwd=self.project)
        self.assertEqual(done.code, 0, done.err)

    def seat(self, *args, env=None):
        return lead("seat.py", *args, cwd=self.project, env=env)

    def claim(self):
        done = self.seat("claim", env=ME)
        self.assertEqual(done.code, 0, done.out + done.err)
        return done

    def seat_record(self):
        return json.loads(self.seat_file.read_text(encoding="utf-8"))

    def agent_name(self, pane):
        return fh.load(self.herdr)["machines"][""]["agents"][pane].get("name")

    def workspace_label(self, ws):
        return fh.load(self.herdr)["machines"][""]["workspaces"][ws]["label"]


class SeatCase(SeatWorld):
    # ------------------------------------------------------------------ 1. 查位子

    def test_1a_check_free_skips_the_caller(self):
        """`cmd_check` 跳过调用者自己的窗格：`w1:p1` 上的 `lead-demo` 目录在项目下，不跳过就会多出 `possible:`。"""
        done = self.seat("check", env={"HERDR_PANE_ID": "w1:p1"})
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["free"])

    def test_1b_check_taken_when_seat_session_matches(self):
        """`cmd_check`：位子记录的窗格上现在那个 AI 的会话编号和记录对上，才算占着。"""
        fh.add_pane(self.herdr, "w2:p5", tab="w2:t1", cwd=self.elsewhere)
        fh.add_agent(self.herdr, "w2:p5", name="lead-other", session="s-9")
        self.seat_file.write_text(json.dumps({"pane_id": "w2:p5", "agent_session": "s-9"}), encoding="utf-8")
        done = self.seat("check", env={"HERDR_PANE_ID": "w1:p1"})
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["taken: w2:p5 w2 lead-other"])

    def test_1b2_check_free_when_seat_session_is_stale(self):
        """`cmd_check`：记录的窗格上那个 AI 已换了会话编号（旧领队重开过），位子就不算占着。

        `w2:p5` 目录在项目外，名字虽以 `lead-` 开头也不该被报成 `possible:`（`check` 只认目录在项目下的）。
        """
        fh.add_pane(self.herdr, "w2:p5", tab="w2:t1", cwd=self.elsewhere)
        fh.add_agent(self.herdr, "w2:p5", name="lead-other", session="s-8")
        self.seat_file.write_text(json.dumps({"pane_id": "w2:p5", "agent_session": "s-9"}), encoding="utf-8")
        done = self.seat("check", env={"HERDR_PANE_ID": "w1:p1"})
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["free"])

    def test_1c_check_possible_lead_under_the_project(self):
        """`cmd_check`：没有位子记录时，别的工作区里目录在项目下、名字以 `lead-` 开头的 AI 报成 `possible:`。"""
        fh.add_pane(self.herdr, "w2:p6", tab="w2:t1", cwd=self.project)
        fh.add_agent(self.herdr, "w2:p6", name="lead-x", session="s-6")
        done = self.seat("check", env={"HERDR_PANE_ID": "w1:p1"})
        self.assertEqual(done.code, 1, done.out + done.err)
        lines = done.out.splitlines()
        self.assertEqual(len(lines), 1, done.out)
        self.assertTrue(lines[0].startswith("possible: w2:p6 w2 lead-x"), lines[0])

    # ------------------------------------------------------------------ 2. 占位子

    def test_2a_claim_records_me_and_pins_the_label(self):
        """`cmd_claim` 记下调用者的窗格、工作区、会话编号；`pin_workspace_label` 把 `w1` 的标签钉成明写的。"""
        done = self.claim()
        self.assertEqual(done.out.splitlines(), ["claimed: w1:p1"])
        record = self.seat_record()
        self.assertEqual(
            {key: record.get(key) for key in ("pane_id", "workspace_id", "agent_session")},
            {"pane_id": "w1:p1", "workspace_id": "w1", "agent_session": "s-1"},
        )
        pinned = [line for line in done.err.splitlines() if line.startswith("label: pinned w1 ")]
        self.assertEqual(len(pinned), 1, done.err)
        self.assertEqual(pinned[0], "label: pinned w1 demo")
        # 夹具里 w1 的标签本来就是 demo：只看标签证明不了钉过，要看假 herdr 确实收到了对 w1 的改名。
        renames = [
            {key: r.get(key) for key in ("workspace", "label")}
            for r in fh.load(self.herdr)["records"]
            if r["action"] == "rename" and r.get("workspace")
        ]
        self.assertEqual(renames, [{"workspace": "w1", "label": "demo"}])
        self.assertEqual(self.workspace_label("w1"), "demo")

    def test_2c_claim_without_pane_id_refuses(self):
        """`cmd_claim`：没有 `HERDR_PANE_ID` 不占，不写 `seat.json`。"""
        done = self.seat("claim", env={"HERDR_WORKSPACE_ID": "w1"})
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertIn("missing: HERDR_PANE_ID environment variable", done.err.splitlines())
        self.assertFalse(self.seat_file.exists())

    # ------------------------------------------------------------------ 3. 确认还是我的

    def test_3a_mine_same_pane_same_session(self):
        """`cmd_mine`：窗格、会话编号、位子记录三项都对上是 `mine`。"""
        self.claim()
        done = self.seat("mine", env=ME)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines()[:1], ["mine"])
        # 名字已经以 lead- 开头：不改名，标准错误里没有 renamed:。
        self.assertEqual(self.agent_name("w1:p1"), "lead-demo")
        self.assertEqual([line for line in done.err.splitlines() if line.startswith("renamed:")], [])

    def test_3b_mine_other_pane_is_lost(self):
        """`cmd_mine`：换一个窗格（那里另有一个 AI）就不是我的。

        那个 AI 的会话编号故意也是 `s-1`：这一遍只有窗格不同，单靠会话编号判不出来。
        """
        self.claim()
        fh.add_pane(self.herdr, "w1:p2", tab="w1:t1", cwd=self.project)
        fh.add_agent(self.herdr, "w1:p2", name="orc-x1", session="s-1")
        done = self.seat("mine", env={"HERDR_PANE_ID": "w1:p2", "HERDR_WORKSPACE_ID": "w1"})
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines()[:1], ["lost: w1:p1"])

    def test_3c_mine_same_pane_new_session_is_lost(self):
        """`cmd_mine`：同一个窗格，AI 的会话编号换了（重开过），就不是我的。"""
        self.claim()
        fh.set_session(self.herdr, "w1:p1", "s-2")
        done = self.seat("mine", env=ME)
        self.assertEqual(done.code, 1, done.out + done.err)
        self.assertEqual(done.out.splitlines()[:1], ["lost: w1:p1"])

    def test_3d_mine_restores_the_lead_name(self):
        """`restore_lead_name`：名字被改掉时，按调用者工作区的标签改回 `lead-<标签>`，只往标准错误报。"""
        self.claim()
        renamed = run(["herdr", "agent", "rename", "w1:p1", "orc-zz"], cwd=self.project)
        self.assertEqual(renamed.code, 0, renamed.err)
        self.assertEqual(self.agent_name("w1:p1"), "orc-zz")
        done = self.seat("mine", env=ME)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines()[:1], ["mine"])
        self.assertEqual(self.agent_name("w1:p1"), "lead-demo")
        self.assertIn("renamed: lead-demo", done.err.splitlines())


class ClaimWithoutCallerAICase(SeatWorld):
    """`w1:p1` 上没有 AI：`agent get` 查不到调用者。"""

    CALLER_AI = False

    def test_2b_claim_falls_back_to_workspace_env(self):
        """`cmd_claim`：`agent get` 查不到调用者时，工作区从 `HERDR_WORKSPACE_ID` 兜底。"""
        done = self.seat("claim", env=ME)
        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertEqual(done.out.splitlines(), ["claimed: w1:p1"])
        self.assertEqual(self.seat_record().get("workspace_id"), "w1")


class HcSeatDegradationTest(unittest.TestCase):
    """hc 下 seat 忽略 set_alias/rename_place 的 unsupported 并把 ansi 读屏退回 visible。"""

    maxDiff = None

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="seat-hc-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "demo"
        self.project.mkdir()
        done = run(["git", "init", "-q", str(self.project)], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        self.tid = fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="worker-alias",
            template="claude",
            status="idle",
            fg_name="claude",
            fg_argv=["claude"],
            labels={"orc.project": "demo", "orc.kind": "claude", "orc.session_id": "sid-hc-1"},
        )
        self.old_tid = fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t2",
            name="lead-demo-old",
            template="claude",
            status="idle",
            fg_name="claude",
            fg_argv=["claude"],
            screen="\n".join(["────", "❯", "────", "  ? for shortcuts"]),
            history="M7\nHANDED-OFF\n",
            labels={"orc.project": "demo", "orc.kind": "claude"},
        )

    def test_claim_mine_retire_and_ansi_fallback_on_hc(self):
        env = {"HC_TERMINAL_ID": self.tid, "ORC_PROJECT": "demo"}
        claimed = lead("seat.py", "claim", cwd=self.project, env=env)
        self.assertEqual(claimed.code, 0, claimed.out + claimed.err)
        self.assertEqual(claimed.out.splitlines(), [f"claimed: {self.tid}"])
        self.assertNotIn("label-failed:", claimed.err)

        mine = lead("seat.py", "mine", cwd=self.project, env=env)
        self.assertEqual(mine.code, 0, mine.out + mine.err)
        self.assertEqual(mine.out.splitlines()[:1], ["mine"])
        self.assertNotIn("rename-failed:", mine.err)

        # 直接通过子进程验证 read_visible_pane(..., "ansi") 在 hc 报 unsupported 时退回普通 visible。
        probe = run(
            [
                sys.executable,
                "-c",
                "import json, sys; sys.path.insert(0, sys.argv[1]); import seat; "
                "print(json.dumps(seat.read_visible_pane(sys.argv[2], 'ansi')))",
                str(CHECKOUT / "skills" / "lead" / "scripts"),
                self.old_tid,
            ],
            cwd=self.project,
            env=env,
        )
        self.assertEqual(probe.code, 0, probe.out + probe.err)
        self.assertEqual(json.loads(probe.out), ["────", "❯", "────", "  ? for shortcuts"])

        retired = lead("seat.py", "retire", self.old_tid, "--marker", "M7", cwd=self.project, env=env)
        self.assertEqual(retired.code, 0, retired.out + retired.err)
        self.assertEqual(retired.out.splitlines(), [f"closed: {self.old_tid}"])
        self.assertEqual([r["address"] for r in fhc.removed(self.hc)], [self.old_tid])

    def test_handover_subcommand_marks_clears_and_sends_exit_only_on_hc_lead_loop(self):
        """seat.py handover 写/清交接意向标记，仅在 hc + ORCBOARD_LEAD_LOOP=1 下递送 /exit。"""
        coord_dir = self.project / ".scratch" / "coord"
        coord_dir.mkdir(parents=True, exist_ok=True)
        env = {"HC_TERMINAL_ID": self.tid, "ORC_PROJECT": "demo", "ORCBOARD_LEAD_LOOP": "1"}

        # 缺 HANDOFF.md 时拒绝
        missing = lead("seat.py", "handover", "--mark-only", cwd=self.project, env=env)
        self.assertEqual(missing.code, 1, missing.out + missing.err)
        self.assertIn("missing HANDOFF.md", missing.out)

        # 未设 ORCBOARD_LEAD_LOOP 时拒绝原地退出
        (coord_dir / "HANDOFF.md").write_text("正在想：测试\n下一步：交接\n", encoding="utf-8")
        no_loop = lead("seat.py", "handover", "--mark-only", cwd=self.project, env={"HC_TERMINAL_ID": self.tid, "ORC_PROJECT": "demo"})
        self.assertEqual(no_loop.code, 1, no_loop.out + no_loop.err)
        self.assertIn("refused:", no_loop.out)

        # --mark-only 写 handover-exit.json，--clear 清除
        marked = lead("seat.py", "handover", "--mark-only", "--reason", "context_limit", cwd=self.project, env=env)
        self.assertEqual(marked.code, 0, marked.out + marked.err)
        marker_file = coord_dir / "handover-exit.json"
        self.assertTrue(marker_file.is_file())
        marker = json.loads(marker_file.read_text(encoding="utf-8"))
        self.assertEqual(marker["pane_id"], self.tid)
        self.assertEqual(marker["reason"], "context_limit")

        cleared = lead("seat.py", "handover", "--clear", cwd=self.project, env=env)
        self.assertEqual(cleared.code, 0, cleared.out + cleared.err)
        self.assertFalse(marker_file.exists())

        # 完整模式等待 idle/done 后经底座发 /exit
        fhc.add_reaction(self.hc, on="wait", who=self.tid, then=[{"status": "done"}])
        full = lead("seat.py", "handover", "--reason", "batch_done", cwd=self.project, env=env)
        self.assertEqual(full.code, 0, full.out + full.err)
        self.assertEqual(full.out.splitlines(), [f"ok: handover {self.tid}"])
        self.assertTrue(marker_file.is_file())
        self.assertEqual(fhc.received(self.hc, self.tid), ["/exit"])

    def test_check_returns_free_for_same_pane_pre_synced_seat(self):
        """lead-loop 提前同步新 session 到 seat.json 时，本窗格启动 /lead 调 seat.py check 应判 free。"""
        coord_dir = self.project / ".scratch" / "coord"
        coord_dir.mkdir(parents=True, exist_ok=True)
        env = {"HC_TERMINAL_ID": self.tid, "ORC_PROJECT": "demo", "ORCBOARD_LEAD_LOOP": "1"}
        self.assertEqual(lead("seat.py", "retire", self.old_tid, "--marker", "M7", cwd=self.project, env=env).code, 0)
        self.assertEqual(lead("seat.py", "claim", cwd=self.project, env=env).code, 0)
        done = lead("seat.py", "check", cwd=self.project, env=env)
        self.assertEqual((done.code, done.out.splitlines()), (0, ["free"]), done.out + done.err)


# ---------------------------------------------------------------------------
# #282 Bug C3：`orcboard lead-loop` 托管的领队窗格，前台进程是 `python3 … orcboard lead-loop`，真正的 claude 是它的子进程。
# ---------------------------------------------------------------------------

LOOP_ARGV = ["python3", "/opt/orcboard/orcboard", "lead-loop", "--", "--model", "opus"]
HC_SERVER_PID = 4195000
LOOP_PID = 4195001
CLAUDE_PID = 4195002
CHILD_PID = 4195003
CLAUDE2_PID = 4195004
SEP = "─" * 40
IDLE_SCREEN = "\n".join(["编的上一段输出", SEP, "❯", SEP, "  ? for shortcuts"])

# 子进程里按参数给的一组 argv 分别构造 `ProcInfo` 和 herdr 原样字典，打印两种输入下 `foreground_agent_host` 的结果。
HOST_PROBE = (
    "import json, os, sys\n"
    "sys.path.insert(0, sys.argv[1])\n"
    "import seat\n"
    "out = []\n"
    "for argv in json.loads(sys.argv[2]):\n"
    "    name = os.path.basename(argv[0])\n"
    "    proc = seat.terminal.Proc(pid=4195001, name=name, argv=tuple(argv), cwd='/srv/demo')\n"
    "    info = seat.terminal.ProcInfo(shell_pid=None, foreground=(proc,))\n"
    "    raw = {'shell_pid': None, 'foreground_processes': [\n"
    "        {'pid': 4195001, 'name': name, 'argv': list(argv), 'cwd': '/srv/demo'}]}\n"
    "    out.append([seat.foreground_agent_host(info), seat.foreground_agent_host(raw)])\n"
    "print(json.dumps(out))\n"
)


class ForegroundAgentHostTest(unittest.TestCase):
    def test_lead_loop_foreground_counts_as_claude_host(self):
        """`"--"` 之前是 `python* … orcboard lead-loop` 或直接 `orcboard lead-loop` 时，两种输入都认作 `claude`；
        `"--"` 之后才出现、`bash -c` 里的一整串、`orcboard lead` 都不算。改成匹配整条 argv 或不认 python 解释器名时变红。
        """
        cases = [
            (LOOP_ARGV, "claude"),
            (["/usr/local/bin/python3.12", "/opt/orcboard/orcboard", "lead-loop"], "claude"),
            (["python", "-I", "/opt/orcboard/orcboard", "lead-loop", "--", "--add-dir", "/srv/extra"], "claude"),
            (["/Library/Frameworks/Python.framework/Versions/3.12/Resources/Python.app/Contents/MacOS/Python",
              "/opt/orcboard/orcboard", "lead-loop"], "claude"),
            (["/opt/orcboard/orcboard", "lead-loop", "--", "--model", "opus"], "claude"),
            (["python3", "/opt/tools/relay.py", "--", "/opt/orcboard/orcboard", "lead-loop"], None),
            (["bash", "-c", "orcboard lead-loop"], None),
            (["python3", "/opt/orcboard/orcboard", "lead", "demo"], None),
            (["/usr/local/bin/claude", "--session-id", "sid-1"], "claude"),
            (["codex"], "codex"),
        ]
        tmp = Path(tempfile.mkdtemp(prefix="seat-host-")).resolve()
        self.addCleanup(shutil.rmtree, tmp, ignore_errors=True)
        done = run(
            [sys.executable, "-c", HOST_PROBE, str(CHECKOUT / "skills" / "lead" / "scripts"),
             json.dumps([argv for argv, _ in cases])],
            cwd=tmp,
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        got = json.loads(done.out)
        for (argv, want), (from_procinfo, from_dict) in zip(cases, got):
            with self.subTest(argv=argv):
                self.assertEqual((from_procinfo, from_dict), (want, want))


class HcLeadLoopRetireTest(unittest.TestCase):
    """`retire` 与 `retire-leftovers` 沿 `lead-loop -> claude -> 子进程` 两级进程树判后台任务；`ps` 由临时 PATH 上的桩给出。"""

    CASES = (
        ("lead-loop -> claude -> caffeinate", [(CLAUDE_PID, LOOP_PID, "claude"), (CHILD_PID, CLAUDE_PID, "/usr/bin/caffeinate")], True),
        ("lead-loop -> claude，claude 下没有子进程", [(CLAUDE_PID, LOOP_PID, "/usr/local/bin/claude")], True),
        ("lead-loop 下没有子进程", [], True),
        ("lead-loop -> claude -> sleep", [(CLAUDE_PID, LOOP_PID, "claude"), (CHILD_PID, CLAUDE_PID, "sleep")], False),
        ("lead-loop -> sleep", [(CHILD_PID, LOOP_PID, "sleep")], False),
        ("lead-loop 下两个 claude", [(CLAUDE_PID, LOOP_PID, "claude"), (CLAUDE2_PID, LOOP_PID, "claude")], False),
    )

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="seat-loop-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = self.tmp / "demo"
        self.project.mkdir()
        done = run(["git", "init", "-q", str(self.project)], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        (self.project / ".scratch" / "coord").mkdir(parents=True)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        self.ps_dir = self.tmp / "fake-ps"
        self.ps_dir.mkdir()
        self.env = {"HC_TERMINAL_ID": "t1", "ORC_PROJECT": "demo"}

    def _world(self, extra_rows):
        """重置假 hc：调用者 t1（新领队）和旧领队 t2（前台是 lead-loop）；把 `ps` 桩写成这一例的进程表。"""
        fhc.init_state(self.hc)
        fhc.add_terminal(
            self.hc, str(self.project), tid="t1", name="lead-demo", template="claude", status="idle",
            fg_name="claude", fg_argv=["claude"],
            labels={"orc.project": "demo", "orc.kind": "claude", "orc.session_id": "sid-new"},
        )
        fhc.add_terminal(
            self.hc, str(self.project), tid="t2", name="lead-demo-old", template="claude", status="idle",
            argv=LOOP_ARGV, pid=LOOP_PID, fg_name="python3", fg_argv=LOOP_ARGV, fg_pid=LOOP_PID,
            screen=IDLE_SCREEN, history="M7\nHANDED-OFF\n",
            labels={"orc.project": "demo", "orc.kind": "claude", "orc.managed": "1", "orc.lead_loop": "1"},
        )
        rows = [
            (1, 0, "/sbin/launchd"),
            (HC_SERVER_PID, 1, "hc"),
            (LOOP_PID, HC_SERVER_PID, "/usr/bin/python3"),
            (4195100, 1, "/bin/zsh"),
            (4195101, 4195100, "sleep"),
            *extra_rows,
        ]
        table = "\n".join(f"{pid:>7} {ppid:>7} {comm}" for pid, ppid, comm in rows)
        ps = self.ps_dir / "ps"
        ps.write_text(f"#!/bin/sh\ncat <<'PS_TABLE'\n{table}\nPS_TABLE\n", encoding="utf-8")
        ps.chmod(0o755)

    def test_retire_follows_lead_loop_process_tree(self):
        for label, extra_rows, closes in self.CASES:
            with self.subTest(label):
                self._world(extra_rows)
                done = lead("seat.py", "retire", "t2", "--marker", "M7",
                            cwd=self.project, env=self.env, path_first=[self.ps_dir])
                if closes:
                    self.assertEqual((done.code, done.out.splitlines()), (0, ["closed: t2"]), done.out + done.err)
                    self.assertEqual([r["address"] for r in fhc.removed(self.hc)], ["t2"])
                else:
                    self.assertEqual((done.code, done.out.splitlines()), (1, ["kept: t2 background"]), done.out + done.err)
                    self.assertEqual(fhc.removed(self.hc), [])

    def test_retire_leftovers_follows_lead_loop_process_tree(self):
        for label, extra_rows, closes in self.CASES:
            with self.subTest(label):
                self._world(extra_rows)
                done = lead("seat.py", "retire-leftovers", cwd=self.project, env=self.env, path_first=[self.ps_dir])
                if closes:
                    self.assertEqual((done.code, done.out.splitlines()), (0, ["closed: t2 lead-demo-old"]), done.out + done.err)
                    self.assertEqual([r["address"] for r in fhc.removed(self.hc)], ["t2"])
                else:
                    self.assertEqual((done.code, done.out.splitlines()),
                                     (1, ["kept: t2 lead-demo-old background"]), done.out + done.err)
                    self.assertEqual(fhc.removed(self.hc), [])

if __name__ == "__main__":
    unittest.main()
