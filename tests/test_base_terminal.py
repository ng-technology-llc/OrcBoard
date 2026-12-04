"""orc/base/terminal.py：底座的终端口子，形状和只读的函数（#66）。

世界里的名字、目录、屏幕文字都是现编的。

被测的是 `orc.base.terminal` 的公开函数。`orc.base._herdr`（下面叫 backend）只用到三处：只读实例那条直接调它的
`_run`，「我是谁」那条拿替身包住它的 `_run`，`setUp` 和名单缓存那条调它的 `forget_machines`。

三种 herdr，都放在系统临时目录下（测试守卫只放过临时目录里的 herdr）：
- 假 herdr（tests/support/fake_herdr.py）：有工作区、标签页、窗格、AI 和远程机器的一个世界；
- 坏解释器的 herdr：首行指向不存在的解释器，起它的时候系统报找不到，正好是「没装」；
- 睡过超时的 herdr。

假 herdr 的函数摆不出来的快照（两个 AI 同名、会话的 kind 是 id、不认识的状态、缺的键）用它自己的
`add_failure(command="api snapshot", stdout=…, exit=0)` 定住：先问它要现在的快照，改几处，让它之后都答这一份。
"""

import ast
import contextlib
import dataclasses
import importlib
import io
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import readonly
from tests.support import fake_herdr as fh
from tests.support import run

REPO = Path(__file__).resolve().parent.parent

# 本机的三个窗格，和远程 m1 上的一个（它在那边的编号和本机的 SHELL 相同，屏幕不同）。
CLAUDE, SHELL, CODEX = "w1:p1", "w1:p2", "w2:p1"
FAR = "m1/w1:p2"

ALPHA = "/srv/demo/alpha"
ALPHA_TOOLS = "/srv/demo/alpha/tools"
ALPHA_TREE = "/srv/demo/alpha-wt/x7"
BETA = "/srv/demo/beta"
GAMMA = "/srv/demo/gamma"

# claude 那个窗格的屏幕：四种来源各不相同，读错来源就对不上。
SCREENS = {
    "visible": "x7 visible 1\nx7 visible 2\n",
    "recent": "x7 recent 1\nx7 recent 2\nx7 recent 3\n",
    "recent-unwrapped": "x7 unwrapped 1\n",
    "detection": "x7 detection 1\n",
}
ANSI = "\x1b[31mx7 red\x1b[0m\n"
SHELL_VISIBLE = "$ make test\nok\n"
FAR_VISIBLE = "m1 visible\n"

# 假 herdr 只许报大于 4194304（Linux 最大的进程号）的号。
CLAUDE_SHELL_PID = 4194315
CLAUDE_FRONT = [(4194316, "claude", ["claude", "--resume", "demo"]), (4194317, "node", ["node", "server.js"])]
SHELL_SHELL_PID = 4194320

# 这个词不能整个写在本文件里：验收有一条对本文件的 grep，要它没有输出。
PROCESS_LIBRARY = "sub" + "process"

# 单子里写死的各个类型的字段，照定义的先后。
FIELDS = {
    "Place": ("project", "create"),
    "LaunchSpec": ("name", "place", "cwd", "argv", "kind", "prelude", "env", "labels", "session_id", "focus",
                   "start_timeout", "title"),
    "TermInfo": ("ref", "name", "project", "cwd", "pane_cwd", "status", "kind", "session_id", "completion_seq",
                 "focused", "title", "machine", "group", "group_name", "group_size"),
    "Proc": ("pid", "name", "argv", "cwd"),
    "ProcInfo": ("shell_pid", "foreground"),
    "Health": ("version", "server_ok", "detail"),
    "Ended": ("ref", "exit_code", "reason"),
}

# 只读白名单：只多放行 `herdr pane read`（本机和 --machine），别的照旧。
WHITELIST = {
    ("herdr", "pane", "read", "a:b"): True,
    ("herdr", "pane", "read", "a:b", "--source", "visible", "--lines", "5", "--format", "ansi"): True,
    ("herdr", "--machine", "m1", "pane", "read", "a:b"): True,
    ("herdr", "pane", "list"): True,
    ("herdr", "pane", "process-info", "--pane", "a:b"): True,
    ("herdr", "agent", "read", "orc-x7"): True,
    ("herdr", "pane", "close", "a:b"): False,
    ("herdr", "pane", "run", "a:b", "x"): False,
    ("herdr", "--machine", "m1", "pane", "close", "a:b"): False,
    ("herdr", "--machine", "m1", "pane", "run", "a:b", "x"): False,
    ("herdr", "pane"): False,
    ("herdr", "tab", "close", "a:b"): False,
    ("herdr", "agent", "prompt", "orc-x7", "x"): False,
    ("herdr", "--version"): False,
    ("herdr", "status"): False,
}


def load(name):
    """被测模块；还没有时给 None，由各条用例自己判失败，不让整个文件收不起来。"""
    try:
        return importlib.import_module(name)
    except ModuleNotFoundError as error:
        if error.name != name:
            raise
        return None


