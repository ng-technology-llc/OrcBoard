"""orc/base/terminal.py：底座终端口子「动手」的一半（#67）。

开窗口并起程序、在已有窗口里起 AI 或跑一行、发话、按键、等状态、关窗口、改别名、切到前面、读和改「那一处」的名字。

世界里的名字、目录、文字都是现编的。被测的是 `orc.base.terminal` 的公开函数；`orc.base._herdr` 只在 `setUp` 里
调它的 `forget_machines`。

两种 herdr，都放在系统临时目录下（测试守卫只放过临时目录里的 herdr）：
- 假 herdr（tests/support/fake_herdr.py）：结果一律事后从它的状态里读（窗口的环境、收到的话、按过的键、跑过的
  命令行、关掉的标签页、聚焦的窗格）；
- 一次性的小脚本：前两个词对上就照 herdr 的样子报错，把收到的参数原样写进报错；对不上就原样转给假 herdr。
  假 herdr 自己做不出「报错里带着参数」，所以要它。同一个架子还有两种对上以后的做法：一直不应答；用不是 JSON
  的一行字报错，参数按某种转义写法带在里面。

假 herdr 的状态里没有两样东西：每次调用带的 `--timeout`，和「一次也没被调用」。这两样读它写在状态文件旁边的
调用记录（每答完一次记一行参数）。

口子上还没有的函数，用例一用到就判失败并写明缺哪个：缺函数是「没做」，不是测试自己出错。
"""

import contextlib
import hashlib
import io
import json
import os
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

import readonly
from orc.base import terminal
from orc.base import _hc as hc_backend
from orc.base import _herdr as backend
from tests.support import fake_hc as fhc
from tests.support import fake_herdr as fh
from tests.support import run

# 本机的三个窗格，和远程 m1 上的一个（它在那边的编号和本机的 SHELL 相同）。
CLAUDE, SHELL, CODEX = "w1:p1", "w1:p2", "w2:p1"
FAR = "m1/w1:p2"
FAR_PANE = "w1:p2"

ALPHA = "/srv/demo/alpha"
BETA = "/srv/demo/beta"
GAMMA = "/srv/demo/gamma"

# setUp 摆好的世界。
FIRST_PLACES = ["w1", "w2"]
FIRST_TABS = ["w1:t1", "w2:t1"]
FIRST_PANES = [CLAUDE, SHELL, CODEX]
FIRST_AGENTS = {CLAUDE: "orc-x7", CODEX: "orc-r7"}

# 反应里用的小程序：把名字是第二个参数的标签页关掉。第一个参数是假 herdr 的程序文件。
CLOSE_TAB_NAMED = """\
import json, os, subprocess, sys
with open(os.environ["ORCBOARD_FAKE_HERDR_STATE"], encoding="utf-8") as handle:
    tabs = json.load(handle)["machines"][""]["tabs"]
for tab_id, tab in tabs.items():
    if tab["label"] == sys.argv[2]:
        subprocess.run([sys.executable, "-I", sys.argv[1], "tab", "close", tab_id], check=True)
"""


def one_off_herdr(words, fake_dir, code):
    """一次性 herdr 小脚本的正文：`words` 两个词对上就报 `code`、把全部参数写进 message，否则转给假 herdr。"""
    return "\n".join([
        f"#!{sys.executable}",
        "import json",
        "import os",
        "import sys",
        "",
        f"WORDS = {list(words)!r}",
        f"FAKE = {os.path.join(str(fake_dir), 'herdr')!r}",
        f"CODE = {code!r}",
        "",
        "args = sys.argv[1:]",
        "if args[:2] == WORDS:",
        '    sys.stderr.write(json.dumps({"error": {"code": CODE, "message": " ".join(args)}}) + "\\n")',
        "    sys.exit(1)",
        "os.execv(FAKE, [FAKE, *args])",
        "",
    ])


def one_off_herdr_doing(words, fake_dir, when_matched):
    """一次性 herdr 小脚本的正文：`words` 两个词对上就跑 `when_matched` 这几行（`args` 是收到的全部参数），否则转给假 herdr。"""
    return "\n".join([
        f"#!{sys.executable}",
        "import json",
        "import os",
        "import shlex",
        "import sys",
        "import time",
        "",
        f"WORDS = {list(words)!r}",
        f"FAKE = {os.path.join(str(fake_dir), 'herdr')!r}",
        "",
        "args = sys.argv[1:]",
        "if args[:2] == WORDS:",
        *[f"    {line}" for line in when_matched],
        "os.execv(FAKE, [FAKE, *args])",
        "",
    ])


# 不应答：一直睡，比口子给任何一条命令的时限都长得多。口子的时限一到它就被结束，睡不到头；真睡到了头，说明
# 口子没给这条命令设时限，这时以 3 退出，用例会因为没等到 timeout 而失败。
NOT_ANSWERING = [
    "time.sleep(120)",
    'sys.stderr.write("one-off herdr: nobody stopped the command that does not answer\\n")',
    "sys.exit(3)",
]
# 「不应答」的那条命令，用例只等这么多秒（见 ActCase.herdr_not_answering）。
PATIENCE = 0.2

# herdr 把收到的参数带回报错里的几种转义写法。JSON 那种汉字照原样写，不写成 \uXXXX。
WRITTEN_BACK = {
    "repr": "repr(args)",
    "json": "json.dumps(args, ensure_ascii=False)",
    "shell": "shlex.join(args)",
}


def failing_while_a_tab_is_named(label):
    """小脚本对上以后的做法：本机有名字是 `label` 的标签页就照 herdr 的样子报 internal_error，没有就照旧转给假 herdr。"""
    return [
        'with open(os.environ["ORCBOARD_FAKE_HERDR_STATE"], encoding="utf-8") as handle:',
        '    tabs = json.load(handle)["machines"][""]["tabs"]',
        f"if any(tab['label'] == {label!r} for tab in tabs.values()):",
        '    sys.stderr.write(json.dumps({"error": {"code": "internal_error", "message": "snapshot failed"}}) + "\\n")',
        "    sys.exit(1)",
    ]


# 一段任务书那样的文字：三行，带双引号、单引号和反斜杠。
BRIEF = '第一行机密甲 "带双引号"\n第二行机密乙 it\'s C:\\HUSHDIR\\x\n第三行机密丙'
# 每一行里不带引号、反斜杠的几个字：不管按哪种转义写法带回来，没遮住的话它们都原样读得到。
BRIEF_PIECES = ("第一行机密甲", "带双引号", "第二行机密乙", "HUSHDIR", "第三行机密丙")

# 三个不好遮的环境值：带换行的、同时带单双引号的、带反斜杠的。
HUSH_ENV = {"LEAD_NOTE": "甲行机密\n乙行机密", "QUOTED": "it's \"丙段机密\"", "WINDIR": "C:\\丁段机密\\bin"}
HUSH_PIECES = ("甲行机密", "乙行机密", "丙段机密", "丁段机密")


def option(words, name):
    """`words` 里选项 `name` 的值，没有是 None。`--x 值` 和 `--x=值` 两种写法都认。"""
    for index, word in enumerate(words):
        if word == "--":
            break
        if word == name and index + 1 < len(words):
            return words[index + 1]
        if word.startswith(name + "="):
            return word[len(name) + 1:]
    return None


class Api:
    """`orc.base.terminal` 的公开名字。还没有的名字一用到，就判这条用例失败并写明缺哪个。"""

    def __init__(self, case):
        self._case = case

    def __getattr__(self, name):
        if not hasattr(terminal, name):
            self._case.fail(f"orc/base/terminal.py 还没有 {name}：终端口子「动手」的这个函数没做")
        return getattr(terminal, name)


