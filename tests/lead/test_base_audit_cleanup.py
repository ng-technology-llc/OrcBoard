"""盘点 `audit.py` 和清理 `cleanup.py --close-finished` 的对外行为（#58）。

接下来这两个脚本调 herdr 的地方要改调底座。看板的清理页数据出自盘点；清理关错一个窗口，就是关掉一个还在干活的
工人。这里的用例在改动前把行为钉住：盘点对一份固定的世界逐行输出不变，清理只关做完的、不关保留名单里的、不关前台
跑着别的程序的。

脚本经 `tests.support.run.lead` 从命令行起，herdr 是 `tests.support.fake_herdr` 的假 herdr，gh 是
`tests.support.fake_github` 的假 gh。盘点还会读本机的进程、目录和容器（`ps`、`lsof`、`docker`），这些今天不经
herdr：测试在自己的临时目录里放这三个命令的替身，给固定的应答，经 `path_first` 放到 `PATH` 最前面。git 用真的，
只对临时仓库。断言只看退出码、输出的整行、假 herdr 的 `tabs`、`closed`，假 gh 的 `calls`，和协作目录的文件。

gh：判一个工人「做完」今天要问 GitHub，除非协作目录里有它的接力记录。做完的工人 `orc-x7` 配一份
`relay-7.json`（有 `merged_sha` 和 `head`、没有 `pid`、`step` 不是 `merged`），只看这份文件就判做完。清理关完
标签页后的收尾对做完的单查一次分支的合并请求（`gh pr list --head issue-7`），这是整份测试里唯一的一种 gh；
假 gh 的世界里没有合并请求，应答是空列表。盘点不起 gh。每次运行另给子进程一份自己的 `ORCBOARD_FAKE_BIN_LOG`，
跑完断言它是空的：起了 `tools/fake-bin` 里任何一个不许起的程序就红。

进程号：假 herdr 里的进程号和替身 `ps` 报的进程号全都大于 4194304（Linux 最大的进程号），不可能是本机的真进程。
清理关标签页后会对窗格里的进程号发结束信号，这些号落不到任何真进程上。
"""

import json
import os
import shutil
import sys
import tempfile
import time
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import fake_github as fg
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support.run import clear_fakes, lead, run

# 窗格里的 shell 和前台进程的号，全都大于 fh.PID_MAX。
SHELL_LEAD = 4194401
SHELL_X7 = 4194402
SHELL_X8 = 4194403
SHELL_X9 = 4194404
NODE_X9 = 4194410
# 各 shell 的父进程（假的 herdr 服务），同样大于 fh.PID_MAX；替身 `ps` 不列它这一行。
HERDR_SERVER = 4194400

# 编的提交号。
MERGED_SHA = "3c4d5e6f708192a3b4c5d6e7f8091a2b3c4d5e6f"
HEAD_SHA = "9a8b7c6d5e4f30211203f4e5d6c7b8a9f0e1d2c3"

# 清理收尾查 #7 分支合并请求的那一条 gh。
PR_LIST_7 = ["pr", "list", "--head", "issue-7", "--state", "all", "--json", "state,mergedAt,headRefOid"]

# 盘点对这份世界的输出（`{project}` 换成项目目录）：三组，组内按字母序。
AUDIT_LINES = (
    "reclaim: object=worker orc-x7 project=demo workspace=w1 pane=w1:p2 tab=w1:t2 cwd={project} status=done"
    " issue=#7 issue_state=finished evidence=relay-merged",
    "in-use: object=terminal w1:p4 name=orc-x9 tab=w1:t4 workspace=w1 workspace_name=demo project=demo prefix=orc"
    " registered=yes fg=node bg=0 last_cmd=running idle=unknown idle_s=unknown tab_panes=1"
    " evidence=foreground-process",
    "in-use: object=worker lead-demo project=demo workspace=w1 pane=w1:p1 tab=w1:t1 cwd={project} status=idle"
    " owner-or-unscoped=true",
    "in-use: object=worker orc-x8 project=demo workspace=w1 pane=w1:p3 tab=w1:t3 cwd={project} status=working"
    " issue=#8 issue_state=active evidence=status-working",
    "unsure: docker unavailable",
    "unsure: object=session-temps count=0 stale=0 size=0B evidence=idle-7d",
)

# `w1:p4` 前台只有 shell 时盘点的输出：`orc-x9` 归进 reclaim 组，组内 object=terminal 排在 object=worker 前面。
AUDIT_LINES_EMPTY_SHELL = (
    "reclaim: object=terminal w1:p4 name=orc-x9 tab=w1:t4 workspace=w1 workspace_name=demo project=demo prefix=orc"
    " registered=yes fg=none bg=0 last_cmd=ended idle=unknown idle_s=unknown tab_panes=1 evidence=empty-shell",
    "reclaim: object=worker orc-x7 project=demo workspace=w1 pane=w1:p2 tab=w1:t2 cwd={project} status=done"
    " issue=#7 issue_state=finished evidence=relay-merged",
    "in-use: object=worker lead-demo project=demo workspace=w1 pane=w1:p1 tab=w1:t1 cwd={project} status=idle"
    " owner-or-unscoped=true",
    "in-use: object=worker orc-x8 project=demo workspace=w1 pane=w1:p3 tab=w1:t3 cwd={project} status=working"
    " issue=#8 issue_state=active evidence=status-working",
    "unsure: docker unavailable",
    "unsure: object=session-temps count=0 stale=0 size=0B evidence=idle-7d",
)

# herdr 没起时盘点的输出。
AUDIT_HERDR_DOWN = (
    "unsure: docker unavailable",
    "unsure: herdr unavailable",
    "unsure: object=session-temps count=0 stale=0 size=0B evidence=idle-7d",
)

# 替身 `ps`：照 `-o` 里要的列，从同目录的 table.json 里取固定的进程表；`-p` 只留给出的号。
PS_STAND_IN = """\
import json
import sys
from pathlib import Path

rows = json.loads((Path(__file__).parent / "table.json").read_text(encoding="utf-8"))
args = sys.argv[1:]
fields = []
only = None
i = 0
while i < len(args):
    arg = args[i]
    if arg in ("-o", "-axo"):
        fields += [part.rstrip("=") for part in args[i + 1].split(",")]
        i += 2
        continue
    if arg == "-p":
        only = {int(part) for part in args[i + 1].split(",") if part}
        i += 2
        continue
    i += 1
if only is not None:
    rows = [row for row in rows if row["pid"] in only]
for row in rows:
    print(" ".join(str(row[name]) for name in fields))
sys.exit(0 if rows or only is None else 1)
"""


def _sh(path, body):
    path.write_text("#!/bin/sh\n" + body, encoding="utf-8")
    path.chmod(0o755)


def _ps_row(pid, ppid, pgid, command):
    return {"pid": pid, "ppid": ppid, "pgid": pgid, "etime": "01:00:00", "command": command, "args": command,
            "tty": "?", "state": "S", "lstart": "Thu Jan  1 00:00:00 2026", "rss": "1000", "time": "0:01.00"}


