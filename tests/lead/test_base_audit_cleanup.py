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
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from types import SimpleNamespace

from tests.support import fake_github as fg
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


if __name__ == "__main__":
    unittest.main()