class ActCase(unittest.TestCase):
    """假 herdr 的世界，同 #66 的测试：本机两处、三个窗格，外加两台远程机器。

    w1:p1  alpha 的标签页 build   claude「orc-x7」在 working，聚焦
    w1:p2  alpha 的标签页 build   只有 shell
    w2:p1  beta 的标签页 review   codex「orc-r7」在 idle
    m1（启用）、m2（停用）各有一个 w1:p2，上面只有 shell。
    """

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.t = Api(self)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-terminal-act-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        s = self.state = fh.new_world(self.tmp / "world" / "state.json")
        self.fake_dir = fh.install_fake_herdr(s)
        fh.add_workspace(s, "w1", label="alpha", cwd=ALPHA)
        fh.add_workspace(s, "w2", label="beta", cwd=BETA)
        fh.add_tab(s, "w1:t1", ws="w1", label="build")
        fh.add_tab(s, "w2:t1", ws="w2", label="review")
        fh.add_pane(s, CLAUDE, tab="w1:t1", cwd=ALPHA, screen="x7 screen\n")
        fh.add_pane(s, SHELL, tab="w1:t1", cwd=ALPHA, screen="$ \n")
        fh.add_pane(s, CODEX, tab="w2:t1", cwd=BETA, screen="r7 screen\n")
        fh.add_agent(s, CLAUDE, name="orc-x7", kind="claude", status="working", focused=True)
        fh.add_agent(s, CODEX, name="orc-r7", kind="codex", status="idle")
        for machine, enabled in (("m1", True), ("m2", False)):
            fh.add_machine(s, machine, enabled=enabled)
            fh.add_workspace(s, "w1", label="gamma", cwd=GAMMA, machine=machine)
            fh.add_tab(s, "w1:t1", ws="w1", label="far", machine=machine)
            fh.add_pane(s, FAR_PANE, tab="w1:t1", cwd=GAMMA, screen=f"{machine} screen\n", machine=machine)
        # 口子函数是在测试进程里调的，不经 run：让它们按名字找到假 herdr。
        found = mock.patch.dict(os.environ, run.fake_env())
        found.start()
        self.addCleanup(found.stop)
        backend.forget_machines()

    # 调用

    def error(self, expected, call, /, *args, **kwargs):
        """`call(…)` 要抛 TerminalError，种类要是 `expected`；返回那个错误。前两个只认位置：`kind=` 是给 `call` 的。"""
        with self.assertRaises(terminal.TerminalError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.kind, expected, str(caught.exception))
        return caught.exception

    def spec(self, name, **fields):
        """一份 LaunchSpec：不另说的话，开在 alpha 那一处、目录是临时的 tree、只开一个 shell。"""
        fields.setdefault("place", terminal.Place(project="alpha"))
        fields.setdefault("cwd", self.tree)
        fields.setdefault("argv", None)
        return terminal.LaunchSpec(name=name, **fields)

    def inside(self, place):
        """`with` 里调用者在 `place` 这一处（测试进程里的 HERDR_* 都被清掉了）。"""
        return mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": place})

    @contextlib.contextmanager
    def outside(self):
        """`with` 里调用者不在任何一处。"""
        with mock.patch.dict(os.environ):
            os.environ.pop("HERDR_WORKSPACE_ID", None)
            yield

    @contextlib.contextmanager
    def herdr_failing(self, group, verb, code):
        """`with` 里 `herdr <group> <verb> …` 以 1 退出、报 `code`，报错里带着它收到的全部参数；别的命令照旧到假 herdr。"""
        directory = Path(tempfile.mkdtemp(prefix="base-terminal-act-herdr-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "herdr"
        program.write_text(one_off_herdr((group, verb), self.fake_dir, code), encoding="utf-8")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(directory) + os.pathsep + os.environ["PATH"]}):
            yield

    @contextlib.contextmanager
    def herdr_doing(self, group, verb, when_matched):
        """`with` 里 `herdr <group> <verb> …` 由一次性小脚本照 `when_matched` 那几行办；别的命令照旧到假 herdr。"""
        directory = Path(tempfile.mkdtemp(prefix="base-terminal-act-herdr-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "herdr"
        program.write_text(one_off_herdr_doing((group, verb), self.fake_dir, when_matched), encoding="utf-8")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(directory) + os.pathsep + os.environ["PATH"]}):
            yield

    @contextlib.contextmanager
    def herdr_not_answering(self, group, verb):
        """`with` 里 `herdr <group> <verb> …` 起得来、但一直不应答；别的命令照旧到假 herdr。

        口子给这条命令的时限是十几二十秒，这里不真等：只把这一条命令的时限缩到 PATIENCE 秒，超时还是标准库对着
        真起的进程报出来的。它本来就等不到应答，时限长短不改结论，机器快慢也不改；别的命令的时限原样。口子没给
        时限的话这里不替它加。
        """
        real_run = subprocess.run

        def impatient(*popenargs, **kwargs):
            command = popenargs[0] if popenargs else kwargs.get("args")
            words = [str(word) for word in command] if isinstance(command, (list, tuple)) else []
            if words[1:3] == [group, verb] and kwargs.get("timeout") is not None:
                kwargs["timeout"] = min(kwargs["timeout"], PATIENCE)
            return real_run(*popenargs, **kwargs)

        with self.herdr_doing(group, verb, NOT_ANSWERING), mock.patch.object(subprocess, "run", impatient):
            yield

    def herdr_writing_back(self, group, verb, style):
        """`with` 里 `herdr <group> <verb> …` 以 1 退出，标准错误是一行不是 JSON 的字，全部参数按 `style` 的写法带在里面。"""
        report = f'sys.stderr.write("herdr: refused: " + {WRITTEN_BACK[style]} + "\\n")'
        return self.herdr_doing(group, verb, [report, "sys.exit(1)"])

    def add_far_agent(self):
        """在 m1 的那个窗格上放一个 AI：发到那边的话和键有处可收。"""
        fh.add_agent(self.state, FAR_PANE, name="far-a1", kind="claude", machine="m1")

    # 读假 herdr

    def world(self, machine=""):
        return fh.load(self.state)["machines"][machine]

    def tabs(self, ws):
        """`ws` 这一处的标签页：(名字, 第一个窗格的目录)，照开出来的先后。"""
        return [(tab["label"], tab["cwd"]) for tab in fh.tabs(self.state, ws=ws)]

    def pane_of_tab(self, label, ws="w1"):
        """`ws` 里名字是 `label` 的那个标签页里唯一的窗格。"""
        found = [tab["tab_id"] for tab in fh.tabs(self.state, ws=ws) if tab["label"] == label]
        self.assertEqual(len(found), 1, f"{ws} 里叫 {label} 的标签页：{found}")
        panes = [pane for pane, entry in self.world()["panes"].items() if entry["tab"] == found[0]]
        self.assertEqual(len(panes), 1, f"标签页 {label} 里的窗格：{panes}")
        return panes[0]

    def agent_on(self, pane):
        """假 herdr 里 `pane` 上的 AI；没有就判失败。"""
        agent = self.world()["agents"].get(pane)
        if agent is None:
            self.fail(f"窗格 {pane} 上没有 AI")
        return agent

    def env_of(self, pane):
        """本机 `pane` 这个窗格的环境：(键, 值)，照带进去的先后。"""
        return list(fh.env_of(self.state, pane, machine="").items())

    def ran(self, who, machine=""):
        """`who` 这个窗格（或 AI 所在的窗格）里跑过的命令行，依次。"""
        return fh.commands_run(self.state, who, machine=machine)

    def received(self, who, machine=""):
        """`who` 收到的话，依次。"""
        return fh.received(self.state, who, machine=machine)

    def keys(self, who, machine=""):
        """`who` 被按过的键，依次。"""
        return fh.keys(self.state, who, machine=machine)

    def add_shell_tab(self, tab, pane, label):
        """在 alpha 那一处再摆一个只有 shell 的标签页。"""
        fh.add_tab(self.state, tab, ws="w1", label=label, machine="")
        fh.add_pane(self.state, pane, tab=tab, cwd=ALPHA, machine="")

    def agent_names(self, machine=""):
        return {pane: agent["name"] for pane, agent in self.world(machine)["agents"].items()}

    def local_records(self):
        return [entry for entry in fh.load(self.state)["records"] if entry["machine"] == ""]

    def first_world(self):
        world = self.world()
        self.assertEqual((sorted(world["workspaces"]), sorted(world["tabs"]), sorted(world["panes"])),
                         (FIRST_PLACES, FIRST_TABS, FIRST_PANES))
        self.assertEqual(self.agent_names(), FIRST_AGENTS)

    def assert_untouched(self):
        """世界和 setUp 摆的一样，也没有关过什么。"""
        self.first_world()
        self.assertEqual(fh.closed(self.state), [])

    def assert_taken_back(self):
        """开过的那个标签页又关掉了：世界回到 setUp 的样子，关掉的标签页有且只有一个，不是 setUp 摆的。"""
        self.first_world()
        closed = [entry["tab"] for entry in fh.closed(self.state) if entry["what"] == "tab"]
        self.assertEqual(len(closed), 1, f"关掉的标签页：{closed}")
        self.assertNotIn(closed[0], FIRST_TABS)

    def calls(self):
        """假 herdr 到现在收到的每次调用的参数，依次。"""
        log = self.state.parent / "calls.jsonl"
        if not log.exists():
            return []
        return [json.loads(line)["argv"] for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]

    def timeouts(self, group, verb):
        """假 herdr 收到的每次 `<group> <verb>` 带的 `--timeout`，依次。"""
        return [option(argv, "--timeout") for argv in self.calls() if argv[:2] == [group, verb]]

    def answers(self):
        """假 herdr 到现在答过的每次调用：(前两个词, 退出码)，依次。"""
        log = self.state.parent / "calls.jsonl"
        entries = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [(" ".join(entry["argv"][:2]), entry["exit"]) for entry in entries]

    def answers_before_the_failed_snapshot(self):
        """报错的那次 `api snapshot` 之前，假 herdr 答过的调用。

        失败规则按「第几次读快照」点名，用例要的是「开完之后读回的那一次」。口子读快照的次数变了，规则就会点到
        别的一次上：把报错之前答过的交给用例核对，让它当场说出来，不能照样通过却测着别的事。
        """
        answers = self.answers()
        self.assertIn(("api snapshot", 1), answers, "失败规则没有点到任何一次读快照")
        return answers[:answers.index(("api snapshot", 1))]

    def calls_so_far(self):
        """先确认调用记录记得到东西，再返回现在的记录：之后拿它比「一次也没多调」。"""
        terminal.get(CLAUDE)
        seen = self.calls()
        self.assertTrue(seen, "假 herdr 的调用记录是空的：这条用例没法证明「没有调用」")
        return seen


# ---------------------------------------------------------------------------------------- 开窗口：环境


class LaunchEnvTest(ActCase):
    def test_launch_carries_env_verbatim(self):
        """护着「发文字前拦截」的那一条：拦截环境从这里进新窗口，一个字不能差。"""
        guard_path = f"{self.tmp}/shim:/usr/local/bin:/usr/bin"
        self.t.launch(self.spec("ab-c1", env={"LEAD_PRIVACY": "required", "PATH": guard_path}))
        # 恰好这两项：没有多出别的键，PATH 不是测试进程自己的那个。
        self.assertEqual(self.env_of(self.pane_of_tab("ab-c1")),
                         [("LEAD_PRIVACY", "required"), ("PATH", f"{self.tmp}/shim:/usr/local/bin:/usr/bin")])

        # 换一组三项、次序不是字母序的：次序和值都照原样，也不给它补 PATH、HOME。
        self.t.launch(self.spec("ab-c2", env={"ZED_9": "$HOME:/z z", "LEAD_PRIVACY": "required", "_alpha": "a=b"}))
        self.assertEqual(self.env_of(self.pane_of_tab("ab-c2")),
                         [("ZED_9", "$HOME:/z z"), ("LEAD_PRIVACY", "required"), ("_alpha", "a=b")])

    def test_launch_without_env_gives_the_new_window_none(self):
        self.t.launch(self.spec("ab-c1"))
        self.assertEqual(self.env_of(self.pane_of_tab("ab-c1")), [])

    def test_launch_carries_env_to_the_window_an_ai_starts_in(self):
        guard_path = f"{self.tmp}/shim:/usr/bin"
        self.t.launch(self.spec("ab-c1", kind="claude", argv=["--model", "x"],
                                env={"LEAD_PRIVACY": "required", "PATH": guard_path}))
        pane = self.pane_of_tab("ab-c1")
        self.assertEqual(self.agent_on(pane)["name"], "ab-c1")
        self.assertEqual(self.env_of(pane),
                         [("LEAD_PRIVACY", "required"), ("PATH", f"{self.tmp}/shim:/usr/bin")])


# ---------------------------------------------------------------------------------------- 失败时不泄露


class NoLeakTest(ActCase):
    def test_launch_error_hides_env_values_and_keeps_the_rest_of_the_message(self):
        # PATH 的值里有另一项的值「1」：先换短的会把长的切碎，碎片就留在信息里。大写的片段不会和临时目录名撞上。
        guard_path = f"{self.tmp}/GUARD1SHIMDIR:/opt/EXTRA1TOOLS"
        env = {"EMPTY": "", "FLAG": "1", "PATH": guard_path}
        with self.herdr_failing("tab", "create", "tab_refused"):
            error = self.error("error", self.t.launch, self.spec("ab-cd", env=env))
        text = str(error)
        self.assertNotIn(guard_path, text)
        for piece in ("GUARD", "SHIMDIR", "EXTRA", "TOOLS"):
            self.assertNotIn(piece, text)
        self.assertNotIn("FLAG=1", text)
        self.assertIn("PATH=<env>", text)
        self.assertIn("FLAG=<env>", text)
        # 空值不参加替换：换了的话每两个字之间都会插进一份 <env>，子命令名就不成样子了。
        self.assertIn("tab create", text)
        self.assertIn("EMPTY=", text)
        self.assertEqual((error.code, error.remote), ("tab_refused", None))
        self.assert_untouched()

    def test_refusing_an_env_key_does_not_repeat_the_values(self):
        error = self.error("invalid", self.t.launch,
                           self.spec("ab-c1", env={"BAD KEY": "hush-hush-value", "PATH": "/opt/HUSH/bin"}))
        self.assertNotIn("hush-hush-value", str(error))
        self.assertNotIn("/opt/HUSH/bin", str(error))

    def test_send_error_hides_the_text_that_was_sent(self):
        with self.herdr_failing("agent", "prompt", "prompt_refused"):
            error = self.error("error", self.t.send, "orc-r7", "  机密的一段话  ")
        text = str(error)
        self.assertNotIn("机密的一段话", text)
        self.assertIn("<text>", text)
        self.assertIn("agent prompt", text)
        self.assertEqual((error.code, error.remote), ("prompt_refused", None))
        self.assertEqual(self.received("orc-r7"), [])

    def test_send_error_holds_none_of_the_text_when_herdr_does_not_answer(self):
        with self.herdr_not_answering("agent", "prompt"):
            error = self.error("timeout", self.t.send, "orc-r7", BRIEF)
        text = str(error)
        for piece in BRIEF_PIECES:
            self.assertNotIn(piece, text)
        # 不应答就没有回话。报错里有 <text>，只能是口子自己把发出去的文字拼进了报错、再靠遮罩去挡；遮罩只认
        # 列得出来的几种转义写法，这条路上不许指望它。
        self.assertNotIn("<text>", text)

    def test_launch_error_holds_no_env_value_when_herdr_does_not_answer(self):
        with self.herdr_not_answering("tab", "create"):
            error = self.error("timeout", self.t.launch, self.spec("ab-cd", env=HUSH_ENV))
        text = str(error)
        for piece in HUSH_PIECES:
            self.assertNotIn(piece, text)
        # 同上：没有回话，报错里就不该有要遮的东西。
        self.assertNotIn("<env>", text)

    def test_send_error_hides_the_text_however_herdr_writes_it_back(self):
        # herdr 的报错不是 JSON 时整段进报错，里面的参数是转义过的：换行成了两个字，引号前多了反斜杠，或者整段
        # 加了 shell 引号。照原样去找那段文字找不到，一行一行却都读得出来。
        for style in WRITTEN_BACK:
            with self.subTest(style=style), self.herdr_writing_back("agent", "prompt", style):
                error = self.error("error", self.t.send, "orc-r7", BRIEF)
                text = str(error)
                for piece in BRIEF_PIECES:
                    self.assertNotIn(piece, text)
                self.assertIn("<text>", text)
                # 别的参数没被换掉。
                self.assertIn("orc-r7", text)

    def test_launch_error_hides_env_values_however_herdr_writes_them_back(self):
        # shell 引号那种写法不在这里：herdr 给整个 K=V 加引号时，带单引号的值遮不遮得住还没有定。
        for style in ("repr", "json"):
            with self.subTest(style=style), self.herdr_writing_back("tab", "create", style):
                error = self.error("error", self.t.launch, self.spec("ab-cd", env=HUSH_ENV))
                text = str(error)
                for piece in HUSH_PIECES:
                    self.assertNotIn(piece, text)
                for key in HUSH_ENV:
                    self.assertIn(f"{key}=<env>", text)
                # 别的参数没被换掉。
                self.assertIn("ab-cd", text)