def build_world(tmp, *, x9_foreground="node"):
    """在 `tmp` 下建一份世界：项目仓库、协作目录、假 herdr、假 gh 和替身命令。

    `x9_foreground` 是 `node`（`w1:p4` 前台跑着 node）或 `shell`（前台只有 shell，没有后台子进程）。
    """
    world = SimpleNamespace(tmp=tmp)
    world.project = tmp / "ws" / "demo"
    world.project.mkdir(parents=True)
    for argv in (["init", "-q"], ["commit", "-q", "--allow-empty", "-m", "init"]):
        done = run(["git", *argv], cwd=world.project)
        if done.code != 0:
            raise AssertionError(f"git {argv[0]} 失败：{done.err}")

    world.coord = world.project / ".scratch" / "coord"
    world.coord.mkdir(parents=True)
    (world.coord / "lead.md").write_text("# 领队章程\n\nWorker prefix: orc\n", encoding="utf-8")
    (world.coord / "seat.json").write_text(json.dumps({"pane_id": "w1:p1"}), encoding="utf-8")
    (world.coord / "relay-7.json").write_text(
        json.dumps({"issue": 7, "step": "done", "merged_sha": MERGED_SHA, "head": HEAD_SHA}), encoding="utf-8"
    )

    world.herdr = fh.new_world(tmp / "herdr")
    fh.add_workspace(world.herdr, "w1", label="demo", cwd=world.project)
    fh.add_tab(world.herdr, "w1:t1", ws="w1", label="lead")
    fh.add_pane(world.herdr, "w1:p1", tab="w1:t1", cwd=world.project, shell_pid=SHELL_LEAD)
    fh.add_agent(world.herdr, "w1:p1", name="lead-demo", status="idle")
    fh.add_tab(world.herdr, "w1:t2", ws="w1", label="orc-x7")
    fh.add_pane(world.herdr, "w1:p2", tab="w1:t2", cwd=world.project, shell_pid=SHELL_X7)
    fh.add_agent(world.herdr, "w1:p2", name="orc-x7", status="done")
    fh.add_tab(world.herdr, "w1:t3", ws="w1", label="orc-x8")
    fh.add_pane(world.herdr, "w1:p3", tab="w1:t3", cwd=world.project, shell_pid=SHELL_X8)
    fh.add_agent(world.herdr, "w1:p3", name="orc-x8", status="working")
    fh.add_tab(world.herdr, "w1:t4", ws="w1", label="orc-x9")
    table = [
        _ps_row(SHELL_LEAD, HERDR_SERVER, SHELL_LEAD, "-zsh"),
        _ps_row(SHELL_X7, HERDR_SERVER, SHELL_X7, "-zsh"),
        _ps_row(SHELL_X8, HERDR_SERVER, SHELL_X8, "-zsh"),
        _ps_row(SHELL_X9, HERDR_SERVER, SHELL_X9, "-zsh"),
    ]
    if x9_foreground == "node":
        foreground = [(NODE_X9, "node", ["node", "server.js"])]
        table.append(_ps_row(NODE_X9, SHELL_X9, NODE_X9, "node server.js"))
    elif x9_foreground == "shell":
        foreground = [(SHELL_X9, "zsh", ["-zsh"])]
    else:
        raise ValueError(f"x9_foreground 只认 node、shell：{x9_foreground!r}")
    fh.add_pane(world.herdr, "w1:p4", tab="w1:t4", cwd=world.project, shell_pid=SHELL_X9, foreground=foreground)
    fh.install_fake_herdr(world.herdr)

    world.gh = fg.new_world(tmp / "gh" / "state.json")
    fg.install_fake_gh(world.gh)

    world.stand_ins = tmp / "stand-ins"
    world.stand_ins.mkdir()
    (world.stand_ins / "table.json").write_text(json.dumps(table), encoding="utf-8")
    (world.stand_ins / "ps.py").write_text(PS_STAND_IN, encoding="utf-8")
    _sh(world.stand_ins / "ps", f'exec "{sys.executable}" -I "{world.stand_ins / "ps.py"}" "$@"\n')
    _sh(world.stand_ins / "lsof", "exit 0\n")
    _sh(world.stand_ins / "docker", "exit 1\n")
    world.session_temps = tmp / "session-temps"
    world.session_temps.mkdir()
    return world


