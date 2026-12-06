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
import itertools
import json
import os
import shutil
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import readonly
from tests.support import fake_hc as fhc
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
    "Place": ("project", "create", "backend"),
    "LaunchSpec": ("name", "place", "cwd", "argv", "kind", "prelude", "env", "labels", "session_id", "focus",
                   "start_timeout", "title"),
    "TermInfo": ("ref", "name", "project", "cwd", "pane_cwd", "status", "kind", "session_id", "completion_seq",
                 "focused", "title", "machine", "group", "group_name", "group_size"),
    "Proc": ("pid", "name", "argv", "cwd"),
    "ProcInfo": ("shell_pid", "foreground"),
    "Health": ("version", "server_ok", "detail"),
    "Ended": ("ref", "exit_code", "reason"),
    "TerminalEvent": (
        "type",
        "ref",
        "seq",
        "status",
        "turn",
        "state",
        "exit_code",
        "reason",
        "changed_at_ms",
        "changed_at",
        "project",
        "name",
        "labels",
        "data",
    ),
    "EphemeralResult": ("output", "exit_code", "reason", "timed_out", "blocked", "ref", "cleaned", "complete", "read_why"),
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
        self.hc_backend = load("orc.base._hc")
        if self.terminal is None or self.backend is None or self.hc_backend is None:
            self.fail("orc/base/terminal.py、orc/base/_herdr.py、orc/base/_hc.py 缺少终端口子模块")
        self.terminal._reset_hc_cooldown()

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

    def test_readonly_instance_allows_hc_events_without_writing(self):
        hc_state = self.tmp / "hc" / "state.json"
        fhc.init_state(hc_state)
        fhc.install_fake_hc(hc_state)
        fhc.add_terminal(
            hc_state,
            ALPHA,
            tid="t1b",
            name="orc-ro1",
            template="claude",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "alpha", "orc.kind": "claude"},
        )
        fhc.set_status(hc_state, "t1b", "working")
        fhc.set_status(hc_state, "t1b", "done")

        self.assertTrue(readonly.is_allowed(["hc", "events", "--json", "--label", "orc.managed=1"]))
        for blocked in (
            ["hc", "connect"],
            ["hc", "run", "--bg", "--no-parent", "--", "true"],
            ["hc", "send", "t1b", "hi"],
            ["hc", "kill", "t1b"],
            ["hc", "rm", "t1b"],
        ):
            self.assertFalse(readonly.is_allowed(blocked), blocked)

        before_records = list(fhc.load(hc_state)["records"])
        with self.env(**run.fake_env()), mock.patch.object(readonly, "ENABLED", True), \
                mock.patch.dict(readonly._last_refused, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            with mock.patch("orc.base._hc._rpc_call", side_effect=AssertionError("readonly events must not call hc connect")):
                evs = list(itertools.islice(self.terminal.events(label="orc.managed=1"), 3))
            for blocked_call in (
                lambda: self.terminal.send("t1b", "blocked"),
                lambda: self.terminal.run_ephemeral(["echo", "hi"], cwd=ALPHA),
                lambda: self.hc_backend.close("t1b"),
            ):
                err = self.error("readonly", blocked_call)
                self.assertEqual(err.kind, "readonly")
        self.assertEqual([(e.type, e.ref, e.status) for e in evs[:2]], [("status", "t1b", "working"), ("status", "t1b", "done")])
        self.assertEqual(evs[2].type, "turn")
        self.assertEqual(evs[2].turn, 1)
        after_records = [r for r in fhc.load(hc_state)["records"] if r["action"] != "events"]
        self.assertEqual(after_records, [r for r in before_records if r["action"] != "events"])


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


class EventsTest(TerminalCase):
    def test_events_keeps_herdr_world_unsupported(self):
        self.error("unsupported", self.terminal.events)
        self.error("unsupported", self.terminal.events, project="alpha")
        self.error("unsupported", self.terminal.events, terminal=CLAUDE)
        self.error("unsupported", self.terminal.events, children_of=CLAUDE)

    def test_events_dual_world_routes_hc_and_keeps_herdr_explicit_unsupported(self):
        hc_state = self.tmp / "hc" / "state.json"
        fhc.init_state(hc_state)
        fhc.install_fake_hc(hc_state)
        fhc.add_terminal(
            hc_state,
            GAMMA,
            tid="t1b",
            name="orc-c1",
            template="claude",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "gamma"},
        )
        fhc.set_status(hc_state, "t1b", "working")
        with self.env(**run.fake_env()):
            self.error("unsupported", self.terminal.events, terminal=CLAUDE)
            self.error("unsupported", self.terminal.events, project="alpha")
            with self.env(HERDR_PANE_ID=CLAUDE):
                self.error("unsupported", self.terminal.events)
                with mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "hc" else "/bin/" + cmd):
                    self.error("unsupported", self.terminal.events, label="orc.managed=1")
            got = list(itertools.islice(self.terminal.events(label="orc.managed=1"), 1))
        self.assertEqual([(e.type, e.ref, e.status, e.project) for e in got], [("status", "t1b", "working", "gamma")])

    def test_events_herdr_env_routes_hc_by_name_target_and_hc_only_project(self):
        hc_state = self.tmp / "hc" / "state.json"
        fhc.init_state(hc_state)
        fhc.install_fake_hc(hc_state)
        fhc.add_terminal(
            hc_state,
            GAMMA,
            tid="t1b",
            name="orc-c1",
            template="claude",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "gamma"},
        )
        fhc.add_terminal(
            hc_state,
            GAMMA,
            tid="t2b",
            name="orc-c2",
            parent="t1b",
            template="claude",
            status="idle",
            labels={"orc.managed": "1", "orc.project": "gamma"},
        )
        fhc.set_status(hc_state, "t1b", "working")
        fhc.set_status(hc_state, "t2b", "blocked")

        for herdr_env in (
            {"HERDR_ENV": "1"},
            {"HERDR_ENV": "1", "HERDR_PANE_ID": CLAUDE, "HERDR_WORKSPACE_ID": "w1"},
        ):
            with self.subTest(herdr_env=herdr_env), self.env(**run.fake_env(), **herdr_env):
                self.terminal._reset_hc_cooldown()
                by_term_name = list(
                    itertools.islice(self.terminal.events(terminal="orc-c1", reconnect=False, timeout=5.0), 1)
                )
                self.assertEqual([(e.ref, e.name, e.status) for e in by_term_name], [("t1b", "orc-c1", "working")])

                by_children_name = list(
                    itertools.islice(self.terminal.events(children_of="orc-c1", reconnect=False, timeout=5.0), 1)
                )
                self.assertEqual(
                    [(e.ref, e.name, e.type, e.status) for e in by_children_name],
                    [("t2b", "orc-c2", "blocked", "blocked")],
                )

                by_name = list(
                    itertools.islice(self.terminal.events(name="orc-c1", reconnect=False, timeout=5.0), 1)
                )
                self.assertEqual([(e.ref, e.name, e.status) for e in by_name], [("t1b", "orc-c1", "working")])

                # Pre-subscribing by `name=` before the hc terminal exists must also route to `hc`.
                fhc.configure_events(
                    hc_state,
                    scripts=[
                        {
                            "events": [
                                {
                                    "jsonrpc": "2.0",
                                    "method": "event",
                                    "params": {
                                        "seq": 99,
                                        "terminal": "t9b",
                                        "type": "created",
                                        "data": {
                                            "address": "t9b",
                                            "name": "orc-future",
                                            "labels": {"orc.project": "gamma"},
                                            "state": "live",
                                        },
                                    },
                                }
                            ]
                        }
                    ],
                )
                by_future_name = list(
                    itertools.islice(self.terminal.events(name="orc-future", reconnect=False, timeout=5.0), 1)
                )
                self.assertEqual([(e.ref, e.name, e.type) for e in by_future_name], [("t9b", "orc-future", "created")])
                fhc.configure_events(hc_state, scripts=[])

                by_status = list(
                    itertools.islice(self.terminal.events(status="working", reconnect=False, timeout=5.0), 1)
                )
                self.assertEqual([(e.ref, e.name, e.status) for e in by_status], [("t1b", "orc-c1", "working")])

                by_hc_project = list(
                    itertools.islice(self.terminal.events(project="gamma", reconnect=False, timeout=5.0), 2)
                )
                self.assertEqual(
                    [(e.ref, e.project, e.status) for e in by_hc_project],
                    [("t1b", "gamma", "working"), ("t2b", "gamma", "blocked")],
                )

                # Pure Herdr world/targets/projects and bare events() remain unsupported.
                self.error("unsupported", self.terminal.events)
                self.error("unsupported", self.terminal.events, terminal="orc-x7")
                self.error("unsupported", self.terminal.events, children_of="orc-x7")
                self.error("unsupported", self.terminal.events, project="alpha")
                self.error("unsupported", self.terminal.events, project="alpha", name="orc-c1")

        # When hc server is down inside Herdr env, name=/status= falls back to unsupported.
        with self.env(**run.fake_env(), HERDR_ENV="1", HERDR_PANE_ID=CLAUDE):
            fhc.set_down(hc_state, True)
            self.terminal._reset_hc_cooldown()
            self.error("unsupported", self.terminal.events, name="orc-c1", timeout=5.0)
            self.error("unsupported", self.terminal.events, status="working", timeout=5.0)