# ---------------------------------------------------------------------------------------- 开窗口：开在哪


class LaunchPlaceTest(ActCase):
    def assert_shell_in_alpha(self, info):
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("ab-c1", str(self.tree))])
        self.assertEqual(self.tabs("w2"), [("review", BETA)])
        pane = self.pane_of_tab("ab-c1")
        self.assertIsInstance(info, terminal.TermInfo)
        self.assertIsNone(info.kind)
        self.assertEqual((info.ref, info.name, info.group_name, info.group_size, info.project, info.pane_cwd),
                         (pane, "ab-c1", "ab-c1", 1, "alpha", str(self.tree)))
        # 只开了一个 shell：上面没有 AI，也没跑过什么。
        self.assertEqual(self.agent_names(), FIRST_AGENTS)
        self.assertEqual(self.ran(pane), [])
        self.assertEqual(sorted(self.world()["workspaces"]), FIRST_PLACES)

    def test_launch_opens_a_shell_in_the_callers_place(self):
        with self.inside("w1"):
            info = self.t.launch(self.spec("ab-c1", place=terminal.Place()))
        self.assert_shell_in_alpha(info)

    def test_launch_outside_any_place_is_invalid_and_opens_nothing(self):
        with self.outside():
            self.error("invalid", self.t.launch, self.spec("ab-c1", place=terminal.Place()))
        self.assert_untouched()

    def test_launch_by_the_id_of_a_place_opens_there(self):
        # 调用者自己在 beta：给了编号就开到编号指的那一处。
        with self.inside("w2"):
            info = self.t.launch(self.spec("ab-c1", place=terminal.Place(project="w1")))
        self.assert_shell_in_alpha(info)

    def test_launch_by_the_name_of_a_place_opens_there(self):
        info = self.t.launch(self.spec("ab-c1", place=terminal.Place(project="beta")))
        self.assertEqual(self.tabs("w2"), [("review", BETA), ("ab-c1", str(self.tree))])
        self.assertEqual(self.tabs("w1"), [("build", ALPHA)])
        self.assertEqual((info.ref, info.project), (self.pane_of_tab("ab-c1", ws="w2"), "beta"))

    def test_launch_keeps_the_focus_where_it_was_unless_asked(self):
        self.t.launch(self.spec("ab-c1"))
        self.assertEqual(fh.focused(self.state), CLAUDE)
        self.t.launch(self.spec("ab-c2", focus=True))
        self.assertEqual(fh.focused(self.state), self.pane_of_tab("ab-c2"))


class LaunchCreatePlaceTest(ActCase):
    def test_launch_creates_the_place_and_uses_its_first_window(self):
        guard_path = f"{self.tmp}/shim:/usr/bin"
        info = self.t.launch(self.spec("lead-newproj", place=terminal.Place(project="newproj", create=True),
                                       kind="claude", argv=[], env={"LEAD_PRIVACY": "required", "PATH": guard_path}))
        world = self.world()
        made = [ws for ws, entry in world["workspaces"].items() if entry["label"] == "newproj"]
        self.assertEqual(len(made), 1, f"叫 newproj 的那一处：{made}")
        self.assertEqual(len(world["workspaces"]), 3)
        # 用的是它自带的第一个窗口：新的一处里只有一个标签页、一个窗格，别处没多出标签页。
        self.assertEqual([cwd for _, cwd in self.tabs(made[0])], [str(self.tree)])
        self.assertEqual((self.tabs("w1"), self.tabs("w2")), ([("build", ALPHA)], [("review", BETA)]))
        panes = sorted(set(world["panes"]) - set(FIRST_PANES))
        self.assertEqual(len(panes), 1, f"新开的窗格：{panes}")
        self.assertEqual(self.env_of(panes[0]),
                         [("LEAD_PRIVACY", "required"), ("PATH", f"{self.tmp}/shim:/usr/bin")])
        agent = self.agent_on(panes[0])
        self.assertEqual((agent["name"], agent["kind"]), ("lead-newproj", "claude"))
        self.assertEqual((info.ref, info.name, info.kind, info.project),
                         (panes[0], "lead-newproj", "claude", "newproj"))
        self.assertEqual(fh.focused(self.state), CLAUDE)
        self.assertEqual(fh.closed(self.state), [])

    def test_launch_into_a_place_that_is_not_there_is_invalid_without_create(self):
        self.error("invalid", self.t.launch, self.spec("ab-c1", place=terminal.Place(project="newproj")))
        self.assert_untouched()

    def test_launch_with_create_into_a_place_that_is_there_opens_a_tab_in_it(self):
        self.t.launch(self.spec("ab-c1", place=terminal.Place(project="alpha", create=True)))
        self.assertEqual(sorted(self.world()["workspaces"]), FIRST_PLACES)
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("ab-c1", str(self.tree))])


# ---------------------------------------------------------------------------------------- 开窗口：先校验、名字不重


class LaunchChecksTest(ActCase):
    def test_launch_refuses_a_bad_spec_before_it_starts_herdr(self):
        bad = {
            "name with a blank and capitals": self.spec("Bad Name"),
            "empty name": self.spec(""),
            "name starting with a digit": self.spec("9lives"),
            "name of 33 characters": self.spec("a" * 33),
            "no kind and nothing to run": self.spec("ab-c1", argv=[]),
            "env key with a dash": self.spec("ab-c1", env={"BAD-KEY": "v"}),
            "env key starting with a digit": self.spec("ab-c1", env={"1ST": "v"}),
            "empty env key": self.spec("ab-c1", env={"": "v"}),
            "env value that is a number": self.spec("ab-c1", env={"COUNT": 5}),
            "env value that is None": self.spec("ab-c1", env={"NOTHING": None}),
        }
        before = self.calls_so_far()
        for why, spec in bad.items():
            with self.subTest(why=why):
                self.error("invalid", self.t.launch, spec)
                self.assertEqual(self.calls(), before)
        self.assert_untouched()

    def test_launch_refuses_a_blank_prelude_before_it_starts_herdr(self):
        # 先跑的一行是空的，跑不了：要在开窗口之前就拒，不能开出来再关掉。
        before = self.calls_so_far()
        for prelude in ("   ", "", "\t\n"):
            with self.subTest(prelude=prelude):
                self.error("invalid", self.t.launch, self.spec("ab-c1", kind="claude", argv=[], prelude=prelude))
                self.assertEqual(self.calls(), before)
        self.assert_untouched()

    def test_launch_takes_a_name_of_32_characters(self):
        name = "a" + "b" * 31
        info = self.t.launch(self.spec(name))
        self.assertEqual((info.name, info.ref), (name, self.pane_of_tab(name)))

    def test_launch_refuses_a_name_a_term_of_that_place_already_has(self):
        self.add_shell_tab("w1:t2", "w1:p3", "ab-c1")
        # 没有 AI 的终端叫它标签页的名字，有 AI 的叫 AI 的名字：两种都算已经有了。
        for name in ("ab-c1", "orc-x7"):
            with self.subTest(name=name):
                error = self.error("invalid", self.t.launch, self.spec(name, kind="claude", argv=[]))
                self.assertIn(name, str(error))
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("ab-c1", ALPHA)])
        self.assertEqual(self.agent_names(), FIRST_AGENTS)
        self.assertEqual(fh.closed(self.state), [])

    def test_launch_by_the_id_of_a_place_still_sees_a_name_already_used_there(self):
        self.add_shell_tab("w1:t2", "w1:p3", "ab-c1")
        error = self.error("invalid", self.t.launch, self.spec("ab-c1", place=terminal.Place(project="w1")))
        self.assertIn("ab-c1", str(error))
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("ab-c1", ALPHA)])
        self.assertEqual(fh.closed(self.state), [])

    def test_launch_takes_a_name_only_a_tab_of_another_place_has(self):
        # review 是 beta 那一处的标签页名字：在 alpha 开一个同名的不算重。
        info = self.t.launch(self.spec("review"))
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("review", str(self.tree))])
        self.assertEqual(info.project, "alpha")

    def test_launch_leaves_a_name_an_ai_of_another_place_has_to_herdr(self):
        # orc-r7 是 beta 那一处的 AI：底座自己不拦，herdr 起 AI 时报名字已占，码原样给；刚开的窗口照样收走。
        error = self.error("error", self.t.launch, self.spec("orc-r7", kind="claude", argv=[]))
        self.assertEqual(error.code, "agent_name_taken")
        self.assert_taken_back()


# ---------------------------------------------------------------------------------------- 开窗口：起程序


class LaunchProgramTest(ActCase):
    def test_launch_starts_the_ai_with_its_kind_name_and_arguments(self):
        info = self.t.launch(self.spec("ab-c1", kind="claude", argv=["--model", "x"], start_timeout=90))
        pane = self.pane_of_tab("ab-c1")
        agent = self.agent_on(pane)
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), ("ab-c1", "claude", ["--model", "x"]))
        self.assertEqual((info.ref, info.name, info.kind, info.group_name), (pane, "ab-c1", "claude", "ab-c1"))
        # 起 AI 的时限按毫秒给 herdr：90 秒是 90000。
        self.assertEqual(self.timeouts("agent", "start"), ["90000"])
        self.assertEqual(self.ran(pane), [])

    def test_launch_with_a_title_names_the_tab_after_it_and_the_ai_after_the_name(self):
        info = self.t.launch(self.spec("lead-alpha", kind="claude", argv=["--model", "x"], title="lead"))
        self.assertEqual(self.tabs("w1"), [("build", ALPHA), ("lead", str(self.tree))])
        pane = self.pane_of_tab("lead")
        self.assertEqual(self.agent_on(pane)["name"], "lead-alpha")
        self.assertEqual((info.ref, info.name, info.group_name), (pane, "lead-alpha", "lead"))

    def test_launch_starts_an_ai_that_has_no_arguments(self):
        info = self.t.launch(self.spec("ab-c1", kind="claude", argv=[]))
        pane = self.pane_of_tab("ab-c1")
        agent = self.agent_on(pane)
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), ("ab-c1", "claude", []))
        self.assertEqual((info.ref, info.kind), (pane, "claude"))
        # 不另说时限就是 30 秒。
        self.assertEqual(self.timeouts("agent", "start"), ["30000"])

    def test_launch_without_a_kind_runs_the_command_line_quoted(self):
        script = self.tmp / "a b" / "relay.py"
        info = self.t.launch(self.spec("ab-r7", argv=["python3", str(script), "--issue", "7"]))
        pane = self.pane_of_tab("ab-r7")
        self.assertEqual(self.ran(pane), [f"python3 '{self.tmp}/a b/relay.py' --issue 7"])
        self.assertEqual(self.agent_names(), FIRST_AGENTS)
        self.assertEqual((info.ref, info.kind, info.name), (pane, None, "ab-r7"))

    def test_launch_runs_the_prelude_in_the_new_window_before_the_ai_starts(self):
        self.t.launch(self.spec("ab-c1", kind="claude", argv=[], prelude="export LEAD_NOTE=demo"))
        pane = self.pane_of_tab("ab-c1")
        self.assertEqual(self.ran(pane), ["export LEAD_NOTE=demo"])
        self.assertEqual(self.agent_on(pane)["name"], "ab-c1")
        # 假 herdr 记下这一行的时候窗格上还没有 AI：先跑的这一行，后起的 AI。
        ran = [(entry["pane"], entry["agent"]) for entry in self.local_records() if entry["action"] == "run"]
        self.assertEqual(ran, [(pane, "")])

    def test_launch_runs_the_prelude_before_the_command_line(self):
        self.t.launch(self.spec("ab-r7", argv=["sleep", "60"], prelude="cd /srv/demo/alpha"))
        self.assertEqual(self.ran(self.pane_of_tab("ab-r7")), ["cd /srv/demo/alpha", "sleep 60"])

    def test_launch_of_a_bare_shell_still_runs_the_prelude(self):
        self.t.launch(self.spec("ab-c1", prelude="cd /srv/demo/alpha"))
        self.assertEqual(self.ran(self.pane_of_tab("ab-c1")), ["cd /srv/demo/alpha"])
        self.assertEqual(self.agent_names(), FIRST_AGENTS)