class ModuleCase(unittest.TestCase):
    def setUp(self):
        self.terminal = load("orc.base.terminal")
        self.backend = load("orc.base._herdr")
        if self.terminal is None or self.backend is None:
            self.fail("orc/base/terminal.py、orc/base/_herdr.py 还没有：底座的终端口子没做")

    def error(self, kind, call, *args, **kwargs):
        """`call(…)` 要抛 TerminalError，种类要是 `kind`；返回那个错误。"""
        with self.assertRaises(self.terminal.TerminalError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.kind, kind, str(caught.exception))
        return caught.exception


class TerminalCase(ModuleCase):
    """假 herdr 的世界：本机两处、三个窗格，外加两台远程机器。

    w1:p1  alpha 的标签页 build   claude「orc-x7」在 working，聚焦，窗格目录和前台目录不同
    w1:p2  alpha 的标签页 build   只有 shell
    w2:p1  beta 的标签页 review   codex「orc-r7」在 idle
    m1（启用）、m2（停用）各有一个只有 shell 的 w1:p2。
    """

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="base-terminal-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        s = self.state = fh.new_world(self.tmp / "world" / "state.json")
        fh.install_fake_herdr(s)
        fh.add_workspace(s, "w1", label="alpha", cwd=ALPHA)
        fh.add_workspace(s, "w2", label="beta", cwd=BETA)
        fh.add_tab(s, "w1:t1", ws="w1", label="build")
        fh.add_tab(s, "w2:t1", ws="w2", label="review")
        fh.add_pane(s, CLAUDE, tab="w1:t1", cwd=ALPHA, screen="x7 default\n", screens=SCREENS, ansi=ANSI,
                    shell_pid=CLAUDE_SHELL_PID, foreground=CLAUDE_FRONT)
        fh.add_pane(s, SHELL, tab="w1:t1", cwd=ALPHA_TOOLS, screen="shell default\n",
                    screens={"visible": SHELL_VISIBLE}, shell_pid=SHELL_SHELL_PID)
        fh.add_pane(s, CODEX, tab="w2:t1", cwd=BETA, screen="r7 screen\n")
        fh.add_agent(s, CLAUDE, name="orc-x7", kind="claude", status="working", title="\x1b[1mclaude x7\x1b[0m",
                     foreground_cwd=ALPHA_TREE, focused=True, completion_seq=3)
        fh.add_agent(s, CODEX, name="orc-r7", kind="codex", status="idle")
        for machine, enabled in (("m1", True), ("m2", False)):
            fh.add_machine(s, machine, enabled=enabled)
            fh.add_workspace(s, "w1", label="gamma", cwd=GAMMA, machine=machine)
            fh.add_tab(s, "w1:t1", ws="w1", label="far", machine=machine)
            fh.add_pane(s, "w1:p2", tab="w1:t1", cwd=GAMMA, screen=f"{machine} default\n",
                        screens={"visible": f"{machine} visible\n"}, machine=machine)
        # 口子函数是在测试进程里调的，不经 run：让它们按名字找到假 herdr。
        found = mock.patch.dict(os.environ, run.fake_env())
        found.start()
        self.addCleanup(found.stop)
        self.backend.forget_machines()

    @contextlib.contextmanager
    def env(self, **values):
        """`with` 里进程环境多这几个变量；值给 None 的是没有这个变量。"""
        with mock.patch.dict(os.environ):
            for name, value in values.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            yield

    def path(self, *directories):
        """`with` 里进程的 PATH 只有这几个目录。"""
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(str(d) for d in directories)})

    def one_off_herdr(self, text):
        """一次性的 herdr 小脚本，放在新建的临时目录里；返回那个目录。"""
        directory = Path(tempfile.mkdtemp(prefix="base-terminal-herdr-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "herdr"
        program.write_text(text, encoding="utf-8")
        program.chmod(0o755)
        return directory

    def without_herdr(self):
        """`with` 里按名字找到的 herdr 起不来。PATH 里不能真的没有 herdr：守卫找不到就当成在起真程序。"""
        return self.path(self.one_off_herdr("#!/nonexistent/interpreter\n"))

    def answer_snapshot_with(self, edit):
        """让假 herdr 之后每次 `api snapshot` 都答现在这份改过的。`edit(agents, panes)` 拿到按窗格编号排的两张表。"""
        done = run.run(["herdr", "api", "snapshot"], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        answer = json.loads(done.out)
        snapshot = answer["result"]["snapshot"]
        edit({entry["pane_id"]: entry for entry in snapshot["agents"]},
             {entry["pane_id"]: entry for entry in snapshot["panes"]})
        fh.add_failure(self.state, command="api snapshot", stdout=json.dumps(answer) + "\n", exit=0)

    def terms(self, **kwargs):
        """`list_terms(…)` 的结果，按编号排成表。"""
        return {term.ref: term for term in self.terminal.list_terms(**kwargs)}


# ---------------------------------------------------------------------------------------- 列终端


class ListTermsTest(TerminalCase):
    def test_every_pane_is_one_term(self):
        listed = self.terminal.list_terms()
        self.assertEqual(sorted(term.ref for term in listed), [CLAUDE, SHELL, CODEX])
        for term in listed:
            self.assertIsInstance(term, self.terminal.TermInfo)
        self.assertEqual(self.terms()[CODEX], self.terminal.TermInfo(
            ref=CODEX, name="orc-r7", project="beta", cwd=BETA, pane_cwd=BETA, status="idle", kind="codex",
            session_id=None, completion_seq=0, focused=False, title="", machine=None, group="w2:t1",
            group_name="review", group_size=1))

    def test_pane_without_an_ai_is_named_after_its_tab_and_has_no_kind(self):
        shell = self.terms()[SHELL]
        self.assertEqual((shell.kind, shell.status, shell.name, shell.completion_seq),
                         (None, "unknown", "build", None))
        self.assertEqual((shell.session_id, shell.title, shell.project), (None, "", "alpha"))

    def test_ai_term_has_the_ai_name_and_shares_its_group_with_the_shell_beside_it(self):
        terms = self.terms()
        claude, shell, codex = terms[CLAUDE], terms[SHELL], terms[CODEX]
        self.assertEqual((claude.name, claude.group_name), ("orc-x7", "build"))
        self.assertEqual((claude.kind, claude.status, claude.project), ("claude", "working", "alpha"))
        self.assertEqual(claude.group, shell.group)
        self.assertNotEqual(claude.group, codex.group)
        self.assertEqual((claude.group_size, shell.group_size, codex.group_size), (2, 2, 1))

    def test_pane_directory_and_foreground_directory_are_given_apart(self):
        terms = self.terms()
        self.assertEqual((terms[CLAUDE].pane_cwd, terms[CLAUDE].cwd), (ALPHA, ALPHA_TREE))
        self.assertEqual((terms[SHELL].pane_cwd, terms[SHELL].cwd), (ALPHA_TOOLS, ALPHA_TOOLS))

    def test_focus_title_and_completion_count_are_the_ones_herdr_reports(self):
        terms = self.terms()
        claude = terms[CLAUDE]
        # 标题要的是去掉控制字符的那份。
        self.assertEqual((claude.focused, claude.title, claude.completion_seq), (True, "claude x7", 3))
        self.assertEqual((terms[SHELL].focused, terms[CODEX].focused), (False, False))
        # 一轮都没做完的 AI，计数是 0，不是 None。
        self.assertEqual(terms[CODEX].completion_seq, 0)
        self.assertIsNotNone(terms[CODEX].completion_seq)

    def test_session_id_is_the_value_only_when_the_session_kind_is_id(self):
        def edit(agents, panes):
            for entries in (agents, panes):
                entries[CLAUDE]["agent_session"] = {"agent": "claude", "kind": "id", "source": "hook",
                                                    "value": "sess-x7"}
                entries[CODEX]["agent_session"] = {"agent": "codex", "kind": "session_id", "source": "hook",
                                                   "value": "sess-r7"}

        self.answer_snapshot_with(edit)
        terms = self.terms()
        self.assertEqual((terms[CLAUDE].session_id, terms[CODEX].session_id, terms[SHELL].session_id),
                         ("sess-x7", None, None))

    def test_session_id_is_none_for_an_empty_value_or_no_session(self):
        def edit(agents, panes):
            for entries in (agents, panes):
                entries[CLAUDE]["agent_session"] = {"agent": "claude", "kind": "id", "source": "hook", "value": ""}
                entries[CODEX]["agent_session"] = None

        self.answer_snapshot_with(edit)
        terms = self.terms()
        self.assertEqual((terms[CLAUDE].session_id, terms[CODEX].session_id), (None, None))
        self.assertEqual((terms[CLAUDE].kind, terms[CODEX].kind), ("claude", "codex"))

    def test_status_outside_the_four_known_ones_is_unknown(self):
        def edit(agents, panes):
            for entries in (agents, panes):
                entries[CODEX]["agent_status"] = "starting"

        self.answer_snapshot_with(edit)
        terms = self.terms()
        self.assertEqual((terms[CODEX].status, terms[CLAUDE].status), ("unknown", "working"))

    def test_completion_seq_is_none_when_herdr_gives_no_integer(self):
        # 真 herdr 的 AI 条目里，这个键有的是 null，有的干脆没有。
        def edit(agents, panes):
            agents[CLAUDE]["completion_seq"] = None
            del agents[CODEX]["completion_seq"]

        self.answer_snapshot_with(edit)
        terms = self.terms()
        self.assertEqual((terms[CLAUDE].completion_seq, terms[CODEX].completion_seq), (None, None))
        self.assertEqual((terms[CLAUDE].name, terms[CODEX].name), ("orc-x7", "orc-r7"))

    def test_cwd_falls_back_to_the_pane_directory_without_a_foreground_one(self):
        def edit(agents, panes):
            for entries in (agents, panes):
                entries[CODEX]["foreground_cwd"] = None

        self.answer_snapshot_with(edit)
        codex = self.terms()[CODEX]
        self.assertEqual((codex.cwd, codex.pane_cwd), (BETA, BETA))

    def test_ai_listed_without_its_kind_takes_it_from_its_session(self):
        # 恢复失败的窗格在 AI 列表里没有 agent 键，种类只在 agent_session.agent 里：整轮不许因为它读不出来。
        fh.add_pane(self.state, "w2:p2", tab="w2:t1", cwd=BETA)
        fh.add_agent(self.state, "w2:p2", name="orc-m3", kind="agy", has_agent_key=False)
        terms = self.terms()
        self.assertEqual(sorted(terms), [CLAUDE, SHELL, CODEX, "w2:p2"])
        self.assertEqual((terms["w2:p2"].kind, terms["w2:p2"].name), ("agy", "orc-m3"))

    def test_project_keeps_the_terms_of_that_place_only(self):
        self.assertEqual(sorted(self.terms(project="beta")), [CODEX])
        self.assertEqual(sorted(self.terms(project="alpha")), [CLAUDE, SHELL])
        # 「一处」认的是它的名字，不是 herdr 的工作区编号。
        self.assertEqual(self.terminal.list_terms(project="w2"), [])
        self.assertEqual(self.terminal.list_terms(project="nowhere"), [])

    def test_here_keeps_the_terms_of_the_callers_own_place(self):
        with self.env(HERDR_WORKSPACE_ID="w2"):
            self.assertEqual(sorted(self.terms(here=True)), [CODEX])
        with self.env(HERDR_WORKSPACE_ID="w1"):
            self.assertEqual(sorted(self.terms(here=True)), [CLAUDE, SHELL])

    def test_here_outside_any_place_is_invalid(self):
        with self.env(HERDR_WORKSPACE_ID=None):
            self.error("invalid", self.terminal.list_terms, here=True)


# ---------------------------------------------------------------------------------------- 找一个终端


class GetTest(TerminalCase):
    def test_get_finds_a_term_by_its_ref(self):
        claude, shell = self.terminal.get(CLAUDE), self.terminal.get(SHELL)
        self.assertEqual((claude.ref, claude.name, claude.kind), (CLAUDE, "orc-x7", "claude"))
        self.assertEqual((shell.ref, shell.kind), (SHELL, None))

    def test_get_finds_a_term_by_the_name_of_its_ai(self):
        self.assertEqual(self.terminal.get("orc-r7").ref, CODEX)
        self.assertEqual(self.terminal.get("orc-x7").ref, CLAUDE)

    def test_get_gives_none_for_what_is_not_there(self):
        self.assertEqual(self.terminal.get(CODEX).ref, CODEX)
        for target in ("w9:p9", "orc-nobody"):
            with self.subTest(target=target):
                self.assertIsNone(self.terminal.get(target))

    def test_get_does_not_take_a_tab_name_for_an_ai_name(self):
        # shell 那条的 name 是标签页的名字 build；按名字找只认 AI 的名字。
        self.assertEqual(self.terms()[SHELL].name, "build")
        self.assertIsNone(self.terminal.get("build"))
        self.assertIsNone(self.terminal.get("review"))

    def test_get_by_a_name_two_ais_share_is_invalid(self):
        def edit(agents, panes):
            agents[CODEX]["name"] = "orc-x7"

        self.answer_snapshot_with(edit)
        self.error("invalid", self.terminal.get, "orc-x7")
        # 按编号找不受同名影响。
        self.assertEqual(self.terminal.get(CODEX).ref, CODEX)


# ---------------------------------------------------------------------------------------- 我是谁


class WhoAmITest(TerminalCase):
    def never_starting_herdr(self):
        return mock.patch.object(self.backend, "_run", side_effect=AssertionError("不该起 herdr"))

    def test_current_ref_and_place_give_the_environment_back_as_it_is(self):
        with self.env(HERDR_PANE_ID=SHELL, HERDR_WORKSPACE_ID="w1"), self.never_starting_herdr():
            self.assertEqual((self.terminal.current_ref(), self.terminal.current_place()), (SHELL, "w1"))

    def test_current_ref_and_place_are_none_outside_a_terminal(self):
        with self.env(HERDR_PANE_ID=None, HERDR_WORKSPACE_ID=None), self.never_starting_herdr():
            self.assertIsNone(self.terminal.current_ref())
            self.assertIsNone(self.terminal.current_place())

    def test_current_ref_and_place_are_none_for_an_empty_variable(self):
        with self.env(HERDR_PANE_ID="", HERDR_WORKSPACE_ID=""), self.never_starting_herdr():
            self.assertIsNone(self.terminal.current_ref())
            self.assertIsNone(self.terminal.current_place())

    def test_current_is_the_callers_own_term(self):
        with self.env(HERDR_PANE_ID=SHELL):
            shell = self.terminal.current()
        with self.env(HERDR_PANE_ID=CLAUDE):
            claude = self.terminal.current()
        self.assertEqual((shell.ref, shell.name, shell.kind), (SHELL, "build", None))
        self.assertEqual((claude.ref, claude.name, claude.kind), (CLAUDE, "orc-x7", "claude"))

    def test_current_is_none_outside_a_terminal_even_with_the_server_down(self):
        fh.set_down(self.state)
        with self.env(HERDR_PANE_ID=None):
            self.assertIsNone(self.terminal.current())


# ---------------------------------------------------------------------------------------- 读屏


class ReadTest(TerminalCase):
    def test_read_by_ref_gives_the_screen_of_the_source_asked_for(self):
        for source, text in SCREENS.items():
            with self.subTest(source=source):
                self.assertEqual(self.terminal.read(CLAUDE, source=source), text)

    def test_read_by_ai_name_gives_the_screen_of_the_source_asked_for(self):
        for source, text in SCREENS.items():
            with self.subTest(source=source):
                self.assertEqual(self.terminal.read("orc-x7", source=source), text)

    def test_read_with_lines_gives_that_many_last_lines(self):
        self.assertEqual(self.terminal.read(CLAUDE, source="recent", lines=2), "x7 recent 2\nx7 recent 3\n")
        self.assertEqual(self.terminal.read("orc-x7", source="recent", lines=2), "x7 recent 2\nx7 recent 3\n")

    def test_read_by_ref_works_on_a_pane_without_an_ai(self):
        self.assertEqual(self.terminal.read(SHELL, source="visible"), SHELL_VISIBLE)

    def test_read_by_a_tab_name_is_gone_with_the_herdr_code(self):
        # 按名字读走 agent read，那里没有 AI：herdr 报 agent_not_found。
        error = self.error("gone", self.terminal.read, "build", source="visible")
        self.assertEqual((error.code, error.remote, error.typed_nothing), ("agent_not_found", None, False))

    def test_read_of_a_pane_that_is_not_there_is_gone(self):
        error = self.error("gone", self.terminal.read, "w9:p9", source="recent")
        self.assertEqual(error.code, "pane_not_found")

    def test_read_as_ansi_keeps_the_colours(self):
        self.assertEqual(self.terminal.read(CLAUDE, source="recent", fmt="ansi"), ANSI)

    def test_read_refuses_a_format_or_source_it_does_not_know(self):
        self.error("invalid", self.terminal.read, CLAUDE, source="recent", fmt="html")
        self.error("invalid", self.terminal.read, CLAUDE, source="bogus")

    def test_read_without_a_named_source_is_a_type_error(self):
        with self.assertRaises(TypeError):
            self.terminal.read(CLAUDE)
        with self.assertRaises(TypeError):
            self.terminal.read(CLAUDE, "recent")

    def test_read_of_a_remote_pane_gives_the_screen_on_that_machine(self):
        self.assertEqual(self.terminal.read(FAR, source="visible"), FAR_VISIBLE)

    def test_read_refuses_a_machine_that_is_not_saved_or_not_enabled(self):
        # m2 存着但停用，它上面真有这个窗格：拦住它的只能是「没启用」。
        for target in ("m9/w1:p2", "m2/w1:p2"):
            with self.subTest(target=target):
                self.error("invalid", self.terminal.read, target, source="visible")

    def test_read_refuses_a_target_that_is_neither_a_ref_nor_an_ai_name(self):
        for target in ("Not A Name", ""):
            with self.subTest(target=target):
                self.error("invalid", self.terminal.read, target, source="visible")


# ---------------------------------------------------------------------------------------- 进程


class ProcessesTest(TerminalCase):
    def test_processes_gives_the_shell_and_what_runs_in_front(self):
        proc = self.terminal.Proc
        self.assertEqual(self.terminal.processes(CLAUDE), self.terminal.ProcInfo(
            shell_pid=4194315,
            foreground=(proc(pid=4194316, name="claude", argv=("claude", "--resume", "demo"), cwd=ALPHA),
                        proc(pid=4194317, name="node", argv=("node", "server.js"), cwd=ALPHA))))

    def test_processes_of_an_idle_shell_has_nothing_in_front(self):
        self.assertEqual(self.terminal.processes(SHELL),
                         self.terminal.ProcInfo(shell_pid=4194320, foreground=()))

    def test_processes_of_a_pane_that_is_not_there_is_gone(self):
        error = self.error("gone", self.terminal.processes, "w9:p9")
        self.assertEqual(error.code, "pane_not_found")


# ---------------------------------------------------------------------------------------- 体检


class HealthTest(TerminalCase):
    def test_health_reads_the_version_and_finds_the_server(self):
        self.assertEqual(self.terminal.health(), self.terminal.Health(version="0.9.5", server_ok=True, detail=""))

    def test_health_gives_the_version_herdr_prints(self):
        fh.add_failure(self.state, command="--version", stdout="herdr 0.9.4\n", exit=0)
        self.assertEqual(self.terminal.health(), self.terminal.Health(version="0.9.4", server_ok=True, detail=""))

    def test_health_with_the_server_down_keeps_the_version_it_read(self):
        fh.set_down(self.state)
        self.assertEqual(self.terminal.health(),
                         self.terminal.Health(version="0.9.5", server_ok=False, detail="not_running"))

    def test_health_without_herdr_is_missing_and_does_not_raise(self):
        with self.without_herdr():
            health = self.terminal.health()
        self.assertEqual(health, self.terminal.Health(version=None, server_ok=False, detail="missing"))


# ---------------------------------------------------------------------------------------- 错误分类


class ErrorKindTest(TerminalCase):
    def reads(self):
        """每个要起 herdr 的只读函数各一条。"""
        t = self.terminal
        return {
            "list_terms": t.list_terms,
            "get": lambda: t.get(CLAUDE),
            "current": t.current,
            "read by ref": lambda: t.read(CLAUDE, source="recent"),
            "read by name": lambda: t.read("orc-x7", source="recent"),
            "processes": lambda: t.processes(CLAUDE),
            "snapshot": t.snapshot,
            "machines": t.machines,
        }

    def test_server_down_is_not_running_for_every_read(self):
        fh.set_down(self.state)
        for name, call in self.reads().items():
            with self.subTest(read=name), self.env(HERDR_PANE_ID=CLAUDE):
                error = self.error("not_running", call)
                self.assertEqual((error.typed_nothing, error.code, error.remote), (True, "server_not_running", None))

    def test_herdr_that_cannot_start_is_missing_for_every_read(self):
        for name, call in self.reads().items():
            with self.subTest(read=name), self.env(HERDR_PANE_ID=CLAUDE), self.without_herdr():
                error = self.error("missing", call)
                self.assertEqual((error.typed_nothing, error.code, error.remote), (True, None, None))

    def test_failure_of_a_remote_command_is_error_whatever_the_code(self):
        # 远程命令跑过以后的失败不能证明对面什么都没发生：一律 error，herdr 的码照样留着。
        error = self.error("error", self.terminal.read, "m1/w9:p9", source="visible")
        self.assertEqual((error.code, error.remote, error.typed_nothing), ("pane_not_found", "m1", False))

    def test_herdr_that_outlives_the_timeout_is_timeout_and_names_the_machine(self):
        # 不用 exec 的话超时只杀掉 sh，sleep 占着输出管道，用例要等满 2 秒。后面留着原来的目录：sh 要找到 sleep。
        sleeping = self.one_off_herdr("#!/bin/sh\nexec sleep 2\n")
        with self.path(sleeping, *os.environ["PATH"].split(os.pathsep)):
            error = self.error("timeout", self.terminal.snapshot, machine="m1", timeout=0.5)
        self.assertEqual((error.remote, error.typed_nothing), ("m1", False))

    def test_failure_herdr_does_not_explain_is_error_without_a_code(self):
        fh.add_failure(self.state, command="pane read", who=SHELL, stdout="screen text to keep out\n",
                       stderr="boom\n", exit=3)
        error = self.error("error", self.terminal.read, SHELL, source="visible")
        self.assertIsNone(error.code)
        # 屏幕上的字不进错误信息。
        self.assertNotIn("screen text to keep out", str(error))


class MachineListTest(TerminalCase):
    def test_saved_machine_list_is_kept_between_remote_reads_until_forgotten(self):
        # 第二次问机器名单时假 herdr 报错：只有名单是存着的，第二次读才读得成。
        fh.add_failure(self.state, command="machine list", nth=2, code="server_not_running")
        self.assertEqual(self.terminal.read(FAR, source="visible"), FAR_VISIBLE)
        self.assertEqual(self.terminal.read(FAR, source="visible"), FAR_VISIBLE)
        self.backend.forget_machines()
        self.error("not_running", self.terminal.read, FAR, source="visible")


# ---------------------------------------------------------------------------------------- 只读实例


class ReadonlyInstanceTest(TerminalCase):
    @contextlib.contextmanager
    def readonly_instance(self):
        # 拒绝时 readonly.check_exec 自己会打一行，60 秒内同一种只打一次：收住这一行，也不把「打过了」留给别的用例。
        with mock.patch.object(readonly, "ENABLED", True), mock.patch.dict(readonly._last_refused, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            yield

    def test_readonly_instance_reads_a_pane_without_an_ai_by_its_ref(self):
        with self.readonly_instance():
            self.assertEqual(self.terminal.read(SHELL, source="visible"), SHELL_VISIBLE)

    def test_readonly_instance_reads_by_ai_name(self):
        with self.readonly_instance():
            self.assertEqual(self.terminal.read("orc-x7", source="recent"), SCREENS["recent"])

    def test_readonly_instance_reads_a_remote_pane(self):
        with self.readonly_instance():
            self.assertEqual(self.terminal.read(FAR, source="visible"), FAR_VISIBLE)

    def test_readonly_instance_refuses_a_write_before_herdr_starts(self):
        with self.readonly_instance():
            error = self.error("readonly", self.backend._run, "tab", "close", "w2:t1")
        self.assertFalse(error.typed_nothing)
        self.assertEqual(sorted(tab["tab_id"] for tab in fh.tabs(self.state)), ["w1:t1", "w2:t1"])
        self.assertEqual(fh.closed(self.state), [])

    def test_readonly_instance_health_says_readonly_and_does_not_raise(self):
        with self.readonly_instance():
            health = self.terminal.health()
        self.assertEqual(health, self.terminal.Health(version=None, server_ok=False, detail="readonly"))


class ReadonlyWhitelistTest(unittest.TestCase):
    """白名单本身，不经口子。"""

    def test_command_line_check_lets_pane_read_through_and_still_refuses_pane_writes(self):
        commands = (
            ["herdr", "pane", "read", "a:b"],
            ["herdr", "--machine", "m1", "pane", "read", "a:b"],
            ["herdr", "pane", "close", "a:b"],
            ["herdr", "pane", "run", "a:b", "x"],
        )
        codes = [run.run([sys.executable, "-I", "readonly.py", *command], cwd=REPO).code for command in commands]
        self.assertEqual(codes, [0, 0, 1, 1])

    def test_whitelist_gains_pane_read_and_nothing_else(self):
        self.assertEqual({argv: readonly.is_allowed(list(argv)) for argv in WHITELIST}, WHITELIST)


# ---------------------------------------------------------------------------------------- 事件


class EventsTest(ModuleCase):
    def test_events_is_unsupported_in_this_batch(self):
        self.error("unsupported", self.terminal.events)
        self.error("unsupported", self.terminal.events, project="alpha")


# ---------------------------------------------------------------------------------------- 给看板过渡用的两个


class BoardShapeTest(TerminalCase):
    """`snapshot()`、`machines()` 返回的要和今天 `herdr.py` 给看板的一字不差。"""

    def setUp(self):
        super().setUp()
        # 在用例里才 import：看板换完调用处、`herdr.py` 删掉以后，坏的只是这几条。
        self.board_herdr = importlib.import_module("herdr")
        # 三种要补、要丢的 AI：没有 agent 键的（种类从会话里补）、连会话里也没有的（丢掉）、没有名字的（补成空串）。
        s = self.state
        for pane in ("w2:p2", "w2:p3", "w2:p4"):
            fh.add_pane(s, pane, tab="w2:t1", cwd=BETA)
        fh.add_agent(s, "w2:p2", name="orc-m3", kind="agy", has_agent_key=False)
        fh.add_agent(s, "w2:p3", name="orc-m4", kind="agy", has_agent_key=False, session_kind=False)
        fh.add_agent(s, "w2:p4", name=None, kind="claude")

    def test_snapshot_is_the_one_the_board_reads_today(self):
        snapshot = self.terminal.snapshot()
        self.assertEqual(snapshot, self.board_herdr.snapshot())
        agents = {entry["pane_id"]: entry for entry in snapshot["agents"]}
        self.assertEqual(sorted(agents), [CLAUDE, CODEX, "w2:p2", "w2:p4"])
        self.assertEqual((agents["w2:p2"]["agent"], agents["w2:p4"]["name"]), ("agy", ""))
        self.assertEqual(sorted(entry["pane_id"] for entry in snapshot["panes"]),
                         [CLAUDE, SHELL, CODEX, "w2:p2", "w2:p3", "w2:p4"])
        self.assertEqual(sorted(entry["label"] for entry in snapshot["workspaces"]), ["alpha", "beta"])

    def test_snapshot_of_a_machine_is_the_remote_one_the_board_reads_today(self):
        snapshot = self.terminal.snapshot(machine="m1")
        self.assertEqual(snapshot, self.board_herdr.remote_snapshot("m1", 10))
        self.assertEqual([entry["pane_id"] for entry in snapshot["panes"]], ["w1:p2"])
        self.assertEqual([entry["label"] for entry in snapshot["workspaces"]], ["gamma"])

    def test_machines_is_the_list_the_board_reads_today(self):
        machines = self.terminal.machines()
        self.assertEqual(machines, self.board_herdr.machines())
        self.assertEqual(machines, [{"label": "m1", "target": "m1", "enabled": True},
                                    {"label": "m2", "target": "m2", "enabled": False}])


# ---------------------------------------------------------------------------------------- 形状


class TerminalErrorTest(ModuleCase):
    def test_only_missing_not_running_and_invalid_prove_nothing_was_typed(self):
        expected = {"missing": True, "not_running": True, "invalid": True, "gone": False, "timeout": False,
                    "unsupported": False, "readonly": False, "error": False}
        self.assertEqual({kind: self.terminal.TerminalError("x", kind=kind).typed_nothing for kind in expected},
                         expected)

    def test_terminal_error_carries_message_kind_machine_and_herdr_code(self):
        bare = self.terminal.TerminalError("没读到")
        self.assertIsInstance(bare, Exception)
        self.assertEqual((str(bare), bare.kind, bare.remote, bare.code), ("没读到", "error", None, None))
        full = self.terminal.TerminalError("没读到", "gone", "m1", "pane_not_found")
        self.assertEqual((str(full), full.kind, full.remote, full.code), ("没读到", "gone", "m1", "pane_not_found"))


class TypesTest(ModuleCase):
    def test_each_type_has_the_fields_the_issue_fixes_in_that_order(self):
        for name, fields in FIELDS.items():
            with self.subTest(type=name):
                found = tuple(field.name for field in dataclasses.fields(getattr(self.terminal, name)))
                self.assertEqual(found, fields)

    def test_types_cannot_be_changed_after_they_are_made(self):
        t = self.terminal
        made = [
            t.Place(),
            t.LaunchSpec(name="orc-x7", place=t.Place(), cwd=Path(ALPHA), argv=None),
            t.Proc(pid=4194316, name="claude", argv=("claude",), cwd=ALPHA),
            t.ProcInfo(shell_pid=4194315, foreground=()),
            t.Health(version="0.9.5", server_ok=True, detail=""),
            t.Ended(ref=CLAUDE, exit_code=0, reason="exited"),
        ]
        for value in made:
            first = dataclasses.fields(value)[0].name
            with self.subTest(type=type(value).__name__), self.assertRaises(dataclasses.FrozenInstanceError):
                setattr(value, first, "changed")

    def test_place_and_launch_spec_defaults(self):
        t = self.terminal
        place = t.Place()
        self.assertEqual((place.project, place.create), (None, False))
        spec = t.LaunchSpec(name="orc-x7", place=place, cwd=Path(ALPHA), argv=None)
        self.assertEqual(
            (spec.kind, spec.prelude, dict(spec.env), dict(spec.labels), spec.session_id, spec.focus,
             spec.start_timeout, spec.title),
            (None, None, {}, {}, None, False, 30.0, None))

    def test_a_term_ref_is_a_plain_string(self):
        self.assertIs(self.terminal.TermRef, str)


# ---------------------------------------------------------------------------------------- 源码上的规矩


class SourceRulesTest(ModuleCase):
    """验收里两条 grep 的同一个意思，对着这张单的两个模块的源码查。"""

    def setUp(self):
        super().setUp()
        self.sources = {module.__name__: Path(module.__file__).read_text(encoding="utf-8")
                        for module in (self.terminal, self.backend)}

    def test_only_run_in_the_herdr_module_names_the_process_library(self):
        # grep 那个词：terminal.py 里没有，_herdr.py 里只命中 _run 的函数体（连 import 那一行也在里面）。
        source = self.sources["orc.base._herdr"]
        spans = [(node.lineno, node.end_lineno) for node in ast.parse(source).body
                 if isinstance(node, ast.FunctionDef) and node.name == "_run"]
        self.assertEqual(len(spans), 1, "_herdr.py 顶层要有、且只有一个 _run")
        first, last = spans[0]
        outside = [f"_herdr.py:{number}: {line.strip()}"
                   for number, line in enumerate(source.splitlines(), start=1)
                   if PROCESS_LIBRARY in line and not first <= number <= last]
        outside += [f"terminal.py:{number}: {line.strip()}"
                    for number, line in enumerate(self.sources["orc.base.terminal"].splitlines(), start=1)
                    if PROCESS_LIBRARY in line]
        self.assertEqual(outside, [])

    def test_imports_are_the_standard_library_readonly_remote_ids_and_the_base_only(self):
        package = ["orc", "base"]
        outside = []
        for name, source in self.sources.items():
            imported = []
            for node in ast.walk(ast.parse(source)):
                if isinstance(node, ast.Import):
                    imported += [alias.name for alias in node.names]
                elif isinstance(node, ast.ImportFrom):
                    above = package[: len(package) - (node.level - 1)] if node.level else []
                    module = ".".join(above + ([node.module] if node.module else []))
                    imported += [f"{module}.{alias.name}" for alias in node.names]
            outside += sorted(
                f"{name}: {what}" for what in imported
                if what.split(".")[0] not in sys.stdlib_module_names
                and not any(what == allowed or what.startswith(allowed + ".")
                            for allowed in ("readonly", "common.remote_ids", "orc.base")))
        self.assertEqual(outside, [])


if __name__ == "__main__":
    unittest.main()