# ---------------------------------------------------------------------------------------- 给看板过渡用的两个


class BoardShapeTest(TerminalCase):
    """`snapshot()`、`machines()` 返回的形态符合看板要求。"""

    def setUp(self):
        super().setUp()
        # 三种要补、要丢的 AI：没有 agent 键的（种类从会话里补）、连会话里也没有的（丢掉）、没有名字的（补成空串）。
        s = self.state
        for pane in ("w2:p2", "w2:p3", "w2:p4"):
            fh.add_pane(s, pane, tab="w2:t1", cwd=BETA)
        fh.add_agent(s, "w2:p2", name="orc-m3", kind="agy", has_agent_key=False)
        fh.add_agent(s, "w2:p3", name="orc-m4", kind="agy", has_agent_key=False, session_kind=False)
        fh.add_agent(s, "w2:p4", name=None, kind="claude")

    def test_snapshot_is_the_one_the_board_reads_today(self):
        snapshot = self.terminal.snapshot()
        agents = {entry["pane_id"]: entry for entry in snapshot["agents"]}
        self.assertEqual(sorted(agents), [CLAUDE, CODEX, "w2:p2", "w2:p4"])
        self.assertEqual((agents["w2:p2"]["agent"], agents["w2:p4"]["name"]), ("agy", ""))
        self.assertEqual(sorted(entry["pane_id"] for entry in snapshot["panes"]),
                         [CLAUDE, SHELL, CODEX, "w2:p2", "w2:p3", "w2:p4"])
        self.assertEqual(sorted(entry["label"] for entry in snapshot["workspaces"]), ["alpha", "beta"])

    def test_snapshot_of_a_machine_is_the_remote_one_the_board_reads_today(self):
        snapshot = self.terminal.snapshot(machine="m1")
        self.assertEqual([entry["pane_id"] for entry in snapshot["panes"]], ["w1:p2"])
        self.assertEqual([entry["label"] for entry in snapshot["workspaces"]], ["gamma"])

    def test_machines_is_the_list_the_board_reads_today(self):
        machines = self.terminal.machines()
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

    def test_place_backend_defaults_and_explicit_field(self):
        t = self.terminal
        self.assertIsNone(t.Place().backend)
        hc_place = t.Place(project="demo-app", create=True, backend="hc")
        self.assertEqual((hc_place.project, hc_place.create, hc_place.backend), ("demo-app", True, "hc"))

    def test_a_term_ref_is_a_plain_string(self):
        self.assertIs(self.terminal.TermRef, str)


# ---------------------------------------------------------------------------------------- 源码上的规矩


class SourceRulesTest(ModuleCase):
    """验收里两条 grep 的同一个意思，对着这张单的两个模块的源码查。"""

    def setUp(self):
        super().setUp()
        self.sources = {
            module.__name__: Path(module.__file__).read_text(encoding="utf-8")
            for module in (self.terminal, self.backend, self.hc_backend)
        }

    def test_only_run_in_the_herdr_module_names_the_process_library(self):
        # grep 那个词：terminal.py 里没有，_herdr.py 与 _hc.py 里只命中 _run 的函数体。
        outside = []
        for mod_name in ("orc.base._herdr", "orc.base._hc"):
            source = self.sources[mod_name]
            spans = [
                (node.lineno, node.end_lineno)
                for node in ast.parse(source).body
                if isinstance(node, ast.FunctionDef) and node.name == "_run"
            ]
            self.assertEqual(len(spans), 1, f"{mod_name} 顶层要有、且只有一个 _run")
            first, last = spans[0]
            outside += [
                f"{mod_name}:{number}: {line.strip()}"
                for number, line in enumerate(source.splitlines(), start=1)
                if PROCESS_LIBRARY in line and not first <= number <= last
            ]
        outside += [
            f"terminal.py:{number}: {line.strip()}"
            for number, line in enumerate(self.sources["orc.base.terminal"].splitlines(), start=1)
            if PROCESS_LIBRARY in line
        ]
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