# ---------------------------------------------------------------------------------------- 开窗口：失败就收走


class LaunchFailureTest(ActCase):
    def test_launch_takes_the_window_back_when_the_ai_does_not_start(self):
        with self.herdr_failing("agent", "start", "agent_not_ready"):
            error = self.error("error", self.t.launch, self.spec("ab-c1", kind="claude", argv=["--model", "x"]))
        self.assertEqual(error.code, "agent_not_ready")
        self.assert_taken_back()

    def test_launch_takes_the_window_back_when_the_prelude_fails(self):
        fh.add_failure(self.state, command="pane run", code="pane_not_ready")
        error = self.error("error", self.t.launch,
                           self.spec("ab-c1", kind="claude", argv=[], prelude="export LEAD_NOTE=demo"))
        self.assertEqual(error.code, "pane_not_ready")
        self.assert_taken_back()

    def test_launch_takes_the_window_back_when_the_command_line_does_not_run(self):
        fh.add_failure(self.state, command="pane run", code="pane_not_ready")
        error = self.error("error", self.t.launch, self.spec("ab-r7", argv=["sleep", "60"]))
        self.assertEqual(error.code, "pane_not_ready")
        self.assert_taken_back()

    def test_launch_is_gone_when_the_new_window_is_no_longer_there_to_read_back(self):
        # 命令行一跑，标签页就被关掉（假 herdr 的反应替它关）：开完读不回来，要报 gone，不能返回 None。
        closer = [sys.executable, "-I", "-c", CLOSE_TAB_NAMED, fh.__file__, "ab-r7"]
        fh.add_reaction(self.state, on="run", who=None, then=[{"exec": closer}])
        self.error("gone", self.t.launch, self.spec("ab-r7", argv=["sleep", "60"]))
        self.first_world()

    def test_launch_takes_the_shell_back_when_reading_it_back_fails(self):
        # 假 herdr 的第 2 次读快照报错：第 1 次是查重名，第 2 次是开完读回。
        fh.add_failure(self.state, command="api snapshot", nth=2, code="internal_error")
        error = self.error("error", self.t.launch, self.spec("ab-c1"))
        self.assertEqual(error.code, "internal_error")
        self.assertIn(("tab create", 0), self.answers_before_the_failed_snapshot(), "报错的不是开完之后的读回")
        self.assert_taken_back()

    def test_launch_takes_the_ai_back_when_reading_it_back_fails(self):
        # 第 3 次：第 1 次是查重名，第 2 次是起 AI 自己读回，第 3 次是开完读回。这时 AI 已经在新窗口里跑着了。
        fh.add_failure(self.state, command="api snapshot", nth=3, code="internal_error")
        error = self.error("error", self.t.launch, self.spec("ab-c1", kind="claude", argv=["--model", "x"]))
        self.assertEqual(error.code, "internal_error")
        before = self.answers_before_the_failed_snapshot()
        self.assertIn(("agent start", 0), before, "报错的不是起完 AI 之后的读回")
        self.assertIn(("api snapshot", 0), before[before.index(("agent start", 0)):], "报错的是起 AI 自己的那次读回")
        self.assert_taken_back()

    def test_launch_takes_the_shell_back_when_no_read_works_once_it_is_open(self):
        # 新标签页一开出来，读快照就一直报错：读回读不到；收走时也查不到它在哪个标签页，只能按开窗口时拿到的编号关。
        with self.herdr_doing("api", "snapshot", failing_while_a_tab_is_named("ab-c1")):
            error = self.error("error", self.t.launch, self.spec("ab-c1"))
        self.assertEqual(error.code, "internal_error")
        self.assert_taken_back()

    def test_launch_takes_the_ai_back_when_no_read_works_once_it_is_open(self):
        with self.herdr_doing("api", "snapshot", failing_while_a_tab_is_named("ab-c1")):
            error = self.error("error", self.t.launch, self.spec("ab-c1", kind="claude", argv=["--model", "x"]))
        self.assertEqual(error.code, "internal_error")
        self.assert_taken_back()


# ---------------------------------------------------------------------------------------- 在已有窗口里起 AI、跑一行


class StartAgentTest(ActCase):
    def test_start_agent_failure_leaves_the_window_for_another_try(self):
        shell = self.t.launch(self.spec("ab-c1")).ref
        with self.herdr_failing("agent", "start", "agent_pane_busy"):
            error = self.error("error", self.t.start_agent, shell, name="ab-c1", kind="claude", argv=["--model", "x"])
        self.assertEqual(error.code, "agent_pane_busy")
        self.assertEqual(self.pane_of_tab("ab-c1"), shell)
        self.assertEqual(fh.closed(self.state), [])
        self.assertEqual(self.agent_names(), FIRST_AGENTS)

        # 去掉小脚本，在同一个窗口上换一家再起：起得来。
        info = self.t.start_agent(shell, name="ab-c1", kind="codex")
        agent = self.agent_on(shell)
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), ("ab-c1", "codex", []))
        self.assertEqual((info.ref, info.name, info.kind), (shell, "ab-c1", "codex"))

    def test_start_agent_starts_the_ai_in_a_window_that_is_already_there(self):
        info = self.t.start_agent(SHELL, name="ab-s2", kind="claude", argv=["--resume", "demo"], timeout=45)
        agent = self.agent_on(SHELL)
        self.assertEqual((agent["name"], agent["kind"], agent["args"]), ("ab-s2", "claude", ["--resume", "demo"]))
        self.assertIsInstance(info, terminal.TermInfo)
        self.assertEqual((info.ref, info.name, info.kind, info.group_name), (SHELL, "ab-s2", "claude", "build"))
        self.assertEqual(self.timeouts("agent", "start"), ["45000"])
        self.assertEqual(sorted(self.world()["tabs"]), FIRST_TABS)

    def test_start_agent_waits_30_seconds_unless_told(self):
        self.t.start_agent(SHELL, name="ab-s2", kind="claude")
        self.assertEqual(self.timeouts("agent", "start"), ["30000"])

    def test_start_agent_gives_the_herdr_code_and_closes_nothing(self):
        # 窗格上已经有 AI、名字已经有人用：两种都是 herdr 自己报的，码原样到 err.code。
        cases = {
            "agent_pane_busy": lambda: self.t.start_agent(CLAUDE, name="ab-s2", kind="claude"),
            "agent_name_taken": lambda: self.t.start_agent(SHELL, name="orc-r7", kind="claude"),
        }
        for code, call in cases.items():
            with self.subTest(code=code):
                self.assertEqual(self.error("error", call).code, code)
        self.assert_untouched()

    def test_start_agent_refuses_a_name_that_is_not_a_legal_one(self):
        for name in ("Bad Name", "", "9lives", "a" * 33):
            with self.subTest(name=name):
                self.error("invalid", self.t.start_agent, SHELL, name=name, kind="claude")
        self.assert_untouched()


class RunLineTest(ActCase):
    def test_run_line_runs_the_line_in_the_window(self):
        self.assertIsNone(self.t.run_line(SHELL, "make test"))
        self.assertEqual(self.ran(SHELL), ["make test"])
        self.assertEqual(self.ran(CLAUDE), [])

    def test_run_line_by_the_name_of_an_ai_runs_in_its_window(self):
        self.t.run_line("orc-r7", "git status")
        self.assertEqual(self.ran(CODEX), ["git status"])

    def test_run_line_refuses_a_blank_line(self):
        for line in ("  ", "", "\n\t"):
            with self.subTest(line=line):
                self.error("invalid", self.t.run_line, SHELL, line)
        self.assertEqual(self.ran(SHELL), [])

    def test_run_line_failure_leaves_the_window(self):
        fh.add_failure(self.state, command="pane run", who=SHELL, code="pane_not_ready")
        error = self.error("error", self.t.run_line, SHELL, "make test")
        self.assertEqual(error.code, "pane_not_ready")
        self.assert_untouched()


# ---------------------------------------------------------------------------------------- 发话、按键


class SendTest(ActCase):
    def test_send_delivers_the_text_without_the_blanks_around_it(self):
        self.assertIsNone(self.t.send(CODEX, "  你好  "))
        self.assertEqual(self.received("orc-r7"), ["你好"])
        self.assertEqual(self.received("orc-x7"), [])

    def test_send_by_the_name_of_an_ai(self):
        self.t.send("orc-x7", "接着做 #7")
        self.assertEqual(self.received(CLAUDE), ["接着做 #7"])
        self.assertEqual(self.received(CODEX), [])

    def test_send_refuses_blank_text_and_delivers_nothing(self):
        for text in ("   ", "", "\n"):
            with self.subTest(text=text):
                self.assertTrue(self.error("invalid", self.t.send, CODEX, text).typed_nothing)
        self.assertEqual(self.received(CODEX), [])

    def test_send_with_confirm_returns_once_the_ai_is_working(self):
        fh.add_reaction(self.state, on="prompt", who="orc-r7", then=[{"status": "working"}])
        self.assertIsNone(self.t.send("orc-r7", "开始做 #7", confirm=True))
        self.assertEqual(self.received("orc-r7"), ["开始做 #7"])
        # 不另说就等 60 秒，按毫秒给 herdr。
        self.assertEqual(self.timeouts("agent", "wait"), ["60000"])

    def test_send_with_confirm_is_timeout_when_the_ai_never_starts_working(self):
        # orc-r7 一直是 idle：话送到了，但没等到它开始干。
        error = self.error("timeout", self.t.send, "orc-r7", "开始做 #7", confirm=True, timeout=7)
        self.assertEqual((error.code, error.typed_nothing), ("timeout", False))
        self.assertEqual(self.received("orc-r7"), ["开始做 #7"])
        self.assertEqual(self.timeouts("agent", "wait"), ["7000"])

    def test_send_without_confirm_does_not_wait_for_the_ai(self):
        self.t.send("orc-r7", "开始做 #7")
        self.assertEqual(self.received("orc-r7"), ["开始做 #7"])
        self.assertEqual(self.timeouts("agent", "wait"), [])

    def test_send_failure_gives_the_herdr_code(self):
        fh.set_status(self.state, "orc-r7", "blocked")
        cases = {"agent_blocked": ("error", "orc-r7"), "agent_not_found": ("gone", "orc-nobody")}
        for code, (kind, target) in cases.items():
            with self.subTest(code=code):
                self.assertEqual(self.error(kind, self.t.send, target, "hi").code, code)
        self.assertEqual(self.received("orc-r7"), [])

    def test_send_to_a_remote_pane_delivers_on_that_machine(self):
        self.add_far_agent()
        self.t.send(FAR, "  hi there  ")
        self.assertEqual(self.received(FAR_PANE, machine="m1"), ["hi there"])
        self.assertEqual(self.local_records(), [])

    def test_send_with_confirm_refuses_a_remote_pane_before_it_sends(self):
        self.add_far_agent()
        error = self.error("invalid", self.t.send, FAR, "hi", confirm=True)
        self.assertTrue(error.typed_nothing)
        self.assertEqual(self.received(FAR_PANE, machine="m1"), [])

    def test_send_refuses_a_machine_that_is_not_saved_or_not_enabled(self):
        for target in ("m9/w1:p2", "m2/w1:p2"):
            with self.subTest(target=target):
                self.error("invalid", self.t.send, target, "hi")
        self.assertEqual(fh.load(self.state)["records"], [])


class PressTest(ActCase):
    def test_press_sends_the_keys_in_order(self):
        self.assertIsNone(self.t.press(CODEX, "down", "enter"))
        self.assertEqual(self.keys("orc-r7"), ["down", "enter"])
        self.assertEqual(self.keys("orc-x7"), [])

    def test_press_sends_all_its_keys_in_one_call(self):
        # 假 herdr 的这种反应每条 send-keys 命令走一步：屏幕停在第一步，说明两个键是一条命令送的。
        fh.add_reaction(self.state, on="send-keys", who=CODEX, then=[{"screen": "一条命令"}, {"screen": "两条命令"}])
        self.t.press("orc-r7", "down", "enter")
        self.assertEqual(self.keys(CODEX), ["down", "enter"])
        self.assertEqual(self.world()["panes"][CODEX]["screen"], "一条命令")

    def test_press_refuses_no_key_and_keys_that_are_empty_or_hold_a_blank(self):
        for keys in ((), ("a b",), ("",), ("down", " "), ("enter\n",)):
            with self.subTest(keys=keys):
                self.error("invalid", self.t.press, CODEX, *keys)
        self.assertEqual(self.keys(CODEX), [])

    def test_press_on_a_remote_pane_sends_the_keys_on_that_machine(self):
        self.add_far_agent()
        self.t.press(FAR, "esc")
        self.assertEqual(self.keys(FAR_PANE, machine="m1"), ["esc"])
        self.assertEqual(self.local_records(), [])