class AuditCleanupCase(unittest.TestCase):
    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-audit-cleanup-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs = 0

    def world(self, **kw):
        self.w = build_world(self.tmp, **kw)
        return self.w

    # ------------------------------------------------------------------ 运行

    def run_script(self, script, *args):
        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        done = lead(
            script, *args,
            cwd=self.w.project,
            env={
                "HERDR_WORKSPACE_ID": "w1",
                "AUDIT_SESSION_TEMP_DIR": str(self.w.session_temps),
                "ORCBOARD_FAKE_BIN_LOG": str(log),
            },
            path_first=[self.w.stand_ins],
        )
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        return done

    def audit(self):
        done = self.run_script("audit.py", "--prefix", "orc")
        self.assertEqual(done.code, 0, done.err)
        return done.out.splitlines()

    def cleanup(self, *extra):
        done = self.run_script(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.w.project), "--close-finished", "--yes",
            "--coord-dir", str(self.w.coord), *extra,
        )
        self.assertEqual(done.code, 0, done.out + done.err)
        return done.out.splitlines()

    # ------------------------------------------------------------------ 问结果

    def expected_audit(self, lines):
        return [line.format(project=self.w.project) for line in lines]

    def closed_tabs(self):
        return [r["tab"] for r in fh.closed(self.w.herdr) if r["what"] == "tab"]

    def tab_ids(self):
        """还在的标签页编号。用例不比先后：列出的先后是假 herdr 的，不是被测脚本的行为。"""
        return [t["tab_id"] for t in fh.tabs(self.w.herdr)]

    def tab_lines(self, lines):
        """清理输出里关于标签页的那几行（第二个词是标签页编号）。先后跟着假 herdr 列出的先后，用例不比。"""
        return [line for line in lines if line.split()[1:2] and line.split()[1].startswith("w1:t")]

    def gh_argvs(self):
        return [call["argv"] for call in fg.calls(self.w.gh)]

    def assert_only_pr_list_read(self, times):
        self.assertEqual(self.gh_argvs(), [PR_LIST_7] * times)

    # ------------------------------------------------------------------ 1. 盘点

    def test_audit_prints_fixed_lines_for_fixed_world(self):
        self.world()
        expected = self.expected_audit(AUDIT_LINES)

        self.assertEqual(self.audit(), expected)
        self.assertEqual(self.audit(), expected)
        self.assertEqual(self.gh_argvs(), [])

    # ------------------------------------------------------------------ 2. 清理只关做完的

    def test_cleanup_closes_only_the_finished_worker(self):
        self.world()

        lines = self.cleanup()

        self.assertEqual(self.closed_tabs(), ["w1:t2"])
        self.assertIn("closed: w1:t2 orc-x7", lines)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t3", "w1:t4"])
        self.assertCountEqual(self.tab_lines(lines), [
            "kept: w1:t1 lead lead-pane",
            "closed: w1:t2 orc-x7",
            "kept: w1:t3 orc-x8 working",
            "kept: w1:t4 orc-x9 foreground-process",
        ])
        self.assert_only_pr_list_read(1)

    # ------------------------------------------------------------------ 3. 保留名单

    def test_cleanup_keeps_a_tab_named_with_keep(self):
        self.world()

        lines = self.cleanup("--keep", "orc-x7")

        self.assertEqual(self.closed_tabs(), [])
        self.assertTrue(any(line.startswith("kept: w1:t2 orc-x7") for line in lines), lines)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])
        self.assert_only_pr_list_read(1)

    def test_cleanup_keeps_a_tab_in_keep_json(self):
        self.world()
        done = lead("keep.py", "--coord-dir", str(self.w.coord), "add", "orc-x7", "--said", "这个窗口先留着",
                    "--date", "2026-01-01", cwd=self.w.project)
        self.assertEqual(done.code, 0, done.err)
        self.assertTrue((self.w.coord / "keep.json").is_file())

        lines = self.cleanup()

        self.assertEqual(self.closed_tabs(), [])
        self.assertTrue(any(line.startswith("kept: w1:t2 orc-x7") for line in lines), lines)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])
        self.assert_only_pr_list_read(1)

    # ------------------------------------------------------------------ 4. 没有 AI 的窗口看前台

    def test_cleanup_keeps_an_agentless_tab_running_a_program(self):
        self.world()

        lines = self.cleanup()

        self.assertNotIn("w1:t4", self.closed_tabs())
        x9 = [line for line in lines if line.startswith("kept: w1:t4 orc-x9")]
        self.assertEqual(len(x9), 1, lines)
        self.assertIn("foreground-process", x9[0])

    def test_audit_reclaims_an_agentless_tab_with_only_a_shell(self):
        self.world(x9_foreground="shell")

        self.assertEqual(self.audit(), self.expected_audit(AUDIT_LINES_EMPTY_SHELL))
        self.assertEqual(self.gh_argvs(), [])

    def test_cleanup_closes_an_agentless_tab_with_only_a_shell(self):
        self.world(x9_foreground="shell")

        lines = self.cleanup()

        self.assertEqual(self.closed_tabs(), ["w1:t2", "w1:t4"])
        self.assertIn("closed: w1:t4 orc-x9", lines)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t3"])
        self.assert_only_pr_list_read(1)

    # ------------------------------------------------------------------ 5. 预演

    def test_cleanup_dry_run_closes_nothing(self):
        self.world()

        lines = self.cleanup("--dry-run")

        self.assertEqual(self.closed_tabs(), [])
        self.assertIn("would-close: w1:t2 orc-x7", lines)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])
        self.assertTrue((self.w.coord / "relay-7.json").is_file())
        self.assert_only_pr_list_read(1)

    # ------------------------------------------------------------------ 6. herdr 没起

    def test_audit_reports_herdr_unavailable(self):
        self.world()
        fh.set_down(self.w.herdr)

        self.assertEqual(self.audit(), list(AUDIT_HERDR_DOWN))
        self.assertEqual(self.gh_argvs(), [])

    def test_cleanup_closes_nothing_when_herdr_is_down(self):
        self.world()
        fh.set_down(self.w.herdr)

        lines = self.cleanup()

        self.assertEqual(self.closed_tabs(), [])
        self.assertEqual(self.tab_lines(lines), [])
        self.assert_only_pr_list_read(1)
        fh.set_down(self.w.herdr, False)
        self.assertCountEqual(self.tab_ids(), ["w1:t1", "w1:t2", "w1:t3", "w1:t4"])