class HcAndDualWorldTest(ModuleCase):
    """hc 观测底座、双世界合流、只读退避、跨世界对齐与隔离测试（#243）。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        super().setUp()
        self.tmp = Path(tempfile.mkdtemp(prefix="base-hc-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.proj_a = self.tmp / "alpha"
        self.proj_b = self.tmp / "beta"
        self.proj_a.mkdir()
        self.proj_b.mkdir()
        self.config_dir = self.tmp / "claude-cfg"
        (self.config_dir / "sessions").mkdir(parents=True)

        self.herdr = fh.new_world(self.tmp / "herdr" / "state.json")
        fh.install_fake_herdr(self.herdr)
        fh.add_workspace(self.herdr, "w1", label="alpha", cwd=self.proj_a)
        fh.add_workspace(self.herdr, "w2", label="alpha", cwd=self.proj_a)
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="work")
        fh.add_tab(self.herdr, "w2:t1", ws="w2", label="other")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=self.proj_a, screen="herdr w1\n")
        fh.add_pane(self.herdr, "w2:p1", tab="w2:t1", cwd=self.proj_a, screen="herdr w2\n")
        fh.add_agent(self.herdr, "w1:p1", name="orc-h1", kind="claude", status="working")
        fh.add_agent(self.herdr, "w2:p1", name="orc-h2", kind="codex", status="idle")

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1b",
            name="orc-c1",
            template="claude",
            status="idle",
            fg_name="claude",
            fg_argv=["claude", "--resume"],
            fg_pid=4194401,
            pid=4194400,
            argv=["zsh"],
            labels={"orc.managed": "1", "orc.session_id": "label-Fallback"},
            title="\x1b[1mclaude hc\x1b[0m",
            turn=4,
            screen="hc screen\n",
            history="hist 1\nhist 2\n",
        )
        (self.config_dir / "sessions" / "4194401.json").write_text(
            json.dumps({"pid": 4194401, "sessionId": "file-sess-c1"}),
            encoding="utf-8",
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_b),
            tid="t1v",
            name="orc-c2",
            template="codex",
            status="working",
            argv=["codex"],
            pid=4194402,
            fg_name="codex",
            fg_argv=["codex"],
            fg_pid=4194402,
            turn=2,
            screen="codex one-shot\n",
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1q",
            argv=["zsh"],
            fg_name="zsh",
            fg_argv=["zsh"],
            fg_pid=4194403,
            pid=4194403,
            screen="plain shell\n",
        )
        fhc.add_machine(self.hc, "box1", "box1.example.com", state="connected")
        fhc.add_terminal(
            self.hc,
            "/srv/demo/gamma",
            tid="t9",
            machine="box1",
            name="orc-remote",
            template="claude",
            status="idle",
            screen="remote hc\n",
        )
        fhc.add_machine(self.hc, "box2", "box2.example.com", state="disabled")

        env_patch = mock.patch.dict(
            os.environ,
            {**run.fake_env(), "CLAUDE_CONFIG_DIR": str(self.config_dir)},
        )
        env_patch.start()
        self.addCleanup(env_patch.stop)
        self.terminal._reset_hc_cooldown()
        self.backend.forget_machines()

    @contextlib.contextmanager
    def env(self, **values):
        with mock.patch.dict(os.environ):
            for name, value in values.items():
                if value is None:
                    os.environ.pop(name, None)
                else:
                    os.environ[name] = value
            yield

    def test_dual_world_snapshot_merge_managed_renumber_and_remote_isolation(self):
        snap = self.terminal.snapshot()
        numbers = [ws["number"] for ws in snap["workspaces"]]
        self.assertEqual(numbers, list(range(1, len(snap["workspaces"]) + 1)))

        panes = {p["pane_id"]: p for p in snap["panes"]}
        agents = {a["pane_id"]: a for a in snap["agents"]}
        self.assertIn("w1:p1", panes)
        self.assertIn("t1b", panes)
        self.assertIn("t1v", panes)
        self.assertIn("t1q", panes)
        # 远端机器的终端不准混进本机快照。
        self.assertNotIn("box1/t9", panes)
        self.assertNotIn("t9", panes)

        # 普通终端不带 agent/agent_session 键；受管标记与会话优先级（会话文件优先于标签）正确。
        self.assertNotIn("agent", panes["t1q"])
        self.assertNotIn("agent_session", panes["t1q"])
        self.assertTrue(panes["t1b"]["managed"])
        self.assertTrue(agents["t1b"]["managed"])
        self.assertEqual(agents["t1b"]["agent_session"]["value"], "file-sess-c1")
        self.assertEqual(agents["t1b"]["terminal_title_stripped"], "claude hc")
        self.assertFalse(panes["t1v"]["managed"])
        self.assertFalse(agents["t1v"]["managed"])
        self.assertEqual(agents["t1v"]["completion_seq"], 2)

        remote_snap = self.terminal.snapshot(machine="box1")
        remote_panes = {p["pane_id"]: p for p in remote_snap["panes"]}
        self.assertIn("t9", remote_panes)
        self.assertNotIn("box1/t9", remote_panes)
        fhc.add_machine(self.hc, "box3", "box3.example.com", state="needs_login")
        fhc.add_machine(self.hc, "box4", "box4.example.com", state="unreachable")
        self.hc_backend.forget_caches()
        machines = {m["label"]: m for m in self.terminal.machines()}
        self.assertEqual(machines["box1"]["enabled"], True)
        self.assertEqual(machines["box2"]["enabled"], False)
        self.assertEqual(machines["box3"]["enabled"], False)
        self.assertEqual(machines["box4"]["enabled"], True)
        self.error("invalid", self.terminal.read, "box3/t1", source="visible")
        self.error("invalid", self.terminal.snapshot, machine="box3")
        self.error("error", self.terminal.snapshot, machine="box4")

    def test_hc_readonly_whitelist_and_cli_fallback(self):
        self.assertTrue(readonly.is_allowed(["hc", "ls", "--json"]))
        self.assertTrue(readonly.is_allowed(["hc", "get", "t1b", "--json"]))
        self.assertTrue(readonly.is_allowed(["hc", "read", "t1b", "--lines", "10"]))
        self.assertTrue(readonly.is_allowed(["hc", "machine", "ls", "--json"]))
        self.assertTrue(readonly.is_allowed(["hc", "server", "status", "--json"]))
        for blocked in (
            ["hc", "connect"],
            ["hc", "run", "claude"],
            ["hc", "send", "t1b", "hi"],
            ["hc", "keys", "t1b", "enter"],
            ["hc", "kill", "t1b"],
            ["hc", "rm", "t1b"],
            ["hc", "label", "t1b", "k=v"],
            ["hc", "machine", "add", "m", "host"],
            ["hc", "machine", "rm", "m"],
            ["hc", "machine", "update", "m"],
            ["hc", "machine", "rename", "m", "n"],
        ):
            with self.subTest(cmd=blocked):
                self.assertFalse(readonly.is_allowed(blocked))

        with mock.patch.object(readonly, "ENABLED", True), \
             mock.patch("orc.base._hc._rpc_call", side_effect=AssertionError("readonly must not use hc connect")):
            snap = self.terminal.snapshot()
        panes = {p["pane_id"]: p for p in snap["panes"]}
        agents = {a["pane_id"]: a for a in snap["agents"]}
        self.assertIn("t1b", panes)
        self.assertTrue(panes["t1b"]["managed"])
        self.assertTrue(agents["t1b"]["managed"])
        self.assertFalse(agents["t1v"]["managed"])

        ro_connect = run.run([sys.executable, "-I", str(REPO / "readonly.py"), "hc", "connect"], cwd=self.tmp)
        self.assertNotEqual(ro_connect.code, 0)
        ro_ls = run.run([sys.executable, "-I", str(REPO / "readonly.py"), "hc", "ls", "--json"], cwd=self.tmp)
        self.assertEqual(ro_ls.code, 0, ro_ls.err)

    def test_hc_read_sources_lines_and_processes_non_shell(self):
        self.assertEqual(self.terminal.read("t1b", source="visible"), "hc screen\n")
        self.assertEqual(self.terminal.read("t1b", source="recent"), "hist 1\nhist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("t1b", source="recent", lines=1), "hist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("t1b", source="recent-unwrapped"), "hist 1\nhist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("t1b", source="recent-unwrapped", lines=2), "hist 1\nhist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("t1b", source="detection"), "hist 1\nhist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("orc-c1", source="detection", lines=1), "hist 2\nhc screen\n")
        self.assertEqual(self.terminal.read("box1/t9", source="visible"), "remote hc\n")

        # visible 固定传 --lines 0 再切片（不带入历史行），lines=0 返回空串，fmt="ansi" 报 unsupported。
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1s",
            screen="line 1\nline 2\nline 3\n",
            history="hist 0\n",
        )
        self.assertEqual(self.terminal.read("t1s", source="visible"), "line 1\nline 2\nline 3\n")
        self.assertEqual(self.terminal.read("t1s", source="visible", lines=99), "line 1\nline 2\nline 3\n")
        self.assertEqual(self.terminal.read("t1s", source="visible", lines=1), "line 3\n")
        self.assertEqual(self.terminal.read("t1s", source="visible", lines=0), "")
        self.error("unsupported", self.terminal.read, "t1s", source="visible", fmt="ansi")
        self.error("unsupported", self.terminal.read, "orc-c1", source="visible", fmt="ansi")

        shell_proc = self.terminal.processes("t1b")
        self.assertEqual(shell_proc.shell_pid, 4194400)
        self.assertEqual([p.name for p in shell_proc.foreground], ["claude"])

        oneshot_proc = self.terminal.processes("t1v")
        self.assertIsNone(oneshot_proc.shell_pid)
        self.assertEqual([(p.pid, p.name) for p in oneshot_proc.foreground], [(4194402, "codex")])

        # 经 shell exec 包一层的一步启动：t.pid == fg.pid 且前台非 shell → shell_pid=None；
        # 根进程非 shell 但 foreground 缺失 → shell_pid=t.pid、foreground=()；前台是 dash → shell_pid=t.pid。
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1w",
            argv=["bash", "-lc", "exec claude"],
            pid=4194410,
            fg_name="claude",
            fg_argv=["claude"],
            fg_pid=4194410,
        )
        wrapped_proc = self.terminal.processes("t1w")
        self.assertIsNone(wrapped_proc.shell_pid)
        self.assertEqual([(p.pid, p.name) for p in wrapped_proc.foreground], [(4194410, "claude")])

        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1n",
            argv=["claude"],
            pid=4194411,
            foreground_none=True,
        )
        no_fg_proc = self.terminal.processes("t1n")
        self.assertEqual(no_fg_proc.shell_pid, 4194411)
        self.assertEqual(no_fg_proc.foreground, ())

        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t1d",
            argv=["dash"],
            pid=4194412,
            fg_name="dash",
            fg_argv=["dash"],
            fg_pid=4194412,
        )
        dash_proc = self.terminal.processes("t1d")
        self.assertEqual(dash_proc.shell_pid, 4194412)

        # t1b/t1v/t1q 在按 AI 名匹配之前先被认作 hc 地址；关闭先 kill 再 rm；focus 报 unsupported。
        self.assertEqual(self.terminal.get("t1b").ref, "t1b")
        self.error("unsupported", self.terminal.focus, "t1b")
        self.assertTrue(self.terminal.close("t1v"))
        self.assertEqual([r["address"] for r in fhc.killed(self.hc)], ["t1v"])
        self.assertEqual([r["address"] for r in fhc.removed(self.hc)], ["t1v"])
        self.assertIsNone(self.terminal.get("t1v"))

    def test_env_priority_dual_failure_priority_health_and_cross_world_here(self):
        alpha_ws = self.hc_backend._workspace_id_for_name("alpha")
        with self.env(HC_TERMINAL_ID="t1b", HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1", ORC_PROJECT=None):
            self.assertEqual(self.terminal.current_ref(), "t1b")
            self.assertEqual(self.terminal.current_place(), alpha_ws)
            self.assertEqual(self.terminal.place_name(alpha_ws), "alpha")
            self.assertEqual(self.terminal.current().ref, "t1b")

            # 同形态只认精确 workspace_id，不同形态按项目名对齐：hc 的 alpha 应看到 w1 与 w2、以及 t1b/t1q，看不到 beta 的 t1v。
            here_refs = {t.ref for t in self.terminal.list_terms(here=True)}
            self.assertEqual(here_refs, {"w1:p1", "w2:p1", "t1b", "t1q"})

        with self.env(HC_TERMINAL_ID="t1b", ORC_PROJECT="beta"):
            beta_ws = self.hc_backend._workspace_id_for_name("beta")
            self.assertEqual(self.terminal.current_place(), beta_ws)

        with self.env(HC_TERMINAL_ID=None, HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1"):
            # herdr 的 w1 应只看到自己的 w1:p1 与对齐过来的 hc 同名项目 t1b/t1q，绝看不到同形态的 w2:p1！
            here_refs = {t.ref for t in self.terminal.list_terms(here=True)}
            self.assertEqual(here_refs, {"w1:p1", "t1b", "t1q"})

        # 双后端同时失败：无 HC_TERMINAL_ID 且非 t... 目标时 herdr 错误优先；设 HC_TERMINAL_ID 时 hc 优先。
        fh.set_down(self.herdr, True)
        fhc.set_down(self.hc, True)
        fhc.add_failure(self.hc, command="--version", stdout="hc 0.1.23\n", exit=0)
        with self.env(HC_TERMINAL_ID=None):
            self.assertEqual(self.terminal.health(), self.terminal.Health("0.9.5", False, "not_running"))
            err = self.error("not_running", self.terminal.snapshot)
            self.assertIn("herdr", str(err).lower())
        with self.env(HC_TERMINAL_ID="t1b"):
            self.assertEqual(self.terminal.health(), self.terminal.Health("0.1.23", False, "not_running"))
            err = self.error("not_running", self.terminal.snapshot)
            self.assertIn("hc", str(err).lower())
        fhc.set_down(self.hc, False)
        self.assertEqual(self.terminal.health(), self.terminal.Health("0.1.23", True, ""))

    def test_cooldown_backoff_zero_subprocess_skip_and_isolation_strips_hc_env(self):
        # 1. which('hc') is None 时零子进程跳过。
        real_which = shutil.which
        with mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "hc" else real_which(cmd, *a, **kw)), \
             mock.patch.object(self.hc_backend, "_run", side_effect=AssertionError("must not spawn hc when absent")):
            snap = self.terminal.snapshot()
            self.assertEqual({p["pane_id"] for p in snap["panes"]}, {"w1:p1", "w2:p1"})

        # 2. 探测未运行进入 60s 退避；显式 t1b 绕过退避并恢复。
        self.terminal._reset_hc_cooldown()
        fhc.set_down(self.hc, True)
        hc_calls = 0
        orig_hc_run = self.hc_backend._run

        def counted_run(*args, **kwargs):
            nonlocal hc_calls
            hc_calls += 1
            return orig_hc_run(*args, **kwargs)

        with mock.patch.object(self.hc_backend, "_run", side_effect=counted_run):
            self.terminal.snapshot()
            first_calls = hc_calls
            self.assertGreater(first_calls, 0)
            self.terminal.snapshot()
            self.assertEqual(hc_calls, first_calls, "退避窗口内后台 snapshot 不得再调 hc")

            fhc.set_down(self.hc, False)
            self.assertIsNotNone(self.terminal.get("t1b"))
            self.assertGreater(hc_calls, first_calls)
            snap_after = self.terminal.snapshot()
            self.assertIn("t1b", {p["pane_id"] for p in snap_after["panes"]})

        # 3. _isolation.isolate_runtime 清理 HC_* 环境变量。
        from tests import _isolation

        with self.env(HC_TERMINAL_ID="t99", HC_SESSION="other"):
            _isolation.isolate_runtime()
            self.assertNotIn("HC_TERMINAL_ID", os.environ)
            self.assertNotIn("HC_SESSION", os.environ)

    def test_herdr_timeout_or_error_raises_even_when_hc_is_healthy_and_empty(self):
        empty_hc = self.tmp / "hc-empty" / "state.json"
        fhc.init_state(empty_hc)
        with self.env(ORCBOARD_FAKE_HC_STATE=str(empty_hc)):
            with mock.patch.object(
                self.backend,
                "_run",
                side_effect=self.terminal.TerminalError("herdr api snapshot: timed out after 10s", kind="timeout"),
            ):
                self.error("timeout", self.terminal.snapshot)
                self.error("timeout", self.terminal.machines)

            fh.add_failure(self.herdr, command="api snapshot", exit=1, stderr="boom\n", times=1)
            self.error("error", self.terminal.snapshot)

            # 只有 not_running/missing 时才退回 hc 侧。
            fh.set_down(self.herdr, True)
            snap = self.terminal.snapshot()
            self.assertEqual(snap["panes"], [])
            fh.set_down(self.herdr, False)

        # hc 超时而 herdr 正常时也不静默吞掉超时。
        with mock.patch.object(
            self.hc_backend,
            "_run",
            side_effect=self.terminal.TerminalError("hc connect: timed out after 10s", kind="timeout"),
        ):
            self.error("timeout", self.terminal.snapshot)

    def test_hc_error_mapping_kind_priority_where_project_tab_prefix_and_readonly_health(self):
        # 1. 错误映射：unavailable -> not_running, timeout -> timeout, invalid_params -> invalid,
        # blocked / status_mismatch -> error + 保留 code + 中文提示。
        for hc_kind, expected_kind, expected_sub in (
            ("unavailable", "not_running", None),
            ("timeout", "timeout", None),
            ("invalid_params", "invalid", None),
            ("blocked", "error", "阻塞"),
            ("status_mismatch", "error", "状态"),
        ):
            with self.subTest(cli_kind=hc_kind):
                fhc.add_failure(self.hc, command="get", who="t1b", kind=hc_kind, times=1)
                err = self.error(expected_kind, self.terminal.get, "t1b")
                self.assertEqual(err.code, hc_kind)
                if expected_sub is not None:
                    self.assertIn(expected_sub, str(err))
            with self.subTest(rpc_kind=hc_kind):
                fhc.add_failure(self.hc, command="rpc:terminal.list", kind=hc_kind, times=1)
                err = self.error(expected_kind, self.hc_backend.snapshot)
                self.assertEqual(err.code, hc_kind)
                if expected_sub is not None:
                    self.assertIn(expected_sub, str(err))

        # 2. 种类判断（status.app > labels["orc.kind"] > 已知代理白名单，不误判 sh/env）、
        # where 首段项目归并、以及不同项目同名 herdr.tab 不互并。
        proj_c = self.tmp / "gamma"
        proj_c.mkdir()
        fhc.add_terminal(
            self.hc,
            str(proj_c),
            tid="t2a",
            name="orc-app-win",
            status={"state": "working", "app": "codex"},
            labels={"orc.kind": "claude", "where": "projx/impl/243", "herdr.tab": "impl"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_b),
            tid="t2b",
            name="orc-agy-one",
            status={"state": "idle", "app": "antigravity"},
            labels={"orc.project": "projy", "herdr.tab": "impl"},
        )
        fhc.add_terminal(
            self.hc,
            str(self.proj_b),
            tid="t2c",
            name="orc-agy-two",
            labels={"orc.project": "projy", "orc.kind": "agy-swap", "herdr.tab": "impl"},
        )
        fhc.add_terminal(
            self.hc,
            str(proj_c),
            tid="t2s",
            argv=["/usr/bin/env", "sh"],
            fg_name="sh",
            fg_argv=["sh"],
            labels={"where": "projx/other"},
        )
        snap = self.hc_backend.snapshot()
        panes = {p["pane_id"]: p for p in snap["panes"]}
        ws_by_id = {w["workspace_id"]: w for w in snap["workspaces"]}
        tabs = snap["tabs"]
        self.assertEqual(panes["t2a"]["agent"], "codex")
        self.assertEqual(ws_by_id[panes["t2a"]["workspace_id"]]["label"], "projx")
        self.assertEqual(panes["t2b"]["agent"], "agy")
        self.assertEqual(panes["t2c"]["agent"], "agy")
        self.assertNotIn("agent", panes["t2s"])

        impl_tabs = [t for t in tabs if t["label"] == "impl"]
        self.assertEqual(len(impl_tabs), 2)
        self.assertEqual(
            {ws_by_id[t["workspace_id"]]["label"]: t["pane_count"] for t in impl_tabs},
            {"projx": 1, "projy": 2},
        )
        self.assertEqual(self.terminal.get("t2a").group, panes["t2a"]["tab_id"])

        # 3. 只装 hc 且只读开启时，health() 保留 detail="readonly"。
        real_which = shutil.which
        with mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "herdr" else real_which(cmd, *a, **kw)), \
             mock.patch.object(readonly, "ENABLED", True):
            self.assertEqual(self.terminal.health(), self.terminal.Health(None, False, "readonly"))

    def test_finished_hc_terminal_is_hidden_by_get_and_cleaned_by_close(self):
        def close_and_verify(target: str, tid: str) -> None:
            hc_calls = []
            orig_run = self.hc_backend._run

            def spy_run(*args, **kwargs):
                hc_calls.append(args)
                return orig_run(*args, **kwargs)

            with mock.patch.object(self.hc_backend, "_run", side_effect=spy_run):
                self.assertIs(self.terminal.close(target), True)
            self.assertIn(("kill", tid, "--json"), hc_calls)
            self.assertIn(("rm", tid, "--json"), hc_calls)
            self.assertIn(tid, [r["address"] for r in fhc.removed(self.hc)])
            self.assertNotIn(tid, fhc.load(self.hc)["machines"][""]["terminals"])
            self.assertIs(self.terminal.close(target), False)

        # 1. prefer_hc=True（处于 hc 终端内）：启动并结束成 state == "finished" 后，
        #    terminal.get(name) 与 terminal.get(tid) 均返回 None；terminal.close(name) 仍返回 True 且调用 kill + rm。
        with self.env(HC_TERMINAL_ID="t1b"):
            launched = self.terminal.launch(
                self.terminal.LaunchSpec(
                    name="orc-fin1",
                    place=self.terminal.Place(project="alpha"),
                    cwd=self.proj_a,
                    argv=["sleep", "1"],
                )
            )
            fhc.finish_terminal(self.hc, launched.ref, exit_code=0, reason="exited")
            self.assertIsNone(self.terminal.get("orc-fin1"))
            self.assertIsNone(self.terminal.get(launched.ref))
            close_and_verify("orc-fin1", launched.ref)

        # 2. not _prefer_hc()（处于 Herdr 环境且无 HC_TERMINAL_ID，herdr 仍在运行）：
        #    对 finished 的 hc 终端，get 返回 None，close(name) 仍兜底到 hc 清理并返回 True。
        with self.env(HC_TERMINAL_ID="t1b"):
            launched2 = self.terminal.launch(
                self.terminal.LaunchSpec(
                    name="orc-fin2",
                    place=self.terminal.Place(project="alpha"),
                    cwd=self.proj_a,
                    argv=["sleep", "1"],
                )
            )
        fhc.finish_terminal(self.hc, launched2.ref, exit_code=1, reason="exited")
        with self.env(HC_TERMINAL_ID=None, HERDR_ENV="1", HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1"):
            self.assertIsNone(self.terminal.get("orc-fin2"))
            self.assertIsNone(self.terminal.get(launched2.ref))
            close_and_verify("orc-fin2", launched2.ref)
            self.assertEqual(fh.closed(self.herdr), [])

        # 3. not _prefer_hc() 时按 tid 关闭 finished 的 hc 终端也应正常清理并返回 True。
        with self.env(HC_TERMINAL_ID="t1b"):
            launched3 = self.terminal.launch(
                self.terminal.LaunchSpec(
                    name="orc-fin3",
                    place=self.terminal.Place(project="alpha"),
                    cwd=self.proj_a,
                    argv=["sleep", "1"],
                )
            )
        fhc.finish_terminal(self.hc, launched3.ref, exit_code=0, reason="exited")
        with self.env(HC_TERMINAL_ID=None, HERDR_ENV="1", HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1"):
            close_and_verify(launched3.ref, launched3.ref)

    def test_finished_hc_terminal_read_processes_get_close_across_herdr_states(self):
        def launch_and_finish(name: str) -> str:
            with self.env(HC_TERMINAL_ID="t1b"):
                launched = self.terminal.launch(
                    self.terminal.LaunchSpec(
                        name=name,
                        place=self.terminal.Place(project="alpha"),
                        cwd=self.proj_a,
                        argv=["sleep", "1"],
                    )
                )
            fhc.set_screen(self.hc, launched.ref, "fin screen\n", history="fin hist\n")
            fhc.finish_terminal(self.hc, launched.ref, exit_code=0, reason="exited")
            return launched.ref

        def verify_finished(name: str, tid: str, *, check_second_close: bool) -> None:
            hc_calls = []
            orig_run = self.hc_backend._run

            def spy_run(*args, **kwargs):
                hc_calls.append(args)
                return orig_run(*args, **kwargs)

            self.assertIsNone(self.terminal.get(tid))
            self.assertIsNone(self.terminal.get(name))
            self.assertEqual(self.terminal.read(name, source="recent"), "fin hist\nfin screen\n")
            self.assertEqual(self.terminal.read(name, source="visible"), "fin screen\n")
            self.assertEqual(
                self.terminal.processes(name),
                self.terminal.ProcInfo(shell_pid=None, foreground=()),
            )
            with mock.patch.object(self.hc_backend, "_run", side_effect=spy_run):
                self.assertIs(self.terminal.close(name), True)
            self.assertIn(("kill", tid, "--json"), hc_calls)
            self.assertIn(("rm", tid, "--json"), hc_calls)
            self.assertIn(tid, [r["address"] for r in fhc.removed(self.hc)])
            self.assertNotIn(tid, fhc.load(self.hc)["machines"][""]["terminals"])
            if check_second_close:
                self.assertIs(self.terminal.close(name), False)

        # 1. herdr 在运行（含无 HC_TERMINAL_ID 的看板/Herdr 场景，及有 HC_TERMINAL_ID 场景）：
        #    按名字读已结束 hc 终端的 read/processes/close 均正常工作，且不存在的名字仍走 herdr 报 gone。
        for idx, env_cfg in enumerate(
            (
                {"HC_TERMINAL_ID": None, "HERDR_ENV": None, "HERDR_PANE_ID": None, "HERDR_WORKSPACE_ID": None},
                {"HC_TERMINAL_ID": None, "HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"},
                {"HC_TERMINAL_ID": "t1b", "HERDR_ENV": None, "HERDR_PANE_ID": None, "HERDR_WORKSPACE_ID": None},
            )
        ):
            name = f"orc-frun{idx}"
            tid = launch_and_finish(name)
            with self.subTest(mode="herdr_running", env_cfg=env_cfg), self.env(**env_cfg):
                verify_finished(name, tid, check_second_close=True)
        with self.env(HC_TERMINAL_ID=None, HERDR_ENV="1", HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1"):
            self.error("gone", self.terminal.read, "orc-nobody", source="recent")
            self.error("gone", self.terminal.processes, "orc-nobody")

        # 2. herdr 不存在（PATH 中完全无 herdr，及 bad-interpreter 无法启动）两种情形，各测有/无 HC_TERMINAL_ID。
        hc_bin = shutil.which("hc")
        self.assertIsNotNone(hc_bin)
        hc_only_dir = self.tmp / "hc-only-bin"
        hc_only_dir.mkdir()
        hc_wrapper = hc_only_dir / "hc"
        hc_wrapper.write_text(f"#!/bin/sh\nexec {hc_bin} \"$@\"\n", encoding="utf-8")
        hc_wrapper.chmod(0o755)

        bad_herdr_dir = self.tmp / "bad-herdr"
        bad_herdr_dir.mkdir()
        bad_herdr = bad_herdr_dir / "herdr"
        bad_herdr.write_text("#!/nonexistent/interpreter\n", encoding="utf-8")
        bad_herdr.chmod(0o755)

        sys_tail = os.pathsep.join(
            [str(Path(sys.executable).parent), "/usr/local/bin", "/usr/bin", "/bin"]
        )
        no_herdr_path = f"{hc_only_dir}{os.pathsep}{sys_tail}"
        bad_herdr_path = f"{bad_herdr_dir}{os.pathsep}{hc_only_dir}{os.pathsep}{sys_tail}"

        env_cases = (
            ("with_hc_env", {"HC_TERMINAL_ID": "t1b", "HERDR_ENV": None, "HERDR_PANE_ID": None, "HERDR_WORKSPACE_ID": None}, True),
            ("without_hc_env", {"HC_TERMINAL_ID": None, "HERDR_ENV": None, "HERDR_PANE_ID": None, "HERDR_WORKSPACE_ID": None}, True),
            ("herdr_env_stale", {"HC_TERMINAL_ID": None, "HERDR_ENV": "1", "HERDR_PANE_ID": "w1:p1", "HERDR_WORKSPACE_ID": "w1"}, False),
        )

        for label, env_cfg, check_second in env_cases:
            name_none = f"orc-fn-{label}"
            tid_none = launch_and_finish(name_none)
            with self.subTest(mode="herdr_absent", case=label), \
                 self.env(PATH=no_herdr_path, **env_cfg):
                self.terminal._reset_hc_cooldown()
                verify_finished(name_none, tid_none, check_second_close=check_second)
                if check_second:
                    self.assertIsNone(self.terminal.get("orc-nobody"))

            name_bad = f"orc-fb-{label}"
            tid_bad = launch_and_finish(name_bad)
            with self.subTest(mode="herdr_bad_bin", case=label), \
                 self.env(PATH=bad_herdr_path, **env_cfg):
                self.terminal._reset_hc_cooldown()
                verify_finished(name_bad, tid_bad, check_second_close=check_second)
                if check_second:
                    self.assertIsNone(self.terminal.get("orc-nobody"))

        # 3. herdr 服务未运行（not_running），各测有/无 HC_TERMINAL_ID。
        fh.set_down(self.herdr, True)
        try:
            for label, env_cfg, check_second in env_cases:
                name_down = f"orc-fd-{label}"
                tid_down = launch_and_finish(name_down)
                with self.subTest(mode="herdr_not_running", case=label), self.env(**env_cfg):
                    self.terminal._reset_hc_cooldown()
                    verify_finished(name_down, tid_down, check_second_close=check_second)
                    if check_second:
                        self.assertIsNone(self.terminal.get("orc-nobody"))
        finally:
            fh.set_down(self.herdr, False)

    def test_remote_hc_name_read_processes_and_close_keep_machine_prefix(self):
        fhc.add_terminal(
            self.hc,
            str(self.proj_a),
            tid="t7a",
            name="hc-local",
            template="claude",
            status="idle",
            argv=["zsh"],
            pid=4194420,
            fg_name="claude",
            fg_argv=["claude"],
            fg_pid=4194421,
            fg_cwd=str(self.proj_a),
            screen="local t7a screen\n",
            history="local t7a hist\n",
        )
        fhc.add_machine(self.hc, "box", "box.example.com", state="connected")
        fhc.add_terminal(
            self.hc,
            "/srv/demo/remote-box",
            tid="t7a",
            machine="box",
            name="hc-far",
            template="codex",
            status="working",
            argv=["zsh"],
            pid=4194430,
            fg_name="codex",
            fg_argv=["codex"],
            fg_pid=4194431,
            fg_cwd="/srv/demo/remote-box",
            screen="remote box t7a screen\n",
            history="remote box t7a hist\n",
        )
        self.hc_backend.forget_caches()

        hc_bin = shutil.which("hc")
        self.assertIsNotNone(hc_bin)
        hc_only_dir = self.tmp / "hc-only-remote-bin"
        hc_only_dir.mkdir()
        hc_wrapper = hc_only_dir / "hc"
        hc_wrapper.write_text(f'#!/bin/sh\nexec "{hc_bin}" "$@"\n', encoding="utf-8")
        hc_wrapper.chmod(0o755)

        expected_remote_proc = self.terminal.ProcInfo(
            shell_pid=4194430,
            foreground=(
                self.terminal.Proc(
                    pid=4194431,
                    name="codex",
                    argv=("codex",),
                    cwd="/srv/demo/remote-box",
                ),
            ),
        )
        env_cases = (
            (
                "with_hc_env",
                {"HC_TERMINAL_ID": "t1b"},
            ),
            (
                "herdr_absent_no_hc_env",
                {
                    "PATH": str(hc_only_dir),
                    "HC_TERMINAL_ID": None,
                    "HERDR_ENV": None,
                    "HERDR_PANE_ID": None,
                    "HERDR_WORKSPACE_ID": None,
                },
            ),
        )

        for mode, env_cfg in env_cases:
            with self.env(**env_cfg):
                self.terminal._reset_hc_cooldown()
                with self.subTest(mode=mode, op="read"):
                    self.assertEqual(
                        self.terminal.read("box/hc-far", source="visible"),
                        "remote box t7a screen\n",
                    )
                    self.assertEqual(
                        self.terminal.read("box/hc-far", source="recent"),
                        "remote box t7a hist\nremote box t7a screen\n",
                    )
                with self.subTest(mode=mode, op="processes"):
                    self.assertEqual(self.terminal.processes("box/hc-far"), expected_remote_proc)
                with self.subTest(mode=mode, op="close"):
                    self.error("invalid", self.terminal.close, "box/hc-far")
                    self.assertIn("t7a", fhc.load(self.hc)["machines"][""]["terminals"])
                    self.assertIn("t7a", fhc.load(self.hc)["machines"]["box"]["terminals"])
                    self.assertEqual(self.terminal.read("t7a", source="visible"), "local t7a screen\n")
                    self.assertEqual(self.terminal.read("box/t7a", source="visible"), "remote box t7a screen\n")
                    self.assertEqual(fhc.killed(self.hc), [])
                    self.assertEqual(fhc.removed(self.hc), [])

    def test_hc_where_and_project_label_strip_keeps_lead_and_worker_in_same_workspace(self):
        self.assertEqual(self.hc_backend._project_for_term({"labels": {"where": "demo-app / 1"}}), "demo-app")
        self.assertEqual(self.hc_backend._project_for_term({"labels": {"orc.project": " demo-app "}}), "demo-app")
        self.assertEqual(
            self.hc_backend._resolve_event_term_meta("t1", {"labels": {"orc.project": " demo-app "}}, {})[1],
            "demo-app",
        )
        self.assertEqual(
            self.hc_backend._resolve_event_term_meta("t1", {"project": " demo-app "}, {})[1],
            "demo-app",
        )
        self.assertEqual(
            self.hc_backend._resolve_event_term_meta("t1", {"labels": {"where": "demo-app / 1"}}, {})[1],
            "demo-app",
        )
        self.assertEqual(
            self.hc_backend._resolve_event_term_meta(
                "t1",
                {"labels": {"orc.project": "   "}, "project": "   "},
                {"t1": {"project": "cached-app"}},
            )[1],
            "cached-app",
        )

        lead_dir = self.tmp / "demo-lead-dir"
        worker_dir = self.tmp / "demo-worker-dir"
        lead_dir.mkdir()
        worker_dir.mkdir()
        fh.add_workspace(self.herdr, "w3", label="demo-app", cwd=lead_dir)
        fh.add_tab(self.herdr, "w3:t1", ws="w3", label="herdr-tab")
        fh.add_pane(self.herdr, "w3:p1", tab="w3:t1", cwd=lead_dir)

        fhc.add_terminal(
            self.hc,
            str(lead_dir),
            tid="t3a",
            name="lead-demo-app",
            template="claude",
            status="idle",
            labels={"where": "demo-app / 1", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc,
            str(worker_dir),
            tid="t3b",
            name="orc-w1",
            template="codex",
            status="working",
            labels={"orc.project": "demo-app", "orc.kind": "codex"},
        )

        expected_ws = self.hc_backend._workspace_id_for_name("demo-app")
        self.assertEqual(self.hc_backend.place_name(expected_ws), "demo-app")
        with self.env(HC_TERMINAL_ID="t3a", ORC_PROJECT=None):
            self.assertEqual(self.terminal.current_place(), expected_ws)
            here_terms = self.terminal.list_terms(here=True)
            self.assertEqual({t.ref for t in here_terms}, {"w3:p1", "t3a", "t3b"})
            hc_only_here = self.terminal.list_terms(here=True, backend="hc")
            self.assertEqual({t.ref for t in hc_only_here}, {"t3a", "t3b"})
            self.assertEqual({t.project for t in hc_only_here}, {"demo-app"})
        self.assertEqual(
            self.terminal.backend(self.terminal.Place(project="demo-app", backend="hc")),
            "hc",
        )

    def test_hc_only_where_strip_makes_backend_return_hc_without_explicit_backend(self):
        lead_dir = self.tmp / "solo-lead-dir"
        worker_dir = self.tmp / "solo-worker-dir"
        lead_dir.mkdir()
        worker_dir.mkdir()
        fhc.add_terminal(
            self.hc,
            str(lead_dir),
            tid="t4a",
            name="lead-solo",
            template="claude",
            status="idle",
            labels={"where": "solo-app / 1", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc,
            str(worker_dir),
            tid="t4b",
            name="orc-s1",
            template="codex",
            status="working",
            labels={"orc.project": "solo-app", "orc.kind": "codex"},
        )
        with self.env(HC_TERMINAL_ID="t4a", ORC_PROJECT=None):
            here_terms = self.terminal.list_terms(here=True)
            self.assertEqual({t.ref for t in here_terms}, {"t4a", "t4b"})
        self.assertEqual(self.terminal.backend(self.terminal.Place(project="solo-app")), "hc")

    def test_list_terms_and_place_name_with_explicit_backend_isolate_worlds(self):
        alpha_ws = self.hc_backend._workspace_id_for_name("alpha")
        self.assertEqual({t.ref for t in self.terminal.list_terms(project="alpha", backend="hc")}, {"t1b", "t1q"})
        self.assertEqual({t.ref for t in self.terminal.list_terms(project="alpha", backend="herdr")}, {"w1:p1", "w2:p1"})

        with self.env(HC_TERMINAL_ID="t1b", HERDR_PANE_ID="w1:p1", HERDR_WORKSPACE_ID="w1", ORC_PROJECT=None):
            self.assertEqual({t.ref for t in self.terminal.list_terms(here=True, backend="hc")}, {"t1b", "t1q"})
            self.assertEqual({t.ref for t in self.terminal.list_terms(here=True, backend="herdr")}, {"w1:p1"})
            self.assertEqual({t.ref for t in self.terminal.list_terms(here=True)}, {"w1:p1", "w2:p1", "t1b", "t1q"})

        with self.env(HC_TERMINAL_ID=None, HERDR_WORKSPACE_ID="w1"):
            self.error("invalid", self.terminal.list_terms, here=True, backend="hc")
        with self.env(HC_TERMINAL_ID="t1b", HERDR_WORKSPACE_ID=None):
            self.error("invalid", self.terminal.list_terms, here=True, backend="herdr")

        self.assertEqual(self.terminal.place_name(alpha_ws, backend="hc"), "alpha")
        self.assertIsNone(self.terminal.place_name("alpha", backend="hc"))
        self.assertIsNone(self.terminal.place_name("w1", backend="hc"))
        self.assertEqual(self.terminal.place_name("w1", backend="herdr"), "alpha")
        self.assertIsNone(self.terminal.place_name(alpha_ws, backend="herdr"))
        self.assertIsNone(self.terminal.place_name("alpha", backend="herdr"))

        for bad_backend in ("tmux", "", 123):
            self.error("invalid", self.terminal.list_terms, backend=bad_backend)
            self.error("invalid", self.terminal.place_name, "w1", backend=bad_backend)
        self.error("invalid", self.terminal.place_name, "", backend="hc")
        self.error("invalid", self.terminal.place_name, "m1/w1", backend="herdr")

        fh.set_down(self.herdr, True)
        try:
            self.assertEqual({t.ref for t in self.terminal.list_terms(project="alpha", backend="hc")}, {"t1b", "t1q"})
            self.assertEqual(self.terminal.place_name(alpha_ws, backend="hc"), "alpha")
            self.error("not_running", self.terminal.list_terms, backend="herdr")
            self.error("not_running", self.terminal.place_name, "w1", backend="herdr")
        finally:
            fh.set_down(self.herdr, False)

        fhc.set_down(self.hc, True)
        try:
            self.assertEqual({t.ref for t in self.terminal.list_terms(project="alpha", backend="herdr")}, {"w1:p1", "w2:p1"})
            self.assertEqual(self.terminal.place_name("w1", backend="herdr"), "alpha")
            self.error("not_running", self.terminal.list_terms, backend="hc")
            self.error("not_running", self.terminal.place_name, alpha_ws, backend="hc")
        finally:
            fhc.set_down(self.hc, False)


if __name__ == "__main__":
    unittest.main()