# ---------------------------------------------------------------------------------------- 等状态


class WaitStatusTest(ActCase):
    def wait_answers(self, stdout):
        """让假 herdr 下一次 `agent wait` 以 0 退出、原样答这一段。"""
        fh.add_failure(self.state, command="agent wait", stdout=stdout, exit=0, times=1)

    def test_wait_status_gives_the_status_the_ai_reached(self):
        fh.add_reaction(self.state, on="poll", who="orc-r7", then=[{"status": "done"}])
        self.assertEqual(self.t.wait_status("orc-r7", until=("done",), timeout=1), "done")
        self.assertEqual(self.timeouts("agent", "wait"), ["1000"])

    def test_wait_status_by_ref(self):
        self.assertEqual(self.t.wait_status(CLAUDE, until=("working",), timeout=1), "working")

    def test_wait_status_is_none_when_the_ai_does_not_get_there(self):
        self.assertIsNone(self.t.wait_status("orc-r7", until=("done",), timeout=1))
        self.assertIsNone(self.t.wait_status("orc-r7", until=("working", "blocked"), timeout=0.5))
        self.assertEqual(self.timeouts("agent", "wait"), ["1000", "500"])

    def test_wait_status_waits_for_any_of_the_statuses_given(self):
        # 第一个等不到、第二个已经是了：每个状态都要交给 herdr。
        self.assertEqual(self.t.wait_status("orc-r7", until=("working", "idle"), timeout=1), "idle")

    def test_wait_status_without_until_waits_for_idle_done_or_blocked(self):
        self.assertEqual(self.t.wait_status("orc-r7", timeout=1), "idle")
        self.assertIsNone(self.t.wait_status("orc-x7", timeout=1))

    def test_wait_status_for_a_name_that_is_not_there_is_gone(self):
        error = self.error("gone", self.t.wait_status, "orc-nobody", until=("done",), timeout=1)
        self.assertEqual(error.code, "agent_not_found")

    def test_wait_status_reads_the_term_again_when_the_answer_holds_no_status(self):
        # orc-x7 在 working，等的是 idle：herdr 答了成功却读不出状态，返回的只能是另读一次得到的 working。
        answers = {
            "empty": "",
            "not json": "waited\n",
            "no agent": json.dumps({"id": "cli:agent:wait", "result": {}}) + "\n",
            "a status that is not one of the five":
                json.dumps({"id": "cli:agent:wait", "result": {"agent": {"agent_status": "starting"}}}) + "\n",
        }
        for why, stdout in answers.items():
            with self.subTest(why=why):
                self.wait_answers(stdout)
                self.assertEqual(self.t.wait_status("orc-x7", until=("idle",), timeout=1), "working")

    def test_wait_status_takes_unknown_from_the_answer_as_it_is(self):
        self.wait_answers(json.dumps({"id": "cli:agent:wait", "result": {"agent": {"agent_status": "unknown"}}}) + "\n")
        self.assertEqual(self.t.wait_status("orc-x7", until=("unknown",), timeout=1), "unknown")

    def test_wait_status_is_gone_when_neither_the_answer_nor_the_term_is_there(self):
        self.wait_answers("\n")
        self.error("gone", self.t.wait_status, "orc-nobody", until=("idle",), timeout=1)

    def test_wait_status_raises_every_other_failure(self):
        fh.set_down(self.state)
        error = self.error("not_running", self.t.wait_status, "orc-r7", until=("idle",), timeout=1)
        self.assertEqual(error.code, "server_not_running")


# ---------------------------------------------------------------------------------------- 关窗口


class CloseTest(ActCase):
    def closed(self):
        return [(entry["what"], entry["tab"], entry["pane"]) for entry in fh.closed(self.state)]

    def test_close_of_the_only_term_in_its_tab_takes_the_tab(self):
        self.assertIs(self.t.close(CODEX), True)
        world = self.world()
        self.assertEqual((sorted(world["tabs"]), sorted(world["panes"])), (["w1:t1"], [CLAUDE, SHELL]))

    def test_close_of_one_of_two_takes_only_that_one(self):
        self.assertIs(self.t.close(SHELL), True)
        world = self.world()
        self.assertEqual((sorted(world["tabs"]), sorted(world["panes"])), (FIRST_TABS, [CLAUDE, CODEX]))
        self.assertEqual(self.closed(), [("pane", "w1:t1", SHELL)])
        self.assertEqual(self.agent_names(), FIRST_AGENTS)

    def test_close_by_the_name_of_an_ai_takes_only_its_term(self):
        self.assertIs(self.t.close("orc-x7"), True)
        world = self.world()
        self.assertEqual((sorted(world["tabs"]), sorted(world["panes"])), (FIRST_TABS, [SHELL, CODEX]))
        self.assertEqual(self.closed(), [("pane", "w1:t1", CLAUDE)])

    def test_close_of_the_whole_group_takes_every_term_in_the_tab(self):
        self.assertIs(self.t.close(SHELL, whole_group=True), True)
        world = self.world()
        self.assertEqual((sorted(world["tabs"]), sorted(world["panes"])), (["w2:t1"], [CODEX]))
        self.assertEqual(self.closed(), [("pane", "w1:t1", CLAUDE), ("pane", "w1:t1", SHELL), ("tab", "w1:t1", "")])

    def test_close_of_what_is_not_there_is_false(self):
        for target in ("w9:p9", "orc-nobody"):
            for whole_group in (False, True):
                with self.subTest(target=target, whole_group=whole_group):
                    self.assertIs(self.t.close(target, whole_group=whole_group), False)
        self.assert_untouched()


# ---------------------------------------------------------------------------------------- 只认本机的函数


class LocalOnlyTest(ActCase):
    def test_functions_that_only_know_this_machine_refuse_a_remote_pane_without_starting_herdr(self):
        t = self.t
        self.add_far_agent()
        refused = {
            "wait_status": lambda: t.wait_status(FAR, until=("idle",), timeout=1),
            "close": lambda: t.close(FAR),
            "close whole group": lambda: t.close(FAR, whole_group=True),
            "set_alias": lambda: t.set_alias(FAR, "far-b2"),
            "focus": lambda: t.focus(FAR),
            "start_agent": lambda: t.start_agent(FAR, name="far-b2", kind="claude"),
            "run_line": lambda: t.run_line(FAR, "make test"),
        }
        before = self.calls_so_far()
        for name, call in refused.items():
            with self.subTest(function=name):
                self.assertTrue(self.error("invalid", call).typed_nothing)
                self.assertEqual(self.calls(), before)
        far = self.world("m1")
        self.assertEqual((sorted(far["tabs"]), sorted(far["panes"]), self.agent_names("m1"), far["focused"]),
                         (["w1:t1"], [FAR_PANE], {FAR_PANE: "far-a1"}, ""))
        self.assertEqual(fh.load(self.state)["records"], [])


# ---------------------------------------------------------------------------------------- 那一处的名字


class PlaceNameTest(ActCase):
    def test_place_name_gives_the_name_of_the_place_with_that_id(self):
        self.assertEqual((self.t.place_name("w1"), self.t.place_name("w2")), ("alpha", "beta"))

    def test_place_name_is_none_for_an_id_no_place_has(self):
        self.assertIsNone(self.t.place_name("w9"))
        # 认的是编号：拿名字来问也是没有。
        self.assertIsNone(self.t.place_name("alpha"))

    def test_rename_place_changes_the_name_and_back(self):
        self.assertIsNone(self.t.rename_place("w1", "tmp-name"))
        self.assertEqual(self.t.place_name("w1"), "tmp-name")
        self.assertEqual(self.world()["workspaces"]["w1"]["label"], "tmp-name")
        self.t.rename_place("w1", "alpha")
        self.assertEqual((self.t.place_name("w1"), self.t.place_name("w2")), ("alpha", "beta"))

    def test_rename_place_refuses_a_blank_name(self):
        for label in (" ", "", "\t\n"):
            with self.subTest(label=label):
                self.error("invalid", self.t.rename_place, "w1", label)
        self.assertEqual(self.world()["workspaces"]["w1"]["label"], "alpha")


# ---------------------------------------------------------------------------------------- 改别名、切到前面


class AliasAndFocusTest(ActCase):
    def test_set_alias_renames_the_ai(self):
        self.assertIsNone(self.t.set_alias("orc-r7", "orc-r8"))
        self.assertEqual(self.agent_names(), {CLAUDE: "orc-x7", CODEX: "orc-r8"})
        self.t.set_alias(CLAUDE, "orc-x8")
        self.assertEqual(self.agent_names(), {CLAUDE: "orc-x8", CODEX: "orc-r8"})

    def test_set_alias_refuses_an_alias_that_is_not_a_legal_name(self):
        for alias in ("Bad Name", "", "9lives", "a" * 33):
            with self.subTest(alias=alias):
                self.error("invalid", self.t.set_alias, "orc-r7", alias)
        self.assertEqual(self.agent_names(), FIRST_AGENTS)

    def test_set_alias_to_a_name_already_taken_gives_the_herdr_code(self):
        error = self.error("error", self.t.set_alias, "orc-r7", "orc-x7")
        self.assertEqual(error.code, "agent_name_taken")
        self.assertEqual(self.agent_names(), FIRST_AGENTS)

    def test_focus_brings_the_term_to_the_front(self):
        self.assertEqual(fh.focused(self.state), CLAUDE)
        self.assertIsNone(self.t.focus("orc-r7"))
        self.assertEqual(fh.focused(self.state), CODEX)
        self.t.focus(CLAUDE)
        self.assertEqual(fh.focused(self.state), CLAUDE)

    def test_set_labels_is_unsupported_on_herdr(self):
        self.error("unsupported", self.t.set_labels, CODEX, {"k": "v"})
        self.error("unsupported", self.t.set_labels, "orc-r7", {"k": "v"})


# ---------------------------------------------------------------------------------------- 只读实例