class CleanupSnapshotPathsCase(unittest.TestCase):
    """补充覆盖改调底座后既有安全网未触及的路径（#158）。"""

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-cleanup-extra-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs = 0
        self.w = build_world(self.tmp)

    def _add_ps_rows(self, *rows):
        table_path = self.w.stand_ins / "table.json"
        table = json.loads(table_path.read_text(encoding="utf-8"))
        table.extend(rows)
        table_path.write_text(json.dumps(table), encoding="utf-8")

    def _run_cleanup(self, *extra):
        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        done = lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.w.project), "--close-finished", "--yes",
            "--coord-dir", str(self.w.coord), *extra,
            cwd=self.w.project,
            env={
                "HERDR_WORKSPACE_ID": "w1",
                "ORCBOARD_FAKE_BIN_LOG": str(log),
            },
            path_first=[self.w.stand_ins],
        )
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        self.assertEqual(done.code, 0, done.out + done.err)
        return done.out.splitlines()

    def _write_finished(self, names):
        entries = [{"name": name, "finished_at": "2026-01-01T00:00:00+00:00"} for name in names]
        (self.w.coord / "finished.json").write_text(
            json.dumps({"version": 1, "entries": entries}) + "\n",
            encoding="utf-8",
        )

    def _finished_names(self):
        data = json.loads((self.w.coord / "finished.json").read_text(encoding="utf-8"))
        return [entry["name"] for entry in data["entries"]]

    def _closed_tabs(self):
        return [r["tab"] for r in fh.closed(self.w.herdr) if r["what"] == "tab"]

    def _tab_ids(self):
        return [t["tab_id"] for t in fh.tabs(self.w.herdr)]

    def test_cleanup_closes_tab_identified_only_by_agent_name(self):
        """标签页名字不带前缀和单号时，靠快照 `agents` 里的 AI 名字仍认得出做完的工人并关掉。"""
        fh.add_tab(self.w.herdr, "w1:t5", ws="w1", label="misc-worker")
        fh.add_pane(self.w.herdr, "w1:p5", tab="w1:t5", cwd=self.w.project, shell_pid=4194420)
        fh.add_agent(self.w.herdr, "w1:p5", name="orc-x7b", status="done")
        self._add_ps_rows(_ps_row(4194420, HERDR_SERVER, 4194420, "-zsh"))

        lines = self._run_cleanup()

        self.assertIn("w1:t5", self._closed_tabs())
        self.assertIn("closed: w1:t5 misc-worker", lines)
        self.assertNotIn("w1:t5", self._tab_ids())

    def test_cleanup_prunes_finished_json_using_tabs_and_agents(self):
        """`prune_finished_entries` 从单次快照读 `tabs` 和 `agents`，只清掉确认已不存在的条目。"""
        fh.add_tab(self.w.herdr, "w1:t5", ws="w1", label="orc-xtab")
        fh.add_pane(
            self.w.herdr,
            "w1:p5",
            tab="w1:t5",
            cwd=self.w.project,
            shell_pid=4194420,
            foreground=[(4194421, "node", ["node", "app.js"])],
        )
        fh.add_tab(self.w.herdr, "w1:t6", ws="w1", label="other-label")
        fh.add_pane(self.w.herdr, "w1:p6", tab="w1:t6", cwd=self.w.project, shell_pid=4194422)
        fh.add_agent(self.w.herdr, "w1:p6", name="orc-xagent", status="working")
        self._add_ps_rows(
            _ps_row(4194420, HERDR_SERVER, 4194420, "-zsh"),
            _ps_row(4194421, 4194420, 4194421, "node app.js"),
            _ps_row(4194422, HERDR_SERVER, 4194422, "-zsh"),
        )
        self._write_finished(["orc-xgone", "orc-xtab", "orc-xagent"])

        self._run_cleanup()

        self.assertEqual(self._finished_names(), ["orc-xtab", "orc-xagent"])

    def test_cleanup_keeps_finished_json_when_herdr_is_down(self):
        """herdr 读不到时，`prune_finished_entries` 直接返回，不动 `finished.json`。"""
        self._write_finished(["orc-xgone"])
        fh.set_down(self.w.herdr)

        self._run_cleanup()

        self.assertEqual(self._finished_names(), ["orc-xgone"])

    def test_cleanup_reports_close_failed_when_tab_close_errors(self):
        """`terminal.close` 抛 `TerminalError` 时，`close_herdr_tab` 接住并返回假。"""
        fh.add_failure(self.w.herdr, command="tab close", who="w1:t2", code="internal")

        lines = self._run_cleanup()

        self.assertEqual(self._closed_tabs(), [])
        self.assertIn("kept: w1:t2 orc-x7 close-failed", lines)
        self.assertIn("w1:t2", self._tab_ids())

    def test_cleanup_closes_multipane_tab_as_whole_group(self):
        """多窗格标签页经 `whole_group=True` 整组关掉标签页，不只是关掉单个窗格。"""
        fh.add_pane(
            self.w.herdr,
            "w1:p2b",
            tab="w1:t2",
            cwd=self.w.project,
            shell_pid=4194420,
            foreground=[(4194420, "zsh", ["-zsh"])],
        )
        fh.add_agent(self.w.herdr, "w1:p2b", name="orc-x7b", status="done")
        self._add_ps_rows(_ps_row(4194420, HERDR_SERVER, 4194420, "-zsh"))

        lines = self._run_cleanup()

        self.assertEqual(self._closed_tabs(), ["w1:t2"])
        self.assertIn("closed: w1:t2 orc-x7", lines)
        self.assertNotIn("w1:t2", self._tab_ids())

    def test_get_herdr_panes_filters_by_workspace_id(self):
        """`get_herdr_panes` 传入 `workspace_id` 时只返回该工作区的窗格。"""
        other = self.tmp / "ws" / "other"
        other.mkdir()
        fh.add_workspace(self.w.herdr, "w2", label="other", cwd=other)
        fh.add_tab(self.w.herdr, "w2:t1", ws="w2", label="other")
        fh.add_pane(self.w.herdr, "w2:p1", tab="w2:t1", cwd=other, shell_pid=4194420)

        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        code = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import cleanup\n"
            "print(json.dumps({\n"
            "    'all': [p['pane_id'] for p in cleanup.get_herdr_panes()],\n"
            "    'w1': [p['pane_id'] for p in cleanup.get_herdr_panes('w1')],\n"
            "    'w2': [p['pane_id'] for p in cleanup.get_herdr_panes('w2')],\n"
            "}))\n"
        )
        done = run(
            [sys.executable, "-I", "-c", code, str(Path(__file__).resolve().parents[2] / "skills" / "lead" / "scripts")],
            cwd=self.w.project,
            env={"ORCBOARD_FAKE_BIN_LOG": str(log)},
        )
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        self.assertEqual(done.code, 0, done.out + done.err)
        payload = json.loads(done.out)
        self.assertCountEqual(payload["all"], ["w1:p1", "w1:p2", "w1:p3", "w1:p4", "w2:p1"])
        self.assertCountEqual(payload["w1"], ["w1:p1", "w1:p2", "w1:p3", "w1:p4"])
        self.assertEqual(payload["w2"], ["w2:p1"])