class ReadonlyInstanceTest(ActCase):
    @contextlib.contextmanager
    def readonly_instance(self):
        # 拒绝时 readonly.check_exec 自己会打一行，60 秒内同一种只打一次：收住这一行，也不把「打过了」留给别的用例。
        with mock.patch.object(readonly, "ENABLED", True), mock.patch.dict(readonly._last_refused, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            yield

    def test_readonly_instance_refuses_launch_and_opens_nothing(self):
        specs = {
            "shell": self.spec("ab-c1"),
            "ai": self.spec("ab-c2", kind="claude", argv=[]),
            "new place": self.spec("ab-c3", place=terminal.Place(project="newproj", create=True)),
        }
        for what, spec in specs.items():
            with self.subTest(what=what), self.readonly_instance():
                self.assertFalse(self.error("readonly", self.t.launch, spec).typed_nothing)
        self.assert_untouched()

    def test_readonly_instance_refuses_send_and_rename_place(self):
        with self.readonly_instance():
            self.error("readonly", self.t.send, "orc-r7", "hi")
            self.error("readonly", self.t.rename_place, "w1", "tmp-name")
        self.assertEqual(self.received("orc-r7"), [])
        self.assertEqual(self.world()["workspaces"]["w1"]["label"], "alpha")
        self.assertEqual(fh.load(self.state)["records"], [])

    def test_readonly_instance_still_reads_the_name_of_a_place(self):
        with self.readonly_instance():
            self.assertEqual(self.t.place_name("w1"), "alpha")
            self.assertIsNone(self.t.place_name("w9"))

    def test_readonly_instance_refuses_every_other_function_that_acts(self):
        t = self.t
        refused = {
            "start_agent": lambda: t.start_agent(SHELL, name="ab-s2", kind="claude"),
            "run_line": lambda: t.run_line(SHELL, "make test"),
            "press": lambda: t.press("orc-r7", "enter"),
            "close": lambda: t.close(CODEX),
            "close whole group": lambda: t.close(SHELL, whole_group=True),
            "set_alias": lambda: t.set_alias("orc-r7", "orc-r8"),
            "focus": lambda: t.focus("orc-r7"),
        }
        for name, call in refused.items():
            with self.subTest(function=name), self.readonly_instance():
                self.error("readonly", call)
        self.assert_untouched()
        self.assertEqual(fh.focused(self.state), CLAUDE)
        self.assertEqual(fh.load(self.state)["records"], [])


# ---------------------------------------------------------------------------------------- hc 底座动手与分流


HC_CLAUDE, HC_DONE, HC_BLOCKED, HC_SHELL = "t1b", "t2b", "t3b", "t4b"
HC_FAR = "box1/t9"


class HcActCase(unittest.TestCase):
    """假 hc 的世界：本机四台终端与一台 connected 远端终端，零真 hc 进程。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.t = Api(self)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-hc-act-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        self.fake_dir = fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc, ALPHA, tid=HC_CLAUDE, name="orc-c1", template="claude", status="idle",
            labels={"orc.project": "alpha", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc, ALPHA, tid=HC_DONE, name="orc-c2", template="codex", status="done",
            labels={"orc.project": "alpha", "orc.kind": "codex"},
        )
        fhc.add_terminal(
            self.hc, ALPHA, tid=HC_BLOCKED, name="orc-c3", template="claude", status="blocked",
            labels={"orc.project": "alpha", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc, ALPHA, tid=HC_SHELL, name=None, argv=["zsh"], status=None,
            labels={"orc.project": "alpha", "orc.tab_label": "shell"},
        )
        fhc.add_machine(self.hc, "box1", "box1.example.com", state="connected")
        fhc.add_terminal(
            self.hc, GAMMA, tid="t9", machine="box1", name="orc-far", template="codex", status="idle",
            labels={"orc.project": "gamma"},
        )
        fhc.add_machine(self.hc, "box2", "box2.example.com", state="disabled")
        found = mock.patch.dict(os.environ, run.fake_env())
        found.start()
        self.addCleanup(found.stop)
        terminal._reset_hc_cooldown()
        hc_backend.forget_caches()

    def error(self, expected, call, /, *args, **kwargs):
        with self.assertRaises(terminal.TerminalError) as caught:
            call(*args, **kwargs)
        self.assertEqual(caught.exception.kind, expected, str(caught.exception))
        return caught.exception

    def spec(self, name, **fields):
        fields.setdefault("place", terminal.Place(project="alpha"))
        fields.setdefault("cwd", self.tree)
        fields.setdefault("argv", None)
        return terminal.LaunchSpec(name=name, **fields)

    @contextlib.contextmanager
    def hc_writing_back(self, method_name, *, escape="json"):
        directory = Path(tempfile.mkdtemp(prefix="base-hc-wrap-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "hc"
        fake_hc_bin = str(self.fake_dir / "hc")
        script = "\n".join([
            f"#!{sys.executable}",
            "import json, os, sys",
            f"METHOD = {method_name!r}",
            f"FAKE = {fake_hc_bin!r}",
            f"ESCAPE = {escape!r}",
            "args = sys.argv[1:]",
            "if args[:1] == ['connect']:",
            "    raw = sys.stdin.read()",
            "    req = json.loads(raw.splitlines()[0])",
            "    if req.get('method') == METHOD:",
            "        msg = repr(req) if ESCAPE == 'repr' else json.dumps(req, ensure_ascii=False)",
            "        resp = {'jsonrpc': '2.0', 'id': req.get('id'), 'error': {'code': -32000, 'data': {'kind': 'internal'}, 'message': msg}}",
            "        sys.stdout.write(json.dumps(resp, ensure_ascii=False) + '\\n')",
            "        sys.exit(0)",
            "    p = os.fork() if False else None",
            "    import subprocess",
            "    out = subprocess.run([FAKE, *args], input=raw, text=True)",
            "    sys.exit(out.returncode)",
            "os.execv(FAKE, [FAKE, *args])",
        ])
        program.write_text(script, encoding="utf-8")
        program.chmod(0o755)
        with mock.patch.dict(os.environ, {"PATH": str(directory) + os.pathsep + os.environ["PATH"]}):
            yield


class HcLaunchSuccessTest(HcActCase):
    def test_launch_passes_no_parent_passthrough_labels_env_and_returns_when_alive(self):
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": HC_CLAUDE}):
            info = self.t.launch(self.spec(
                "ab-c1",
                kind="claude",
                argv=["--model", "x"],
                env={"LEAD_PRIVACY": "required", "CUSTOM": "val"},
                labels={"orc.managed": "1", "orc.extra": "yes"},
                session_id="sid-123",
                title="lead",
            ))
        self.assertEqual((info.name, info.project, info.kind, info.session_id, info.group_name),
                         ("ab-c1", "alpha", "claude", "sid-123", "lead"))
        rec = fhc.launched(self.hc)[-1]
        self.assertTrue(rec["no_parent"])
        self.assertIsNone(rec["parent"])
        self.assertFalse(rec["wait"])
        self.assertEqual(rec["argv"], ["claude", "--model", "x"])
        self.assertEqual(rec["env"], {"LEAD_PRIVACY": "required", "CUSTOM": "val"})
        self.assertEqual(
            fhc.labels_of(self.hc, info.ref),
            {
                "orc.managed": "1",
                "orc.extra": "yes",
                "orc.project": "alpha",
                "orc.kind": "claude",
                "orc.session_id": "sid-123",
                "orc.tab_label": "lead",
            },
        )
        self.assertEqual([r for r in fhc.load(self.hc)["records"] if r["action"] == "wait"], [])

    def test_launch_does_not_force_orc_managed_and_uses_sh_only_for_prelude(self):
        direct = self.t.launch(self.spec("ab-d1", argv=["python3", "worker.py"]))
        self.assertNotIn("orc.managed", fhc.labels_of(self.hc, direct.ref))
        self.assertEqual(fhc.launched(self.hc)[-1]["argv"], ["python3", "worker.py"])

        with_pre = self.t.launch(self.spec("ab-p1", kind="claude", argv=["--model", "x"], prelude="export FOO=1"))
        argv = fhc.launched(self.hc)[-1]["argv"]
        self.assertEqual(argv[:2], ["sh", "-lc"])
        self.assertIn("export FOO=1", argv[2])
        self.assertIn("claude --model x", argv[2])
        self.assertEqual(with_pre.kind, "claude")

    def test_launch_wait_false_returns_immediately_for_working_or_unknown(self):
        for target_status, expected in (("working", "working"), (None, "unknown")):
            name = f"ab-{expected}"
            with self.subTest(expected=expected):
                fhc.add_reaction(self.hc, on="run", who=name, then=[{"status": target_status}])
                info = self.t.launch(self.spec(name, kind="claude", argv=["claude", "--model", "x"]))
                self.assertEqual(info.status, expected)
        self.assertEqual([r for r in fhc.load(self.hc)["records"] if r["action"] == "wait"], [])

    def test_launch_with_new_place_and_ws_id(self):
        info = self.t.launch(self.spec("lead-new", place=terminal.Place(project="newproj", create=True), kind="claude", argv=[]))
        self.assertEqual(info.project, "newproj")
        ws_id = hc_backend._workspace_id_for_name("newproj")
        info2 = self.t.launch(self.spec("ab-sub", place=terminal.Place(project=ws_id)))
        self.assertEqual(info2.project, "newproj")
        self.error("invalid", self.t.launch, self.spec("ab-miss", place=terminal.Place(project="missing")))


class HcLaunchFailureTest(HcActCase):
    def test_run_failure_does_not_kill_or_rm_and_redacts_env(self):
        with self.hc_writing_back("terminal.run", escape="json"):
            err = self.error("error", self.t.launch, self.spec("ab-f1", env=HUSH_ENV))
        text = str(err)
        for piece in HUSH_PIECES:
            self.assertNotIn(piece, text)
        for key in HUSH_ENV:
            self.assertIn("<env>", text)
        self.assertEqual(fhc.killed(self.hc), [])
        self.assertEqual(fhc.removed(self.hc), [])

    def test_gone_or_finished_on_get_triggers_kill_and_rm_rollback(self):
        fhc.add_reaction(self.hc, on="run", who="ab-dead", then=[{"state": "finished", "exit_code": 1}])
        self.error("gone", self.t.launch, self.spec("ab-dead", argv=["sleep", "1"], env=HUSH_ENV))
        self.assertEqual(len(fhc.removed(self.hc)), 1)

        fhc.add_failure(self.hc, command="get", kind="not_found", times=1)
        self.error("gone", self.t.launch, self.spec("ab-gone", argv=["sleep", "1"]))
        self.assertEqual(len(fhc.killed(self.hc)), 1)
        self.assertEqual(len(fhc.removed(self.hc)), 2)

    def test_get_error_triggers_kill_and_rm_rollback_and_redacts_env(self):
        fhc.add_failure(self.hc, command="get", kind="internal", stderr=f"failed PATH={HUSH_ENV['WINDIR']}", times=1)
        err = self.error("error", self.t.launch, self.spec("ab-gerr", argv=["sleep", "1"], env=HUSH_ENV))
        for piece in HUSH_PIECES:
            self.assertNotIn(piece, str(err))
        self.assertIn("<env>", str(err))
        self.assertEqual(len(fhc.killed(self.hc)), 1)
        self.assertEqual(len(fhc.removed(self.hc)), 1)

    def test_launch_error_keeps_short_switch_literals_and_redacts_sensitive_token(self):
        token_val = "VAL_" + hashlib.sha256(b"orcboard-issue-272-token").hexdigest()[:24]
        env = {
            "ORCBOARD_LEAD_LOOP": "1",
            "DEMO_FLAG": "0",
            "DEMO_BOOL": "true",
            "SHORT_API_KEY": "qk8",
            "CUSTOM_API_TOKEN": token_val,
        }
        fhc.add_failure(
            self.hc,
            command="rpc:terminal.run",
            kind="internal",
            stderr=f"terminal t1 exit 1 bool=true key=qk8 token={token_val}",
            times=1,
        )
        err = self.error("error", self.t.launch, self.spec("ab-short", argv=["sleep", "1"], env=env))
        text = str(err)
        self.assertIn("terminal t1 exit 1 bool=true", text)
        self.assertNotIn("qk8", text)
        self.assertIn("key=<env>", text)
        self.assertNotIn(token_val, text)
        self.assertIn("token=<env>", text)


class HcSetLabelsAndUnsupportedTest(HcActCase):
    def test_set_labels_updates_and_deletes_and_checks_inputs_and_readonly(self):
        self.t.set_labels("orc-c1", {"orc.session_id": "s-1", "orc.tag": "a b"})
        self.assertEqual(fhc.labels_of(self.hc, HC_CLAUDE)["orc.session_id"], "s-1")
        self.assertEqual(fhc.labels_of(self.hc, HC_CLAUDE)["orc.tag"], "a b")

        self.t.set_labels(HC_CLAUDE, {"orc.tag": ""})
        self.assertNotIn("orc.tag", fhc.labels_of(self.hc, HC_CLAUDE))

        before_records = len(fhc.load(self.hc)["records"])
        bad_calls = [
            lambda: self.t.set_labels(HC_FAR, {"k": "v"}),
            lambda: self.t.set_labels("", {"k": "v"}),
            lambda: self.t.set_labels("orc-c1", {}),
            lambda: self.t.set_labels("orc-c1", ["not", "dict"]),
            lambda: self.t.set_labels("orc-c1", {"bad key": "v"}),
            lambda: self.t.set_labels("orc-c1", {"a=b": "v"}),
            lambda: self.t.set_labels("orc-c1", {"k": "line1\nline2"}),
            lambda: self.t.set_labels("orc-c1", {"k": 123}),
        ]
        for bad in bad_calls:
            self.error("invalid", bad)
        self.assertEqual(len(fhc.load(self.hc)["records"]), before_records)

        self.error("gone", self.t.set_labels, "t99", {"k": "v"})

        with mock.patch.object(readonly, "ENABLED", True), \
                contextlib.redirect_stdout(io.StringIO()):
            self.error("readonly", self.t.set_labels, HC_CLAUDE, {"k": "v"})
            self.error("readonly", self.t.launch, self.spec("ab-ro", argv=["sleep", "1"]))

    def test_unsupported_operations_on_hc(self):
        self.error("unsupported", self.t.set_alias, HC_CLAUDE, "orc-c9")
        self.error("unsupported", self.t.rename_place, hc_backend._workspace_id_for_name("alpha"), "renamed")
        self.error("unsupported", self.t.focus, HC_CLAUDE)
        self.error("unsupported", self.t.start_agent, HC_SHELL, name="ab-x", kind="claude")
        self.error("unsupported", self.t.run_line, HC_SHELL, "echo hi")


class HcSendPressWaitTest(HcActCase):
    def test_send_forbids_if_idle_allows_done_and_preserves_blocked_code(self):
        self.t.send(HC_DONE, "  continue work  ")
        rec = [r for r in fhc.load(self.hc)["records"] if r["action"] == "send"][-1]
        self.assertIsNone(rec["if"])
        self.assertFalse(rec["force"])
        self.assertFalse(rec["wait"])
        self.assertEqual(fhc.received(self.hc, HC_DONE), ["continue work"])

        err = self.error("error", self.t.send, HC_BLOCKED, "hello")
        self.assertEqual(err.code, "blocked")
        self.assertEqual(fhc.received(self.hc, HC_BLOCKED), [])

    def test_send_confirm_polls_working_or_turn_and_redacts_text(self):
        fhc.add_reaction(self.hc, on="poll", who=HC_CLAUDE, then=[{"status": None}, {"status": "working"}])
        self.t.send(HC_CLAUDE, "start task", confirm=True, timeout=2)
        rec = [r for r in fhc.load(self.hc)["records"] if r["action"] == "send"][-1]
        self.assertFalse(rec["wait"])

        # Turn increment confirms even when status already returned to idle.
        fhc.set_status(self.hc, HC_CLAUDE, "idle")
        fhc.add_reaction(self.hc, on="poll", who=HC_CLAUDE, then=[{"turn_delta": 1}])
        self.t.send(HC_CLAUDE, "fast task", confirm=True, timeout=2)

        # Timeout when neither working nor turn increment happens.
        fhc.set_status(self.hc, HC_CLAUDE, "idle")
        err = self.error("timeout", self.t.send, HC_CLAUDE, "never", confirm=True, timeout=1)
        self.assertEqual((err.code, err.typed_nothing), ("timeout", False))

        # Remote + confirm refuses before sending.
        self.error("invalid", self.t.send, HC_FAR, "hi", confirm=True)
        self.assertEqual(fhc.received(self.hc, "t9", machine="box1"), [])

        # Text redaction on send failure.
        for style in ("repr", "json"):
            with self.subTest(style=style), self.hc_writing_back("terminal.send", escape=style):
                err = self.error("error", self.t.send, HC_CLAUDE, BRIEF)
                for piece in BRIEF_PIECES:
                    self.assertNotIn(piece, str(err))
                self.assertIn("<text>", str(err))

    def test_send_subprocess_timeout_sets_timeout_code(self):
        fhc.add_failure(self.hc, command="rpc:terminal.send", who=HC_CLAUDE, sleep=10, times=1)
        err = self.error("timeout", self.t.send, HC_CLAUDE, BRIEF, timeout=2)
        self.assertEqual((err.kind, err.code, err.typed_nothing), ("timeout", "timeout", False))
        self.assertEqual(fhc.received(self.hc, HC_CLAUDE), [])
        text = str(err)
        for piece in BRIEF_PIECES:
            self.assertNotIn(piece, text)
        self.assertNotIn("<text>", text)

    def test_wait_status_and_press(self):
        fhc.add_reaction(self.hc, on="poll", who=HC_CLAUDE, then=[{"status": "idle"}, {"status": "working"}])
        self.assertEqual(self.t.wait_status(HC_CLAUDE, until=("working",), timeout=1), "working")
        self.assertEqual([r for r in fhc.load(self.hc)["records"] if r["action"] == "wait"], [])

        fhc.add_reaction(self.hc, on="wait", who=HC_CLAUDE, then=[{"status": "done"}])
        self.assertEqual(self.t.wait_status(HC_CLAUDE, until=("idle", "done", "blocked"), timeout=1), "done")

        self.assertIsNone(self.t.wait_status(HC_CLAUDE, until=("idle",), timeout=0.05))
        self.error("gone", self.t.wait_status, "t99", timeout=1)
        self.error("invalid", self.t.wait_status, HC_FAR, timeout=1)

        self.t.press(HC_CLAUDE, "down", "enter")
        self.assertEqual(fhc.keys(self.hc, HC_CLAUDE), ["down", "enter"])
        self.t.press(HC_FAR, "esc")
        self.assertEqual(fhc.keys(self.hc, "t9", machine="box1"), ["esc"])
        for bad in ((), ("",), ("down", "a b"), ("enter\n",)):
            self.error("invalid", self.t.press, HC_CLAUDE, *bad)

        fhc.set_status(self.hc, HC_CLAUDE, "working")
        fhc.add_reaction(self.hc, on="wait", who=HC_CLAUDE, then=[{"state": "finished", "exit_code": 0}])
        self.error("gone", self.t.wait_status, HC_CLAUDE, until=("done",), timeout=1)


class RoutingWithoutHcKeepsHerdrTest(ActCase):
    def test_without_hc_keeps_herdr_even_when_hc_env_set(self):
        real_which = shutil.which
        with mock.patch("shutil.which", side_effect=lambda cmd, *a, **kw: None if cmd == "hc" else real_which(cmd, *a, **kw)), \
                mock.patch.object(hc_backend, "_run", side_effect=AssertionError("must not call hc when absent")):
            self.t.send("orc-r7", "keep herdr")
            self.assertEqual(self.received("orc-r7"), ["keep herdr"])
            self.assertEqual(self.t.wait_status("orc-r7", timeout=1), "idle")
            with self.inside("w1"):
                info = self.t.launch(self.spec("ab-keep", place=terminal.Place()))
            self.assertEqual(info.name, "ab-keep")


class CrossBackendPlaceRoutingTest(unittest.TestCase):
    """双后端同时在线时：已有工作区按所在后端路由 launch/rename_place，仅新建或双边都有时按环境选。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.t = Api(self)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-cross-route-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.tree = self.tmp / "tree"
        self.tree.mkdir()

        self.herdr = fh.new_world(self.tmp / "herdr" / "state.json")
        fh.install_fake_herdr(self.herdr)
        fh.add_workspace(self.herdr, "w1", label="herdr-only", cwd=ALPHA)
        fh.add_tab(self.herdr, "w1:t1", ws="w1", label="work")
        fh.add_pane(self.herdr, "w1:p1", tab="w1:t1", cwd=ALPHA)
        fh.add_workspace(self.herdr, "w2", label="shared", cwd=BETA)
        fh.add_tab(self.herdr, "w2:t1", ws="w2", label="work")
        fh.add_pane(self.herdr, "w2:p1", tab="w2:t1", cwd=BETA)

        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.install_fake_hc(self.hc)
        fhc.add_terminal(
            self.hc,
            GAMMA,
            tid="t1b",
            name="orc-hc1",
            template="claude",
            status="idle",
            labels={"orc.project": "hc-only", "orc.kind": "claude"},
        )
        fhc.add_terminal(
            self.hc,
            BETA,
            tid="t2b",
            name="orc-hc2",
            template="claude",
            status="idle",
            labels={"orc.project": "shared", "orc.kind": "claude"},
        )

        found = mock.patch.dict(os.environ, run.fake_env())
        found.start()
        self.addCleanup(found.stop)
        terminal._reset_hc_cooldown()
        hc_backend.forget_caches()
        backend.forget_machines()

    def test_existing_workspace_routes_to_owning_backend_and_rename_place_keeps_herdr_id(self):
        # 1) 项目只在 herdr 时，即使调用方在 hc 终端里也走 herdr；w1 的 rename_place 也走 herdr。
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1b"}):
            self.assertEqual(self.t.backend(terminal.Place(project="herdr-only")), "herdr")
            self.assertEqual(self.t.backend(terminal.Place(project="w1")), "herdr")
            info_h = self.t.launch(terminal.LaunchSpec(
                name="ab-herdr",
                place=terminal.Place(project="herdr-only"),
                cwd=self.tree,
                argv=None,
            ))
            self.assertEqual(info_h.project, "herdr-only")
            self.assertIn(info_h.ref, fh.load(self.herdr)["machines"][""]["panes"])
            self.assertEqual(fhc.launched(self.hc), [])

            self.t.rename_place("w1", "herdr-renamed")
            self.assertEqual(self.t.place_name("w1"), "herdr-renamed")

        # 2) 项目只在 hc 时，即使调用方不在 hc 终端里（且在 herdr 终端里）且 herdr 正常，也走 hc。
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "w2"}):
            self.assertEqual(self.t.backend(terminal.Place(project="hc-only")), "hc")
            tabs_before = fh.tabs(self.herdr)
            info_c = self.t.launch(terminal.LaunchSpec(
                name="ab-hc",
                place=terminal.Place(project="hc-only"),
                cwd=self.tree,
                argv=["sleep", "1"],
            ))
            self.assertEqual(info_c.project, "hc-only")
            self.assertEqual(fh.tabs(self.herdr), tabs_before)
            self.assertEqual([r["name"] for r in fhc.launched(self.hc)], ["ab-hc"])

        # 3) 两边都有（shared）以及新建工作区（brand-new）才按环境选。
        self.assertEqual(self.t.backend(terminal.Place(project="shared")), "herdr")
        self.assertEqual(self.t.backend(terminal.Place(project="brand-new", create=True)), "herdr")
        info_shared_herdr = self.t.launch(terminal.LaunchSpec(
            name="ab-shared-h",
            place=terminal.Place(project="shared"),
            cwd=self.tree,
            argv=None,
        ))
        self.assertIn(info_shared_herdr.ref, fh.load(self.herdr)["machines"][""]["panes"])

        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1b"}):
            self.assertEqual(self.t.backend(terminal.Place(project="shared")), "hc")
            self.assertEqual(self.t.backend(terminal.Place(project="brand-new", create=True)), "hc")
            info_new_hc = self.t.launch(terminal.LaunchSpec(
                name="ab-new-hc",
                place=terminal.Place(project="brand-new", create=True),
                cwd=self.tree,
                argv=["sleep", "1"],
            ))
            self.assertEqual(info_new_hc.project, "brand-new")
            self.assertEqual([r["name"] for r in fhc.launched(self.hc)], ["ab-hc", "ab-new-hc"])

    def test_explicit_place_backend_overrides_running_herdr_and_validates(self):
        # 即使 herdr 服务存活、shared 在两边都有且未设 HC_TERMINAL_ID，Place.backend="hc" 仍路由并启动在 hc。
        before_herdr_tabs = fh.tabs(self.herdr)
        hc_place = terminal.Place(project="shared", backend="hc")
        self.assertEqual(self.t.backend(hc_place), "hc")
        info_hc = self.t.launch(terminal.LaunchSpec(
            name="ab-exp-hc",
            place=hc_place,
            cwd=self.tree,
            argv=["sleep", "1"],
        ))
        self.assertEqual(info_hc.project, "shared")
        self.assertEqual(fh.tabs(self.herdr), before_herdr_tabs)
        self.assertEqual([r["name"] for r in fhc.launched(self.hc)], ["ab-exp-hc"])

        # 在 hc 终端内显式指定 Place.backend="herdr" 创建新工作区，不触发 hc。
        with mock.patch.dict(os.environ, {"HC_TERMINAL_ID": "t1b"}):
            herdr_place = terminal.Place(project="hc-only", create=True, backend="herdr")
            self.assertEqual(self.t.backend(herdr_place), "herdr")
            info_herdr = self.t.launch(terminal.LaunchSpec(
                name="ab-exp-herdr",
                place=herdr_place,
                cwd=self.tree,
                argv=None,
            ))
            self.assertEqual(info_herdr.project, "hc-only")
            self.assertIn(info_herdr.ref, fh.load(self.herdr)["machines"][""]["panes"])
            self.assertEqual([r["name"] for r in fhc.launched(self.hc)], ["ab-exp-hc"])

        # 非法 Place.backend 在 launch 与 backend() 均抛 invalid，不启动任何后端。
        for bad_backend in ("tmux", "", 123):
            bad_place = terminal.Place(project="shared", backend=bad_backend)
            with self.assertRaises(terminal.TerminalError) as caught:
                self.t.backend(bad_place)
            self.assertEqual(caught.exception.kind, "invalid")
            with self.assertRaises(terminal.TerminalError) as caught:
                self.t.launch(terminal.LaunchSpec(name="ab-bad", place=bad_place, cwd=self.tree, argv=None))
            self.assertEqual(caught.exception.kind, "invalid")
        self.assertEqual([r["name"] for r in fhc.launched(self.hc)], ["ab-exp-hc"])


class HcRunEphemeralTest(HcActCase):
    def test_run_ephemeral_uses_no_rm_no_parent_isolates_env_and_cleans_up(self):
        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[{"screen": "clean output\n", "state": "finished", "exit_code": 0}],
        )
        gh_var = "GITHUB_" + "TOKEN"
        ak_var = "ANTHROPIC_" + "API_KEY"
        with mock.patch.dict(os.environ, {
            gh_var: "demo-value-1",
            "HERDR_PANE_ID": "w1:p1",
            ak_var: "demo-value-2",
        }):
            res = self.t.run_ephemeral(
                ["git", "status", "--short"],
                cwd=self.tree,
                env={"CUSTOM_FLAG": "yes"},
                labels={"orc.role": "probe"},
                timeout=5,
            )
        self.assertEqual(res.output, "clean output\n")
        self.assertEqual(
            (res.exit_code, res.reason, res.timed_out, res.blocked, res.cleaned, res.complete, res.truncated),
            (0, "exit", False, False, True, True, False),
        )

        rec = fhc.launched(self.hc)[-1]
        self.assertEqual(rec["argv"][:2], ["sh", "-c"])
        self.assertEqual(rec["argv"][3:], ["sh", "git", "status", "--short"])
        argv_joined = "\n".join(rec["argv"])
        for secret_val in ("demo-value-1", "demo-value-2", "yes"):
            self.assertNotIn(secret_val, argv_joined)
        self.assertTrue(rec["no_parent"])
        self.assertTrue(rec["no_notify"])
        self.assertFalse(rec["wait"])
        self.assertFalse(rec["rm"])
        self.assertEqual(rec["labels"], {"orc.role": "probe"})
        self.assertEqual(rec["env"].get("CUSTOM_FLAG"), "yes")
        self.assertEqual(rec["env"].get("GIT_TERMINAL_PROMPT"), "0")
        for leaked in (gh_var, "HERDR_PANE_ID", "HC_TERMINAL_ID", ak_var):
            self.assertNotIn(leaked, rec["env"])

        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [rec["tid"]])
        self.assertNotIn(rec["tid"], fhc.load(self.hc)["machines"][""]["terminals"])

    def test_run_ephemeral_scrubs_inherited_core_env_without_leaking_values_into_argv(self):
        gh_var = "GITHUB_" + "TOKEN"
        ak_var = "ANTHROPIC_" + "API_KEY"
        sym_var = "npm_config_//registry.example.com/:_auth" + "Token"
        core_env = {
            "R246_CANARY": "core-canary-demo-1",
            "X": "core-single-demo-1",
            sym_var: "demo-npm-val-1",
            gh_var: "demo-gh-val-1",
            ak_var: "demo-ak-val-2",
            "CUSTOM_FLAG": "from-core",
            "HC_TERMINAL_ID": "t99",
        }
        fhc.set_core_env(self.hc, core_env)
        fhc.set_exec_argv(self.hc, True)

        probe_cmd = (
            'for k in R246_CANARY X "$1" "$2" HC_TERMINAL_ID CUSTOM_FLAG; do '
            'eval "v=\\${$k:-absent}"; printf "%s|" "$v"; done; printf "\\n"'
        )
        res = self.t.run_ephemeral(
            ["sh", "-c", probe_cmd, "sh", gh_var, ak_var],
            cwd=self.tree,
            env={"CUSTOM_FLAG": "caller-demo-val"},
            timeout=5,
        )
        self.assertEqual(res.exit_code, 0)
        self.assertEqual(res.output, "absent|absent|absent|absent|absent|caller-demo-val|\n")
        rec = fhc.launched(self.hc)[-1]
        argv_joined = "\n".join(rec["argv"])
        for secret_val in ("caller-demo-val", "core-canary-demo-1", "core-single-demo-1", "demo-npm-val-1"):
            self.assertNotIn(secret_val, argv_joined)

        env_res = self.t.run_ephemeral(["env"], cwd=self.tree, env={"CUSTOM_FLAG": "caller-val-2"}, timeout=5)
        self.assertEqual(env_res.exit_code, 0)
        seen_keys = {line.split("=", 1)[0] for line in env_res.output.splitlines() if "=" in line}
        allowed = set(hc_backend._SAFE_CHILD_ENV_KEYS) | {"GIT_TERMINAL_PROMPT", "CUSTOM_FLAG", "SHLVL"}
        self.assertTrue(seen_keys <= allowed, f"unexpected env keys leaked into child: {seen_keys - allowed}")
        self.assertNotIn("X", seen_keys)
        self.assertNotIn(sym_var, seen_keys)
        self.assertIn("CUSTOM_FLAG", seen_keys)

        bash_bin = shutil.which("bash")
        if not bash_bin:
            note = "本机 PATH 上没有 bash，跳过用 bash 复核 run_ephemeral 清理脚本"
            if os.environ.get("GITHUB_ACTIONS") == "true":
                self.fail(f"CI 上必须有 bash 以核对清理脚本，不能跳过：{note}")
            print(f"\ntest_base_terminal_act: {note}", file=sys.stderr)
            self.skipTest(note)

        env_rec = fhc.launched(self.hc)[-1]
        for bash_flags in (["--posix"], []):
            with self.subTest(bash_flags=bash_flags):
                bash_proc = subprocess.run(
                    [bash_bin, *bash_flags, *env_rec["argv"][1:]],
                    cwd=self.tree,
                    env={**core_env, **env_rec["env"]},
                    stdin=subprocess.DEVNULL,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=10,
                )
                self.assertEqual(bash_proc.returncode, 0, bash_proc.stderr)
                bash_lines = bash_proc.stdout.splitlines()
                bash_keys = {line.split("=", 1)[0] for line in bash_lines if "=" in line}
                self.assertTrue(
                    bash_keys <= allowed,
                    f"unexpected env keys leaked under bash {bash_flags}: {bash_keys - allowed}",
                )
                self.assertNotIn("X", bash_keys)
                self.assertNotIn(sym_var, bash_keys)
                self.assertIn("CUSTOM_FLAG=caller-val-2", bash_lines)

    def test_run_ephemeral_reads_full_history_by_default_and_marks_incomplete_when_truncated(self):
        fhc.set_exec_argv(self.hc, True)
        res_full = self.t.run_ephemeral(["seq", "1", "1000"], cwd=self.tree, timeout=5)
        self.assertEqual(res_full.exit_code, 0)
        self.assertTrue(res_full.complete)
        self.assertFalse(res_full.truncated)
        full_lines = res_full.output.splitlines()
        self.assertEqual(len(full_lines), 1000)
        self.assertEqual((full_lines[0], full_lines[-1]), ("1", "1000"))

        res_clipped = self.t.run_ephemeral(["seq", "1", "1000"], cwd=self.tree, lines=50, timeout=5)
        clipped_lines = res_clipped.output.splitlines()
        self.assertEqual(len(clipped_lines), 170)
        self.assertEqual((clipped_lines[0], clipped_lines[-1]), ("831", "1000"))

        # Scrollback cap smaller than emitted history -> real hc marks complete=False.
        fhc.set_exec_argv(self.hc, False)
        history_500 = "\n".join(str(i) for i in range(1, 501)) + "\n"
        screen_100 = "\n".join(str(i) for i in range(501, 601)) + "\n"
        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[
                {
                    "history": history_500,
                    "screen": screen_100,
                    "history_limit": 200,
                    "state": "finished",
                    "exit_code": 0,
                }
            ],
        )
        res_trunc = self.t.run_ephemeral(["seq", "1", "600"], cwd=self.tree, timeout=5)
        self.assertFalse(res_trunc.complete)
        self.assertTrue(res_trunc.truncated)
        trunc_lines = res_trunc.output.splitlines()
        self.assertEqual((trunc_lines[0], trunc_lines[-1]), ("301", "600"))

    def test_run_ephemeral_kills_and_removes_in_finally_on_timeout_or_read_failure(self):
        # Live unreported terminal times out on wait -> finally explicitly kills + rms.
        res = self.t.run_ephemeral(["sleep", "99"], cwd=self.tree, timeout=5.0)
        self.assertTrue(res.timed_out)
        self.assertEqual(res.reason, "timeout")
        rec = fhc.launched(self.hc)[-1]
        self.assertEqual([r["tid"] for r in fhc.killed(self.hc)], [rec["tid"]])
        self.assertEqual([r["tid"] for r in fhc.removed(self.hc)], [rec["tid"]])

        # Read failure after launch -> exception propagates and finally still kills + rms.
        fhc.add_failure(self.hc, command="read", code="internal_error", times=1)
        self.error("error", self.t.run_ephemeral, ["sleep", "99"], cwd=self.tree, timeout=5.0)
        rec2 = fhc.launched(self.hc)[-1]
        self.assertIn(rec2["tid"], [r["tid"] for r in fhc.killed(self.hc)])
        self.assertIn(rec2["tid"], [r["tid"] for r in fhc.removed(self.hc)])

    def test_run_ephemeral_validates_inputs_and_redacts_env_secrets(self):
        for bad_call in (
            lambda: self.t.run_ephemeral([]),
            lambda: self.t.run_ephemeral(["echo"], timeout=-1),
            lambda: self.t.run_ephemeral(["echo"], lines=-1),
            lambda: self.t.run_ephemeral(["echo"], env={"BAD=KEY": "1"}),
            lambda: self.t.run_ephemeral(["echo"], cwd=""),
        ):
            self.error("invalid", bad_call)

        redacted_val = "REDACT_" + "VAL_987"
        fhc.add_failure(self.hc, command="rpc:terminal.run", stderr=f"fail {redacted_val} here", times=1)
        err = self.error("error", self.t.run_ephemeral, ["echo"], cwd=self.tree, env={"CUSTOM_CFG": redacted_val})
        self.assertNotIn(redacted_val, str(err))
        self.assertIn("<env>", str(err))

        with mock.patch.object(readonly, "ENABLED", True):
            self.error("readonly", self.t.run_ephemeral, ["echo"], cwd=self.tree)

    def test_run_ephemeral_error_keeps_short_switch_literals_and_redacts_sensitive_token(self):
        token_val = "VAL_" + hashlib.sha256(b"orcboard-issue-272-ephemeral").hexdigest()[:24]
        env = {
            "ORCBOARD_LEAD_LOOP": "1",
            "DEMO_FLAG": "0",
            "DEMO_BOOL": "true",
            "SHORT_API_KEY": "qk8",
            "CUSTOM_API_TOKEN": token_val,
        }
        fhc.add_failure(
            self.hc,
            command="rpc:terminal.run",
            kind="internal",
            stderr=f"terminal t1 exit 1 bool=true key=qk8 token={token_val}",
            times=1,
        )
        err = self.error("error", self.t.run_ephemeral, ["echo", "hi"], cwd=self.tree, env=env, timeout=5)
        text = str(err)
        self.assertIn("terminal t1 exit 1 bool=true", text)
        self.assertNotIn("qk8", text)
        self.assertIn("key=<env>", text)
        self.assertNotIn(token_val, text)
        self.assertIn("token=<env>", text)

        fhc.add_reaction(
            self.hc,
            on="run",
            who=None,
            then=[{"screen": "ok\n", "state": "finished", "exit_code": 0}],
        )
        fhc.add_failure(
            self.hc,
            command="read",
            kind="internal",
            stderr=f"terminal t1 exit 1 bool=true key=qk8 token={token_val}",
            times=1,
        )
        read_err = self.error("error", self.t.run_ephemeral, ["echo", "hi"], cwd=self.tree, env=env, timeout=5)
        read_text = str(read_err)
        self.assertIn("terminal t1 exit 1 bool=true", read_text)
        self.assertNotIn("qk8", read_text)
        self.assertIn("key=<env>", read_text)
        self.assertNotIn(token_val, read_text)
        self.assertIn("token=<env>", read_text)
        rec = fhc.launched(self.hc)[-1]
        self.assertIn(rec["tid"], [r["tid"] for r in fhc.removed(self.hc)])
        self.assertNotIn(rec["tid"], fhc.load(self.hc)["machines"][""]["terminals"])


if __name__ == "__main__":
    unittest.main()