class HcManagedCleanupAuditCase(unittest.TestCase):
    """hc 世界下清理归属收口为 orc.managed=1 与一步非 shell 终端根保护（#245）。"""

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="hc-audit-cleanup-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs = 0
        self.scripts_dir = Path(__file__).resolve().parents[2] / "skills" / "lead" / "scripts"

        self.project = self.tmp / "ws" / "demo"
        self.project.mkdir(parents=True)
        for argv in (
            ["init", "-q"],
            ["commit", "-q", "--allow-empty", "-m", "init"],
            ["branch", "-M", "main"],
        ):
            done = run(["git", *argv], cwd=self.project)
            self.assertEqual(done.code, 0, done.err)

        self.wt_root = self.project.parent / f"{self.project.name}-wt"
        self.coord = self.project / ".scratch" / "coord"
        self.coord.mkdir(parents=True)
        (self.coord / "lead.md").write_text("# 领队章程\n\nWorker prefix: orc\n", encoding="utf-8")
        (self.coord / "relay-7.json").write_text(
            json.dumps({"issue": 7, "step": "done", "merged_sha": MERGED_SHA, "head": HEAD_SHA}),
            encoding="utf-8",
        )

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)

        self.gh = fg.new_world(self.tmp / "gh" / "state.json")
        fg.install_fake_gh(self.gh)

        self.stand_ins = self.tmp / "stand-ins"
        self.stand_ins.mkdir()
        (self.stand_ins / "table.json").write_text("[]", encoding="utf-8")
        (self.stand_ins / "ps.py").write_text(PS_STAND_IN, encoding="utf-8")
        _sh(self.stand_ins / "ps", f'exec "{sys.executable}" -I "{self.stand_ins / "ps.py"}" "$@"\n')
        _sh(self.stand_ins / "lsof", f'printf "p4194501\\ncclaude\\nn{self.project}\\n"\nexit 0\n')
        _sh(self.stand_ins / "docker", "exit 1\n")
        self.session_temps = self.tmp / "session-temps"
        self.session_temps.mkdir()

    def _set_ps_rows(self, rows):
        (self.stand_ins / "table.json").write_text(json.dumps(rows), encoding="utf-8")

    def _run_lead(self, script, *args, extra_env=None):
        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        env = {
            "HC_TERMINAL_ID": "t1",
            "AUDIT_SESSION_TEMP_DIR": str(self.session_temps),
            "ORCBOARD_FAKE_BIN_LOG": str(log),
        }
        if extra_env:
            env.update(extra_env)
        done = lead(
            script,
            *args,
            cwd=self.project,
            env=env,
            path_first=[self.stand_ins],
        )
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        return done

    def _run_py_with_scripts(self, code, *args, extra_env=None):
        self.runs += 1
        log = self.tmp / f"fake-bin-{self.runs}.log"
        log.write_text("", encoding="utf-8")
        env = {"ORCBOARD_FAKE_BIN_LOG": str(log)}
        if extra_env:
            env.update(extra_env)
        done = run(
            [sys.executable, "-I", "-c", code, str(self.scripts_dir), *args],
            cwd=self.project,
            env=env,
            path_first=[self.stand_ins],
        )
        self.assertEqual(log.read_text(encoding="utf-8"), "", "起了 tools/fake-bin 里不许起的程序")
        return done

    def test_unmanaged_hc_ai_and_empty_panes_protected_while_managed_cleaned(self):
        """未标 orc.managed=1 或显式 managed=0 的 hc AI/空窗一律判 owner-session 不关，仅关受管完结/空窗。"""
        # t1: 领队窗（seat.json 也记它）
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="lead-demo",
            argv=["claude"],
            template="claude",
            status="idle",
            pid=4194501,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "lead"},
        )
        (self.coord / "seat.json").write_text(json.dumps({"pane_id": "t1"}), encoding="utf-8")

        # t2: 未标 orc.managed 的手工 AI，伪工人命名 orc-x7，status=done，停在项目目录
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t2",
            name="orc-x7",
            argv=["claude"],
            template="claude",
            status="done",
            pid=4194502,
            labels={"orc.project": "demo"},
        )
        # t3: 显式 orc.managed=0 的手工空 shell，伪工人命名 orc-x9
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t3",
            name="orc-x9",
            argv=["zsh"],
            fg_name="zsh",
            fg_argv=["-zsh"],
            pid=4194503,
            fg_pid=4194503,
            labels={"orc.managed": "0", "orc.project": "demo"},
        )
        # t4: 无名未受管 AI（不带 orc.managed=1）
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t4",
            name=None,
            argv=["claude"],
            template="claude",
            status="idle",
            pid=4194504,
            labels={"orc.project": "demo"},
        )
        # t5: 受管（orc.managed=1）的完结工人 orc-x7b
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t5",
            name="orc-x7b",
            argv=["claude"],
            template="claude",
            status="done",
            pid=4194505,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "orc-x7b"},
        )
        # t6: 受管（orc.managed=1）的空 shell 窗 orc-x9b
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t6",
            name="orc-x9b",
            argv=["zsh"],
            fg_name="zsh",
            fg_argv=["-zsh"],
            pid=4194506,
            fg_pid=4194506,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "orc-x9b"},
        )
        # t7: 受管（orc.managed=1）但在干活的工人 orc-x8
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t7",
            name="orc-x8",
            argv=["claude"],
            template="claude",
            status="working",
            pid=4194507,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "orc-x8"},
        )

        self._set_ps_rows([
            _ps_row(4194501, 4194500, 4194501, "claude"),
            _ps_row(4194502, 4194500, 4194502, "claude"),
            _ps_row(4194503, 4194500, 4194503, "-zsh"),
            _ps_row(4194504, 4194500, 4194504, "claude"),
            _ps_row(4194505, 4194500, 4194505, "claude"),
            _ps_row(4194506, 4194500, 4194506, "-zsh"),
            _ps_row(4194507, 4194500, 4194507, "claude"),
        ])

        # audit.py：t2 标 owner-or-unscoped=true，t3 标 object=terminal ... evidence=owner-session；t5/t6 为 reclaim
        audit_res = self._run_lead("audit.py", "--prefix", "orc")
        self.assertEqual(audit_res.code, 0, audit_res.out + audit_res.err)
        audit_lines = audit_res.out.splitlines()
        self.assertTrue(
            any(
                line.startswith("in-use: object=worker orc-x7 ") and "pane=t2 " in line and "owner-or-unscoped=true" in line
                for line in audit_lines
            ),
            audit_lines,
        )
        self.assertTrue(
            any(
                line.startswith("in-use: object=terminal t3 ") and "evidence=owner-session" in line
                for line in audit_lines
            ),
            audit_lines,
        )
        self.assertTrue(
            any(line.startswith("reclaim: object=worker orc-x7b ") and "pane=t5 " in line for line in audit_lines),
            audit_lines,
        )
        self.assertTrue(
            any(line.startswith("reclaim: object=terminal t6 ") and "evidence=empty-shell" in line for line in audit_lines),
            audit_lines,
        )
        self.assertTrue(
            any(line.startswith("in-use: object=worker orc-x8 ") and "evidence=status-working" in line for line in audit_lines),
            audit_lines,
        )

        # cleanup.py --close-finished --yes：仅关受管完结/空窗 t5/t6，未受管 t2/t3/t4 一律 owner-session 保留
        clean_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(clean_res.code, 0, clean_res.out + clean_res.err)
        clean_lines = clean_res.out.splitlines()
        self.assertCountEqual([r["tid"] for r in fhc.killed(self.hc)], ["t5", "t6"])
        self.assertCountEqual([r["tid"] for r in fhc.removed(self.hc)], ["t5", "t6"])
        self.assertTrue(any(line.startswith("kept: t2 ") and "owner-session" in line for line in clean_lines), clean_lines)
        self.assertTrue(any(line.startswith("kept: t3 ") and "owner-session" in line for line in clean_lines), clean_lines)
        self.assertTrue(any(line.startswith("kept: t4 ") and "owner-session" in line for line in clean_lines), clean_lines)
        self.assertTrue(any(line.startswith("kept:") and "lead-pane" in line for line in clean_lines), clean_lines)
        self.assertTrue(any(line.startswith("kept:") and "orc-x8 working" in line for line in clean_lines), clean_lines)

    def test_managed_hc_still_guarded_by_keep_and_dirty_worktree(self):
        """标 orc.managed=1 的完结工人仍受 keep.json、--keep 与未提交 worktree 护栏保护。"""
        wt_dirty = self.wt_root / "orc-x7"
        done_wt = run(["git", "worktree", "add", "-b", "issue-7", str(wt_dirty), "main"], cwd=self.project)
        self.assertEqual(done_wt.code, 0, done_wt.err)
        (wt_dirty / "dirty.txt").write_text("uncommitted work\n", encoding="utf-8")

        fhc.add_terminal(
            self.hc, str(self.project), tid="t1", name="lead-demo", argv=["claude"], template="claude",
            status="idle", pid=4194501, labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "lead"},
        )
        (self.coord / "seat.json").write_text(json.dumps({"pane_id": "t1"}), encoding="utf-8")
        fhc.add_terminal(
            self.hc, str(self.project), tid="t2", name="orc-x7", argv=["claude"], template="claude",
            status="done", pid=4194502, labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "orc-x7"},
        )
        self._set_ps_rows([
            _ps_row(4194501, 4194500, 4194501, "claude"),
            _ps_row(4194502, 4194500, 4194502, "claude"),
        ])

        # keep.json 同样拦住受管终端 t2，同时保留 dirty worktree
        (self.coord / "keep.json").write_text(
            json.dumps({"version": 1, "entries": [{"target": "orc-x7", "said": "保留", "added_at": "2026-01-01"}]}),
            encoding="utf-8",
        )
        keep_json_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(keep_json_res.code, 0, keep_json_res.out + keep_json_res.err)
        self.assertEqual(fhc.killed(self.hc), [])
        self.assertTrue(any("owner-keep" in line for line in keep_json_res.out.splitlines()), keep_json_res.out)
        (self.coord / "keep.json").unlink()

        # --keep 拦住受管终端 t2，同时保留 dirty worktree
        kept_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord), "--keep", "orc-x7",
        )
        self.assertEqual(kept_res.code, 0, kept_res.out + kept_res.err)
        self.assertEqual(fhc.killed(self.hc), [])
        self.assertTrue(wt_dirty.exists())

        # 不传 --keep 时，t2 关闭，但 dirty worktree 被护栏拦住（uncommitted）
        clean_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(clean_res.code, 0, clean_res.out + clean_res.err)
        self.assertEqual([r["tid"] for r in fhc.killed(self.hc)], ["t2"])
        self.assertIn("kept: worktree orc-x7 uncommitted", clean_res.out.splitlines())
        self.assertTrue(wt_dirty.exists())

    def test_one_shot_hc_foreground_process_tree_enters_pane_roots_and_survives_orphan_sweep(self):
        """无 shell 一步 hc 终端的 foreground_processes 根与子进程进入 pane_roots，不被孤儿清理误杀。"""
        orphan_dir = self.wt_root / "orc-x99"
        orphan_dir.mkdir(parents=True)

        # t1: 领队 shell 终端
        fhc.add_terminal(
            self.hc, str(self.project), tid="t1", name="lead-demo", argv=["zsh"],
            fg_name="zsh", fg_argv=["-zsh"], pid=4194601, fg_pid=4194601,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "lead"},
        )
        (self.coord / "seat.json").write_text(json.dumps({"pane_id": "t1"}), encoding="utf-8")
        # t2: 无 shell 一步 hc 终端（pid == fg_pid == 4194610），跑在未登记目录里，另有同组子进程 4194611
        fhc.add_terminal(
            self.hc, str(orphan_dir), tid="t2", name="manual-dev", argv=["node", "server.js"],
            fg_name="node", fg_argv=["node", "server.js"], pid=4194610, fg_pid=4194610,
            labels={"orc.project": "demo"},
        )
        # 4194612: 独立 pgid 的子进程（ppid=4194610），同样应受 pane_roots 保护
        # 4194620: 不属于任何终端的真孤儿（不在 pane_roots）
        self._set_ps_rows([
            _ps_row(4194601, 4194600, 4194601, "-zsh"),
            _ps_row(4194610, 1, 4194610, "node server.js"),
            _ps_row(4194611, 4194610, 4194610, "node worker.js"),
            _ps_row(4194612, 4194610, 4194612, "node child.js"),
            _ps_row(4194620, 1, 4194620, "node orphan.js"),
        ])

        # 伪造 lsof 输出让 cleanup/audit 看到这四个进程的 cwd 在 orphan_dir
        lsof_body = "\n".join([
            "#!/bin/sh",
            f'printf "p4194610\\ncnode\\nn{orphan_dir}\\n"',
            f'printf "p4194611\\ncnode\\nn{orphan_dir}\\n"',
            f'printf "p4194612\\ncnode\\nn{orphan_dir}\\n"',
            f'printf "p4194620\\ncnode\\nn{orphan_dir}\\n"',
            "exit 0",
            "",
        ])
        _sh(self.stand_ins / "lsof", lsof_body)

        probe = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import reclaim, cleanup\n"
            "roots = sorted(reclaim._read_herdr_pane_roots() or [])\n"
            "for_node = sorted(cleanup.pane_roots_for('node server.js') or [])\n"
            "print(json.dumps({'roots': roots, 'for_node': for_node}))\n"
        )
        probe_res = self._run_py_with_scripts(probe)
        self.assertEqual(probe_res.code, 0, probe_res.out + probe_res.err)
        info = json.loads(probe_res.out)
        self.assertEqual(info["roots"], [4194601, 4194610])
        self.assertEqual(info["for_node"], [4194601, 4194610])

        # audit.py 不把 4194610 及其子进程 4194611/4194612 当孤儿，仅报真孤儿 4194620
        audit_res = self._run_lead("audit.py", "--prefix", "orc")
        self.assertEqual(audit_res.code, 0, audit_res.out + audit_res.err)
        audit_lines = audit_res.out.splitlines()
        self.assertFalse(any("object=process 4194610 " in line for line in audit_lines), audit_lines)
        self.assertFalse(any("object=process 4194611 " in line for line in audit_lines), audit_lines)
        self.assertFalse(any("object=process 4194612 " in line for line in audit_lines), audit_lines)
        self.assertTrue(any(line.startswith("reclaim: object=process 4194620 ") for line in audit_lines), audit_lines)

        # cleanup.py --close-finished --yes 保住 4194610 与子进程 4194611/4194612，只停真孤儿 4194620
        clean_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(clean_res.code, 0, clean_res.out + clean_res.err)
        lines = clean_res.out.splitlines()
        self.assertIn("kept: 4194610 pane-root", lines)
        self.assertIn("kept: 4194612 pane-root", lines)
        self.assertFalse(any("4194610" in line and line.startswith("stopped:") for line in lines), lines)
        self.assertFalse(any("4194611" in line and line.startswith("stopped:") for line in lines), lines)
        self.assertFalse(any("4194612" in line and line.startswith("stopped:") for line in lines), lines)
        self.assertTrue(any(line.startswith("stopped: 4194620 ") for line in lines), lines)

        # hc 不可读时，pane_roots_for 对 shell 返回 None、对非 shell 返回 empty set
        fhc.set_down(self.hc, True)
        down_probe = (
            "import json, sys\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import reclaim, cleanup\n"
            "print(json.dumps({\n"
            "  'roots': reclaim._read_herdr_pane_roots(),\n"
            "  'shell': cleanup.pane_roots_for('-zsh'),\n"
            "  'node': list(cleanup.pane_roots_for('node server.js')),\n"
            "}))\n"
        )
        down_res = self._run_py_with_scripts(down_probe)
        self.assertEqual(down_res.code, 0, down_res.out + down_res.err)
        down_got = json.loads(down_res.out)
        self.assertIsNone(down_got["roots"])
        self.assertIsNone(down_got["shell"])
        self.assertEqual(down_got["node"], [])

    def test_one_shot_hc_process_group_protected_in_finished_worktree(self):
        """已完结已登记 worktree 内的无 shell 一步 hc 终端进程组也不被 stop_processes_in_worktree 误杀。"""
        wt_clean = self.wt_root / "orc-x7"
        done_wt = run(["git", "worktree", "add", "-b", "issue-7", str(wt_clean), "main"], cwd=self.project)
        self.assertEqual(done_wt.code, 0, done_wt.err)
        fhc.add_terminal(
            self.hc, str(self.project), tid="t1", name="lead-demo", argv=["zsh"],
            fg_name="zsh", fg_argv=["-zsh"], pid=4194601, fg_pid=4194601,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "lead"},
        )
        (self.coord / "seat.json").write_text(json.dumps({"pane_id": "t1"}), encoding="utf-8")
        fhc.add_terminal(
            self.hc, str(wt_clean), tid="t3", name="manual-wt", argv=["node", "dev.js"],
            fg_name="node", fg_argv=["node", "dev.js"], pid=4194630, fg_pid=4194630,
            labels={"orc.project": "demo"},
        )
        self._set_ps_rows([
            _ps_row(4194601, 4194600, 4194601, "-zsh"),
            _ps_row(4194630, 1, 4194630, "node dev.js"),
            _ps_row(4194631, 4194630, 4194630, "node dev-child.js"),
        ])
        _sh(
            self.stand_ins / "lsof",
            "\n".join([
                "#!/bin/sh",
                f'printf "p4194630\\ncnode\\nn{wt_clean}\\n"',
                f'printf "p4194631\\ncnode\\nn{wt_clean}\\n"',
                "exit 0",
                "",
            ]),
        )
        wt_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(wt_res.code, 0, wt_res.out + wt_res.err)
        wt_lines = wt_res.out.splitlines()
        self.assertIn("kept: 4194630 pane-root", wt_lines)
        self.assertFalse(any("4194630" in line and line.startswith("stopped:") for line in wt_lines), wt_lines)
        self.assertFalse(any("4194631" in line and line.startswith("stopped:") for line in wt_lines), wt_lines)
        self.assertTrue(wt_clean.exists())

    def test_live_shell_pane_descendants_stopped_in_orphan_and_finished_worktree(self):
        """存活 shell 窗格的后代进程停在残留目录或已完结工作树里仍被停掉，shell 根仅匹配自身，一步终端仍保子进程。"""
        main_sha = run(["git", "rev-parse", "HEAD"], cwd=self.project).out.strip()
        (self.coord / "relay-7.json").write_text(
            json.dumps({"issue": 7, "step": "done", "merged_sha": main_sha, "head": main_sha}),
            encoding="utf-8",
        )
        wt_finished = self.wt_root / "orc-x7"
        done_wt = run(["git", "worktree", "add", "-b", "issue-7", str(wt_finished), "main"], cwd=self.project)
        self.assertEqual(done_wt.code, 0, done_wt.err)
        old = time.time() - 3 * 3600
        os.utime(wt_finished, (old, old))
        orphan_dir = self.wt_root / "orc-x99"
        orphan_dir.mkdir(parents=True)

        # t1: 领队 shell 窗格（-zsh）
        fhc.add_terminal(
            self.hc, str(self.project), tid="t1", name="lead-demo", argv=["zsh"],
            fg_name="zsh", fg_argv=["-zsh"], pid=4194601, fg_pid=4194601,
            labels={"orc.managed": "1", "orc.project": "demo", "orc.tab_label": "lead"},
        )
        (self.coord / "seat.json").write_text(json.dumps({"pane_id": "t1"}), encoding="utf-8")
        # t2: 另一个存活的 shell 窗格，停在已完结工作树内；自身是 shell 根应保留，但子进程不沿祖先链受保护
        fhc.add_terminal(
            self.hc, str(wt_finished), tid="t2", name="manual-shell", argv=["zsh"],
            fg_name="zsh", fg_argv=["zsh"], pid=4194602, fg_pid=4194602,
            labels={"orc.project": "demo"},
        )
        # t3: 无 shell 一步终端，自身与子进程继续受保护
        fhc.add_terminal(
            self.hc, str(orphan_dir), tid="t3", name="manual-oneshot", argv=["node", "keep.js"],
            fg_name="node", fg_argv=["node", "keep.js"], pid=4194660, fg_pid=4194660,
            labels={"orc.project": "demo"},
        )

        self._set_ps_rows([
            _ps_row(4194601, 4194600, 4194601, "-zsh"),
            _ps_row(4194602, 4194600, 4194602, "zsh"),
            _ps_row(4194640, 4194601, 4194640, "claude"),
            _ps_row(4194650, 4194640, 4194650, "node server.js"),
            _ps_row(4194651, 4194640, 4194651, "node worker.js"),
            _ps_row(4194652, 4194602, 4194652, "node leftover.js"),
            _ps_row(4194660, 1, 4194660, "node keep.js"),
            _ps_row(4194661, 4194660, 4194661, "node child.js"),
        ])
        _sh(
            self.stand_ins / "lsof",
            "\n".join([
                "#!/bin/sh",
                'case "$*" in',
                '  *"-d cwd"*)',
                f'    printf "p4194602\\nczsh\\nn{wt_finished}\\n"',
                f'    printf "p4194650\\ncnode\\nn{orphan_dir}\\n"',
                f'    printf "p4194651\\ncnode\\nn{wt_finished}\\n"',
                f'    printf "p4194652\\ncnode\\nn{wt_finished}\\n"',
                f'    printf "p4194660\\ncnode\\nn{orphan_dir}\\n"',
                f'    printf "p4194661\\ncnode\\nn{orphan_dir}\\n"',
                "    ;;",
                "esac",
                "exit 0",
                "",
            ]),
        )

        clean_res = self._run_lead(
            "cleanup.py", "--prefix", "orc", "--repo", str(self.project), "--close-finished", "--yes",
            "--coord-dir", str(self.coord),
        )
        self.assertEqual(clean_res.code, 0, clean_res.out + clean_res.err)
        lines = clean_res.out.splitlines()
        self.assertIn("kept: 4194602 pane-root", lines)
        self.assertIn("kept: 4194660 pane-root", lines)
        self.assertIn("kept: 4194661 pane-root", lines)
        self.assertTrue(any(line.startswith("stopped: 4194650 ") for line in lines), lines)
        self.assertTrue(any(line.startswith("stopped: 4194651 ") for line in lines), lines)
        self.assertTrue(any(line.startswith("stopped: 4194652 ") for line in lines), lines)
        self.assertFalse(any(line.startswith("kept: 4194650 ") for line in lines), lines)
        self.assertFalse(any(line.startswith("kept: 4194651 ") for line in lines), lines)
        self.assertFalse(any(line.startswith("kept: 4194652 ") for line in lines), lines)

    def test_reclaim_pane_verdict_and_workspace_fallback_rules(self):
        """验证 pane_verdict / _agent_pane_verdict / _empty_pane_verdict 签名与判定优先序及 workspace_id 回退。"""
        code = (
            "import json, sys\n"
            "from pathlib import Path\n"
            "sys.path.insert(0, sys.argv[1])\n"
            "import reclaim, audit, cleanup\n"
            "repo = Path(sys.argv[2])\n"
            "coord = Path(sys.argv[3])\n"
            "pinfo_shell = {'shell_pid': 4194501, 'foreground_processes': [{'pid': 4194501, 'name': 'zsh'}]}\n"
            "res = {\n"
            "  'hc_unmanaged_ai': reclaim.pane_verdict(\n"
            "    pane_id='t2', tab_label='orc-x7', agent={'name': 'orc-x7', 'agent_status': 'done'},\n"
            "    prefix='orc', registered={'orc'}, lead_panes=set(), repo=repo, coord_dir=coord,\n"
            "  ).evidence,\n"
            "  'hc_remote_unmanaged_empty': reclaim.pane_verdict(\n"
            "    pane_id='box/t3', tab_label='orc-x9', agent=None, prefix='orc', registered={'orc'},\n"
            "    lead_panes=set(), pane_count=1, pinfo=pinfo_shell, background=0, repo=repo, coord_dir=coord,\n"
            "  ).evidence,\n"
            "  'hc_mismatch_agent_false': reclaim._agent_pane_verdict(\n"
            "    agent={'name': 'orc-x7', 'agent_status': 'done', 'managed': False},\n"
            "    agent_name='orc-x7', label='orc-x7', prefix='orc', registered={'orc'}, repo=repo,\n"
            "    coord_dir=coord, stalled=False, gh=None, alive=None, pane_id='t2',\n"
            "    pane={'pane_id': 't2', 'managed': True},\n"
            "  ).evidence,\n"
            "  'hc_empty_nonbool_managed': reclaim._empty_pane_verdict(\n"
            "    label='orc-x9', prefix='orc', registered={'orc'}, pinfo=pinfo_shell, background=0,\n"
            "    pane_count=1, repo=repo, coord_dir=coord, pane_id='t6', pane={'managed': '1'},\n"
            "  ).evidence,\n"
            "  'hc_managed_empty_reclaim': reclaim._empty_pane_verdict(\n"
            "    label='orc-x9', prefix='orc', registered={'orc'}, pinfo=pinfo_shell, background=0,\n"
            "    pane_count=1, repo=repo, coord_dir=coord, pane_id='t6',\n"
            "    pane={'pane_id': 't6', 'managed': True}, managed=True,\n"
            "  ).verdict,\n"
            "  'hc_lead_guardrail': reclaim.pane_verdict(\n"
            "    pane_id='t1', tab_label='lead', agent={'name': 'lead-demo', 'agent_status': 'idle'},\n"
            "    prefix='orc', registered={'orc'}, lead_panes={'t1'}, repo=repo, coord_dir=coord,\n"
            "  ).evidence,\n"
            "  'herdr_compat_reclaim': reclaim.pane_verdict(\n"
            "    pane_id='w1:p2', tab_label='orc-x7', agent={'name': 'orc-x7', 'agent_status': 'done'},\n"
            "    prefix='orc', registered={'orc'}, lead_panes=set(), repo=repo, coord_dir=coord,\n"
            "  ).verdict,\n"
            "  'herdr_explicit_false': reclaim.pane_verdict(\n"
            "    pane_id='w1:p2', tab_label='orc-x7', agent={'name': 'orc-x7', 'agent_status': 'done'},\n"
            "    prefix='orc', registered={'orc'}, lead_panes=set(), repo=repo, coord_dir=coord, managed=False,\n"
            "  ).evidence,\n"
            "  'herdr_none_key': reclaim.pane_verdict(\n"
            "    pane_id='w1:p2', tab_label='orc-x7', agent={'name': 'orc-x7', 'agent_status': 'done'},\n"
            "    prefix='orc', registered={'orc'}, lead_panes=set(), repo=repo, coord_dir=coord,\n"
            "    pane={'pane_id': 'w1:p2', 'managed': None},\n"
            "  ).evidence,\n"
            "  'hc_agent_managed_true': reclaim.pane_verdict(\n"
            "    pane_id='t2', tab_label='orc-x7', agent={'name': 'orc-x7', 'agent_status': 'done', 'managed': True},\n"
            "    prefix='orc', registered={'orc'}, lead_panes=set(), repo=repo, coord_dir=coord,\n"
            "    pane={'pane_id': 't2'},\n"
            "  ).verdict,\n"
            "  'tab_ws_hc': cleanup.get_tab_workspace({'tab_id': 't1'}),\n"
            "  'tab_ws_prefer': cleanup.get_tab_workspace({'tab_id': 'w1:t1', 'workspace_id': 'wsabc12345'}),\n"
            "  'tab_ws_fallback': cleanup.get_tab_workspace({'tab_id': 'w1:t1'}),\n"
            "  'pane_ws_hc': audit.pane_workspace({'pane_id': 't1'}),\n"
            "  'pane_ws_from_pane': audit.pane_workspace({'pane_id': 't1'}, {'pane_id': 't1', 'workspace_id': 'wsabc12345'}),\n"
            "  'pane_ws_prefer': audit.pane_workspace({'pane_id': 'w1:p1', 'workspace_id': 'wsabc12345'}),\n"
            "  'pane_ws_fallback': audit.pane_workspace({'pane_id': 'w1:p1'}),\n"
            "}\n"
            "print(json.dumps(res))\n"
        )
        done = self._run_py_with_scripts(code, str(self.project), str(self.coord))
        self.assertEqual(done.code, 0, done.out + done.err)
        got = json.loads(done.out)
        self.assertEqual(got["hc_unmanaged_ai"], "owner-session")
        self.assertEqual(got["hc_remote_unmanaged_empty"], "owner-session")
        self.assertEqual(got["hc_mismatch_agent_false"], "owner-session")
        self.assertEqual(got["hc_empty_nonbool_managed"], "owner-session")
        self.assertEqual(got["hc_managed_empty_reclaim"], "reclaim")
        self.assertEqual(got["hc_lead_guardrail"], "lead-pane")
        self.assertEqual(got["herdr_compat_reclaim"], "reclaim")
        self.assertEqual(got["herdr_explicit_false"], "owner-session")
        self.assertEqual(got["herdr_none_key"], "owner-session")
        self.assertEqual(got["hc_agent_managed_true"], "reclaim")
        self.assertEqual(got["tab_ws_hc"], "")
        self.assertEqual(got["tab_ws_prefer"], "wsabc12345")
        self.assertEqual(got["tab_ws_fallback"], "w1")
        self.assertEqual(got["pane_ws_hc"], "")
        self.assertEqual(got["pane_ws_from_pane"], "wsabc12345")
        self.assertEqual(got["pane_ws_prefer"], "wsabc12345")
        self.assertEqual(got["pane_ws_fallback"], "w1")


if __name__ == "__main__":
    unittest.main()
