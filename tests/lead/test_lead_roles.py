"""外发拦截在异常情况下不放行（#3）：`roles.py` 的拦截设置检查、派工和 `relay-restart`。

拦截目录经 `roles.SHIM_DIR` 注入：每条用例把它指到临时目录里的一份拷贝（`gh`、`git` 拷自检出里的
`skills/lead/scripts/shim/`），再按那一行的情况删掉文件、去掉可执行位。`privacy_guard_env` 本身不打桩。
`herdr` 一律是桩（记下每次调用），`git` 是本机真的 git。测试不读本机已安装的那份领队工具。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
其余的行今天不通过，等实现。

只有高风险单先派测试写手（#46）：文件后半（`DispatchWorld` 往下）。被测的是检出里的 `roles.py`，经命令行起
（`tests/support/run.py`），不在测试进程里导入；它会碰到的外部命令全是记账的假程序：`herdr`、`gh` 装在 `PATH`
上，账号池经 `LEAD_POOL_SCRIPT` 指过去。仓库、协作目录、全机名额的记录都在每一行自己的临时目录里。
"""

import contextlib
import io
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[2]
SCRIPTS = ROOT / "skills" / "lead" / "scripts"
SHIM = SCRIPTS / "shim"

sys.path.insert(0, str(SCRIPTS))
import roles  # noqa: E402

from tests.support.run import clear_fakes, install_fake, lead, run  # noqa: E402

REAL_RUN = subprocess.run
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300
# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

# 拦截目录不完整的几种样子：（说法, 怎么弄坏, 报错里要有的文件名）。
BROKEN_SHIMS = (
    ("缺 gh", {"drop": ("gh",)}, "gh"),
    ("缺 git", {"drop": ("git",)}, "git"),
    ("gh 在但不可执行", {"no_exec": ("gh",)}, "gh"),
    ("git 在但不可执行", {"no_exec": ("git",)}, "git"),
    ("gh 是个目录", {"as_dir": ("gh",)}, "gh"),
)
# 项目的 dispatch.json 里除了 privacy 还有别的设置，照真的样子写两项。
DISPATCH_SETTINGS = {"required_checks": ["test", "drive"], "skippable_checks": ["lead-slow"]}


def names_file(name):
    """报错里出现了这个文件名（整词：前后不是字母、数字、下划线）。"""
    return re.compile(rf"(?<![A-Za-z0-9_]){re.escape(name)}(?![A-Za-z0-9_])")


def path_without_shims():
    """当前 PATH 去掉各份技能副本的外壳目录：测试不经过本机已安装的那份。"""
    return [directory for directory in os.environ.get("PATH", "").split(os.pathsep)
            if directory and not os.path.exists(os.path.join(directory, os.pardir, "gh_guard.py"))]


class FakeHerdr:
    """`subprocess.run` 的桩：`herdr …` 记下来并照真的样子回话，别的命令（git、ps）照常跑。"""

    def __init__(self, tabs=()):
        self.tabs = [dict(tab) for tab in tabs]
        self.calls = []

    def run(self, cmd, *args, **kwargs):
        if not isinstance(cmd, (list, tuple)) or not cmd or cmd[0] != "herdr":
            return REAL_RUN(cmd, *args, **kwargs)
        cmd = [str(part) for part in cmd]
        self.calls.append(cmd)
        action = cmd[1:3]
        reply = {}
        if action == ["tab", "list"]:
            reply = {"result": {"tabs": self.tabs}}
        elif action == ["tab", "close"]:
            self.tabs = [tab for tab in self.tabs if tab["tab_id"] != cmd[3]]
            reply = {"result": {"closed": cmd[3]}}
        elif action == ["tab", "create"]:
            reply = {"result": {"tab": {"tab_id": "w1:t9"}, "root_pane": {"pane_id": "w1:p9"}}}
        return subprocess.CompletedProcess(cmd, 0, json.dumps(reply), "")

    def made(self, *action):
        """记下的 `herdr <action…>` 调用。"""
        return [cmd for cmd in self.calls if cmd[1:1 + len(action)] == list(action)]


def tab_env(cmd):
    """`herdr tab create` 里用 --env 带给新窗口的变量。"""
    env = {}
    for index, word in enumerate(cmd[:-1]):
        if word == "--env":
            key, _, value = cmd[index + 1].partition("=")
            env[key] = value
    return env


class GuardCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-roles-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.made = 0
        # 环境里和本机有关的都拿掉：已装的外壳目录、LEAD_*（含 LEAD_PRIVACY）、钩子带进来的 GIT_*。
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith("LEAD_")}
        env["PATH"] = os.pathsep.join(path_without_shims())
        env["GIT_CONFIG_NOSYSTEM"] = "1"
        patcher = mock.patch.dict(os.environ, env, clear=True)
        patcher.start()
        self.addCleanup(patcher.stop)

    def shim(self, drop=(), no_exec=(), as_dir=()):
        """临时目录里的一份拦截目录，`gh`、`git` 拷自检出；按参数弄坏。"""
        self.made += 1
        directory = self.tmp / f"copy{self.made}" / "scripts" / "shim"
        directory.mkdir(parents=True)
        for name in ("gh", "git"):
            if name in drop:
                continue
            if name in as_dir:
                (directory / name).mkdir()
                continue
            shutil.copy2(SHIM / name, directory / name)
            (directory / name).chmod(0o644 if name in no_exec else 0o755)
        return directory

    def coord(self, document="required"):
        """协调目录。document 是 privacy 的值；None 不写这一项；"absent" 没有 dispatch.json；
        别的字符串以 `raw:` 开头时原样写进文件。"""
        self.made += 1
        directory = self.tmp / f"coord{self.made}"
        directory.mkdir()
        self.write_dispatch(directory, document)
        return directory

    @staticmethod
    def write_dispatch(directory, document):
        path = directory / "dispatch.json"
        if document == "absent":
            return
        if isinstance(document, str) and document.startswith("raw:"):
            path.write_text(document[len("raw:"):], encoding="utf-8")
            return
        settings = dict(DISPATCH_SETTINGS)
        if document is not None:
            settings["privacy"] = document
        path.write_text(json.dumps(settings, ensure_ascii=False, indent=2), encoding="utf-8")

    def refusal(self, shim, coord):
        """privacy_guard_env 拒绝时的报错文字；没有拒绝时判失败。"""
        with mock.patch.object(roles, "SHIM_DIR", shim):
            try:
                env = roles.privacy_guard_env(coord)
            except roles.PrivacyGuardError as error:
                return str(error)
        self.fail(f"没有拒绝：privacy_guard_env 返回了 {sorted(env)}，工人的 PATH 里拦截目录排在最前却不起作用")


class PrivacyGuardEnvTest(GuardCase):
    def test_required_privacy_needs_both_shim_files_present_and_executable(self):
        """要做的事 2：privacy 为 required 时，拦截目录里 gh、git 两个文件必须都在且可执行，
        否则拒绝，报出缺的是哪个文件名。完整时环境不变；off 或没有这一项时和现在一样。"""
        said = {}
        for label, broken, name in BROKEN_SHIMS:
            with self.subTest(拦截目录=label):
                shim = self.shim(**broken)
                message = self.refusal(shim, self.coord("required")).replace(str(shim), "<拦截目录>")
                self.assertRegex(message, names_file(name), f"{label}：报错里要有文件名 {name}")
                said[label] = message
        if "缺 gh" in said and "缺 git" in said:
            with self.subTest(拦截目录="缺 gh 和缺 git 的报错不是同一句"):
                self.assertNotEqual(said["缺 gh"], said["缺 git"], "报错要说出缺的是哪一个，不能两种情况一个说法")

        # 保持：完整时 LEAD_PRIVACY=required，PATH 以拦截目录开头且只出现一次，其余顺序不变。
        with self.subTest(拦截目录="完整（保持）"):
            shim = self.shim()
            already = os.pathsep.join(["/usr/local/bin", str(shim), "/usr/bin", str(shim), "/bin"])
            with mock.patch.dict(os.environ, {"PATH": already}), mock.patch.object(roles, "SHIM_DIR", shim):
                env = roles.privacy_guard_env(self.coord("required"))
            self.assertEqual(env, {
                "LEAD_PRIVACY": "required",
                "PATH": os.pathsep.join([str(shim), "/usr/local/bin", "/usr/bin", "/bin"]),
            })

        # 保持：检出里真的那份拦截目录是完整的，过得了新的检查。
        with self.subTest(拦截目录="检出里真的那份（保持）"):
            env = roles.privacy_guard_env(self.coord("required"))
            self.assertEqual(env.get("LEAD_PRIVACY"), "required")
            self.assertEqual(env.get("PATH", "").split(os.pathsep)[0], str(SHIM))
            self.assertEqual(env.get("PATH", "").split(os.pathsep).count(str(SHIM)), 1)

        # 保持（不变式）：privacy 为 off 或没有这一项时不看拦截目录，环境和现在一样。
        for label, document in (("privacy 是 off", "off"), ("没有 privacy 这一项", None), ("没有 dispatch.json", "absent")):
            with self.subTest(拦截目录="缺 gh，" + label + "（保持）"):
                with mock.patch.object(roles, "SHIM_DIR", self.shim(drop=("gh",))):
                    self.assertEqual(roles.privacy_guard_env(self.coord(document)), {})


class NewTabTest(GuardCase):
    def test_new_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """同一规则的调用处 `roles.py:2670`（create_herdr_tab）：缺文件时不开窗口；
        完整时窗口带上 LEAD_PRIVACY 和 PATH。"""
        cwd = self.tmp / "worktree"
        cwd.mkdir()
        for label, broken, name in BROKEN_SHIMS[:3]:
            with self.subTest(拦截目录=label):
                herdr = FakeHerdr()
                shim = self.shim(**broken)
                with mock.patch.object(roles, "SHIM_DIR", shim), mock.patch.object(subprocess, "run", herdr.run):
                    code, info, error = roles.create_herdr_tab("w1", str(cwd), "orc-x3", self.coord("required"))
                self.assertEqual(len(herdr.made("tab", "create")), 0, f"{label}：拦截目录不起作用，不许开窗口")
                self.assertNotEqual(code, 0)
                self.assertEqual(info, {})
                self.assertRegex(error.replace(str(shim), "<拦截目录>"), names_file(name))

        # 保持：完整时新窗口的环境。
        with self.subTest(拦截目录="完整（保持）"):
            herdr = FakeHerdr()
            shim = self.shim()
            already = os.pathsep.join(["/usr/local/bin", str(shim), "/usr/bin"])
            with mock.patch.dict(os.environ, {"PATH": already}), mock.patch.object(roles, "SHIM_DIR", shim), \
                    mock.patch.object(subprocess, "run", herdr.run):
                code, info, error = roles.create_herdr_tab("w1", str(cwd), "orc-x3", self.coord("required"))
            self.assertEqual((code, info, error), (0, {"tab_id": "w1:t9", "pane_id": "w1:p9"}, ""))
            created = herdr.made("tab", "create")
            self.assertEqual(len(created), 1)
            self.assertEqual(tab_env(created[0]), {
                "LEAD_PRIVACY": "required",
                "PATH": os.pathsep.join([str(shim), "/usr/local/bin", "/usr/bin"]),
            })

        # 保持（不变式）：privacy 为 off 时照旧开窗口，不带这两个变量。
        with self.subTest(拦截目录="缺 gh，privacy 是 off（保持）"):
            herdr = FakeHerdr()
            with mock.patch.object(roles, "SHIM_DIR", self.shim(drop=("gh",))), \
                    mock.patch.object(subprocess, "run", herdr.run):
                code, info, error = roles.create_herdr_tab("w1", str(cwd), "orc-x3", self.coord("off"))
            self.assertEqual((code, error), (0, ""))
            self.assertEqual([tab_env(cmd) for cmd in herdr.made("tab", "create")], [{}])


class DispatchTest(GuardCase):
    def dispatch(self, shim, coord):
        """跑一次 `roles.py dispatch implement --name … --pane …`，返回（退出码, 输出, 有没有走到占名额那一步）。
        占名额（capacity_gate）换成桩：走到了就记一笔并以 97 结束，后面的派工不真跑。"""
        reached = mock.Mock(return_value=(97, ""))
        printed = io.StringIO()
        argv = [
            "dispatch", "implement", "--risk", "high", "--name", "orc-x3", "--pane", "w1:p4",
            "--prompt", "Read and follow briefs/implement.md exactly. Parameters: ISSUE=3 BRANCH=issue-3 TARGET=dev.",
            "--coord-dir", str(coord),
        ]
        with mock.patch.object(roles, "SHIM_DIR", shim), mock.patch.object(roles, "capacity_gate", reached), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = roles.main(argv)
        return code, printed.getvalue(), reached.called

    def test_dispatch_is_refused_when_a_shim_file_is_missing(self):
        """验收：拦截目录存在但缺 gh，派工被拒，报错里有 gh；缺 git、文件在但不可执行，各一条。
        拒在占名额、开窗口之前，退出码和「拦截目录不存在」时相同。"""
        # 对照：拦截目录整个不存在，现在就拒；缺文件要拒成一样的退出码。
        absent_code, _, absent_reached = self.dispatch(self.tmp / "nowhere" / "shim", self.coord("required"))
        self.assertNotEqual(absent_code, 0, "拦截目录不存在时派工就该被拒（现有行为）")
        self.assertFalse(absent_reached)

        for label, broken, name in BROKEN_SHIMS:
            with self.subTest(拦截目录=label):
                shim = self.shim(**broken)
                code, printed, reached = self.dispatch(shim, self.coord("required"))
                self.assertFalse(reached, f"{label}：派工没有被拒，已经走到占名额那一步")
                self.assertEqual(code, absent_code, f"{label}：退出码要和拦截目录不存在时一样；输出：{printed!r}")
                self.assertRegex(printed.replace(str(shim), "<拦截目录>"), names_file(name),
                                 f"{label}：报错里要有文件名 {name}")

        # 保持：完整时派工照常往下走。
        with self.subTest(拦截目录="完整（保持）"):
            code, printed, reached = self.dispatch(self.shim(), self.coord("required"))
            self.assertTrue(reached, f"拦截目录完整时派工不该停在拦截设置上；输出：{printed!r}")

        # 保持（不变式）：privacy 为 off 时不看拦截目录。
        with self.subTest(拦截目录="缺 gh，privacy 是 off（保持）"):
            code, printed, reached = self.dispatch(self.shim(drop=("gh",)), self.coord("off"))
            self.assertTrue(reached, f"privacy 为 off 时派工不该停在拦截设置上；输出：{printed!r}")


class RelayRestartTest(GuardCase):
    OLD_TAB = {"tab_id": "w1:t3", "label": "orc-q7", "workspace_id": "w1"}
    OTHER_TAB = {"tab_id": "w1:t4", "label": "orc-x7", "workspace_id": "w1"}

    def setUp(self):
        super().setUp()
        git = shutil.which("git")
        if git is None:
            self.fail("PATH 里没有 git，测试建不了仓库")
        self.repo = self.tmp / "storefront"
        self.repo.mkdir()
        done = REAL_RUN([git, "init", "-q", "-b", "main"], cwd=self.repo, capture_output=True, text=True,
                        timeout=TIMEOUT)
        if done.returncode != 0:
            self.fail(f"测试自己的 git init 失败：{done.stderr.strip()}")
        self.coord_dir = self.repo / ".scratch" / "coord"
        self.coord_dir.mkdir(parents=True)
        # 一个已经结束的进程号：接力没在跑。
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=TIMEOUT)
        self.state = {
            "pid": finished.pid,
            "step": "woken",
            "woken_from": "waiting_implementer",
            "launch_args": [
                "--issue", "7", "--prefix", "orc", "--repo", str(self.repo), "--target", "dev",
                "--worktree-root", str(self.tmp / "worktrees"), "--risk", "high", "--start", "test-writer",
            ],
            "workers": {"implement": {"name": "orc-x7", "pane": "w1:p4"}},
            "seen_checks": ["test", "lead-slow"],
        }
        (self.coord_dir / "relay-7.json").write_text(json.dumps(self.state, indent=2), encoding="utf-8")
        previous = os.getcwd()
        os.chdir(self.repo)
        self.addCleanup(os.chdir, previous)
        patcher = mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "w1"})
        patcher.start()
        self.addCleanup(patcher.stop)

    def restart(self, shim, document):
        """跑一次 `roles.py relay-restart --prefix orc --issue 7`，返回（退出码, 输出, herdr 的桩）。"""
        self.write_dispatch(self.coord_dir, document)
        herdr = FakeHerdr([self.OLD_TAB, self.OTHER_TAB])
        printed = io.StringIO()
        with mock.patch.object(roles, "SHIM_DIR", shim), mock.patch.object(subprocess, "run", herdr.run), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = roles.main(["relay-restart", "--prefix", "orc", "--issue", "7"])
        return code, printed.getvalue(), herdr

    def test_relay_restart_checks_the_guard_before_it_closes_the_old_tab(self):
        """验收：relay-restart 在拦截设置不满足时，旧窗口没有被关（桩记录到没有调用关闭），退出非 0。
        要做的事 4：先确认拦截设置能满足，再关旧窗口；确认不过时打印原因。"""
        unmet = [(label, self.shim(**broken), "required", name) for label, broken, name in BROKEN_SHIMS[:4]]
        unmet += [
            ("拦截目录不存在", self.tmp / "nowhere" / "shim", "required", None),
            ("privacy 的值认不出", self.shim(), "maybe", None),
            ("dispatch.json 不是 JSON", self.shim(), "raw:{\"privacy\": \"required\",", None),
        ]
        for label, shim, document, name in unmet:
            with self.subTest(拦截设置=label):
                code, printed, herdr = self.restart(shim, document)
                self.assertEqual(len(herdr.made("tab", "close")), 0,
                                 f"{label}：拦截设置不满足，旧窗口不许关（记到了关闭调用）")
                self.assertEqual(len(herdr.made("tab", "create")), 0, f"{label}：不许开新窗口")
                self.assertNotEqual(code, 0, f"{label}：要以非 0 退出")
                self.assertTrue(printed.strip(), f"{label}：要打印原因")
                if name is not None:
                    self.assertRegex(printed.replace(str(shim), "<拦截目录>"), names_file(name),
                                     f"{label}：原因里要有文件名 {name}")

        # 保持：拦截设置满足时照旧先关旧窗口、再开新窗口，新窗口带上拦截环境。
        for label, document, expected in (("required，拦截目录完整", "required", "required"), ("off", "off", None)):
            with self.subTest(拦截设置=label + "（保持）"):
                code, printed, herdr = self.restart(self.shim(), document)
                self.assertEqual(code, 0, f"输出：{printed!r}")
                steps = [cmd[1:3] for cmd in herdr.calls if cmd[1:3] in (["tab", "close"], ["tab", "create"])]
                self.assertEqual(steps, [["tab", "close"], ["tab", "create"]])
                self.assertEqual(herdr.made("tab", "close")[0][3], self.OLD_TAB["tab_id"])
                self.assertEqual(tab_env(herdr.made("tab", "create")[0]).get("LEAD_PRIVACY"), expected)
                self.assertEqual(len(herdr.made("pane", "run")), 1, "接力要在新窗口里重新跑起来")


# ── 只有高风险单先派测试写手（#46）──

ISSUE = 46
# 写代码的人的窗口名、接力的窗口名（`<前缀>-x<单号>`、`<前缀>-q<单号>`）。
WORKER = f"orc-x{ISSUE}"
RELAY_TAB = f"orc-q{ISSUE}"
# 带 --name/--pane 派时，领队给的现成窗格。
OWN_PANE = "w1:p4"
PROMPT = ("你是 implement 工人。先读 briefs/implement.md 并严格照做。"
          f"参数：ISSUE=#{ISSUE}（仓库 example-org/storefront）；BRANCH=issue-{ISSUE}；TARGET=dev。")
NO_TESTS_REASON = "只改说明文字，不动行为"
# 先写测试时 dispatch 打的那一行：今天低、普通风险以「先写测试」开头，高风险是下面这一整行。
TESTS_FIRST_WORDS = "先写测试"
HIGH_RISK_LINE = "高风险：实现者由 relay 在测试就位后派出"

# 全机上限（经本机的 roles.local.json 设小，不靠检出里那张表上的数）。
MAX_WORKING = 2
# herdr 里已有的窗口和工人。别的单子上的工人有一个在干活；`lead-` 开头的是领队自己的会话，不占名额。
TABS = (
    {"tab_id": "w1:t3", "label": "orc-x41", "workspace_id": "w1"},
    {"tab_id": "w2:t5", "label": "demo-r12", "workspace_id": "w2"},
)
AGENTS_WITH_A_FREE_SLOT = (
    {"name": "orc-x41", "agent_status": "working", "pane_id": "w1:p3"},
    {"name": "demo-r12", "agent_status": "idle", "pane_id": "w2:p5"},
    {"name": "lead-orc", "agent_status": "working", "pane_id": "w1:p1"},
)
AGENTS_ON_A_FULL_MACHINE = (
    {"name": "orc-x41", "agent_status": "working", "pane_id": "w1:p3"},
    {"name": "demo-r12", "agent_status": "working", "pane_id": "w2:p5"},
    {"name": "lead-orc", "agent_status": "working", "pane_id": "w1:p1"},
)
# 协作目录里已经记着的两条决定：派工不该再往后添。
DECISIONS = (
    "- 2026-11-30 09:12 PST #41 跳过闸派出：依赖已在主干；闸：wait: #41 等 #39 合入\n"
    "- 2026-12-01 16:40 PST #38 不先写测试派出：只改说明文字\n"
)

# 假 herdr：每次调用记一行，照 herdr.json 回话；窗口和工人都不真起。
FAKE_HERDR = r"""
import json
import os
import sys
from pathlib import Path

world = Path(os.environ["FAKE_HERDR_WORLD"])
argv = sys.argv[1:]
calls = world / "herdr-calls.jsonl"
with open(calls, "a", encoding="utf-8") as log:
    log.write(json.dumps(argv, ensure_ascii=False) + "\n")
setup = json.loads((world / "herdr.json").read_text(encoding="utf-8"))
action = argv[:2]
reply = {}
code = 0
if action == ["tab", "list"]:
    reply = {"result": {"tabs": setup["tabs"]}}
elif action == ["agent", "list"]:
    reply = {"result": {"agents": setup["agents"]}}
elif action == ["tab", "create"]:
    with open(calls, encoding="utf-8") as log:
        made = sum(1 for line in log if json.loads(line)[:2] == ["tab", "create"])
    reply = {"result": {"tab": {"tab_id": f"w1:t{8 + made}"}, "root_pane": {"pane_id": f"w1:p{8 + made}"}}}
elif action == ["agent", "wait"]:
    # 工人接了活就一直在干：等 working 马上等到，等 done 等不到。
    code = 0 if argv[argv.index("--until") + 1] == "working" else 1
elif action == ["pane", "read"]:
    sys.exit(0)
print(json.dumps(reply))
sys.exit(code)
"""

# 假 gh：额度充足（GitHub 这一头不拦派工）；`issue view` 照 issues.json 回正文。别的调用一律报错。
FAKE_GH = r"""
import json
import os
import sys
import time
from pathlib import Path

world = Path(os.environ["FAKE_GH_WORLD"])
argv = sys.argv[1:]
with open(world / "gh-calls.jsonl", "a", encoding="utf-8") as log:
    log.write(json.dumps(argv, ensure_ascii=False) + "\n")
if argv[:2] == ["api", "rate_limit"]:
    graphql = {"limit": 5000, "used": 180, "remaining": 4820, "reset": int(time.time()) + 1800}
    print(json.dumps({"resources": {"graphql": graphql}}))
    sys.exit(0)
issues = world / "issues.json"
if argv[:2] == ["issue", "view"] and issues.is_file():
    bodies = json.loads(issues.read_text(encoding="utf-8"))
    if argv[2] in bodies:
        print(json.dumps({"body": bodies[argv[2]]}, ensure_ascii=False))
        sys.exit(0)
sys.stderr.write("假 gh 不认识这个调用：" + " ".join(argv) + "\n")
sys.exit(1)
"""

# 假账号池：`pick` 发一个 Claude 账号（起它不用再问别的命令），别的子命令（release）什么都不做。
FAKE_POOL = r"""
import json
import sys
from pathlib import Path

with open(Path(__file__).with_name("pool-calls.jsonl"), "a", encoding="utf-8") as log:
    log.write(json.dumps(sys.argv[1:]) + "\n")
if sys.argv[1:2] == ["pick"]:
    print("agent=claude account=2 model=claude-haiku-5-5 env=none "
          "args='--model claude-haiku-5-5 --permission-mode auto' lock=held-2")
"""


def option_values(arguments, option):
    """命令行里 `option` 后面跟的值，出现几次列几个。"""
    return [arguments[index + 1] for index, word in enumerate(arguments[:-1]) if word == option]


def lines_starting(text, prefix):
    return [line for line in text.splitlines() if line.startswith(prefix)]


class DispatchWorld:
    """一次派工会碰到的外部东西。每造一个就是一套新的：假程序、仓库、协作目录、名额记录互不相干。"""

    def __init__(self, case, *, full=False):
        self.case = case
        # 同一时间只留一套假程序：先装的在 PATH 上排前面，不清掉会用到上一行的。
        clear_fakes()
        case.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="lead-dispatch-")).resolve()
        case.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)

        self.world = self.tmp / "world"
        self.world.mkdir()
        agents = AGENTS_ON_A_FULL_MACHINE if full else AGENTS_WITH_A_FREE_SLOT
        self.write(self.world / "herdr.json", json.dumps({"tabs": TABS, "agents": agents}, ensure_ascii=False))
        install_fake("herdr", self.write(self.tmp / "fake_herdr.py", FAKE_HERDR), "FAKE_HERDR_WORLD", self.world)
        install_fake("gh", self.write(self.tmp / "fake_gh.py", FAKE_GH), "FAKE_GH_WORLD", self.world)

        self.repo = self.tmp / "storefront"
        self.repo.mkdir()
        self.git("init", "-q", "-b", "main")
        self.worktrees = self.tmp / "worktrees"
        self.coord = self.make_coord()
        self.write(self.coord / "decisions.md", DECISIONS)
        self.env = {
            "HERDR_WORKSPACE_ID": "w1",
            # 全机名额的记录、账号池、本机的角色表、Claude 的用量文件：都不落到这台机器真的那份上。
            "LEAD_STATE_DIR": str(self.tmp / "state"),
            "LEAD_POOL_SCRIPT": str(self.write(self.tmp / "pool.py", FAKE_POOL)),
            "LEAD_ROLES_LOCAL": str(self.write(self.tmp / "roles.local.json",
                                               json.dumps({"max_working_workers": MAX_WORKING}))),
            "CLAUDE_CONFIG_PATH": str(self.tmp / "no-claude.json"),
        }

    @staticmethod
    def write(path, text):
        path.write_text(text, encoding="utf-8")
        return path

    def make_coord(self):
        directory = self.tmp / "coord"
        directory.mkdir()
        return directory

    def git(self, *arguments, cwd=None):
        done = run(["git", *arguments], cwd=cwd or self.repo)
        if done.code != 0:
            self.case.fail(f"测试自己的 git {arguments[0]} 失败：{done.err.strip()}")
        return done.out

    def dispatch(self, risk, *extra, new_tab=True):
        """跑一次 `roles.py dispatch implement --relay …`，参数照 `go.py start` 传的那一套；
        `new_tab=False` 时换成领队自己给窗口（--name/--pane）。返回（退出码, 两路输出合在一起）。"""
        worktree = self.worktrees / WORKER
        worktree.mkdir(parents=True, exist_ok=True)
        where = ["--new-tab", "--cwd", str(worktree)] if new_tab else ["--name", WORKER, "--pane", OWN_PANE]
        done = lead(
            "roles.py", "dispatch", "implement", *where, "--prefix", "orc", "--issue", str(ISSUE),
            "--risk", risk, "--prompt", PROMPT, "--relay", "--target", "dev",
            "--worktree-root", str(self.worktrees), "--gate-passed", "--coord-dir", str(self.coord), *extra,
            cwd=self.repo, env=self.env,
        )
        return done.code, done.out + done.err

    def herdr(self, *action):
        """假 herdr 记下的调用里，以 `action` 开头的那些。"""
        log = self.world / "herdr-calls.jsonl"
        if not log.is_file():
            return []
        calls = [json.loads(line) for line in log.read_text(encoding="utf-8").splitlines() if line.strip()]
        return [call for call in calls if call[:len(action)] == list(action)]

    def started(self):
        """派工当场起的工人：`herdr agent start <名字> --pane <窗格> …` 里的（名字, 窗格）。"""
        return [(call[2], call[4]) for call in self.herdr("agent", "start")]

    def prompted(self):
        """收到提示词的工人：`herdr agent prompt <名字> <提示词>` 里的（名字, 提示词）。"""
        return [(call[2], call[3]) for call in self.herdr("agent", "prompt")]

    def opened_tabs(self):
        """新开的窗口的名字，照开的先后。"""
        return [option_values(call, "--label")[0] for call in self.herdr("tab", "create")]

    def pane_of(self, label):
        """假 herdr 给这个新开的窗口发的窗格号（第 n 个新开的窗口是 `w1:p<8+n>`）；没开过这个窗口时是 None。"""
        opened = self.opened_tabs()
        return f"w1:p{9 + opened.index(label)}" if label in opened else None

    def relay_launches(self):
        """接力是在它自己的窗口里起的（`herdr pane run <窗格> <命令行>`）；每起一次，返回 relay.py 收到的参数。"""
        launches = []
        for call in self.herdr("pane", "run"):
            words = shlex.split(call[3])
            for index, word in enumerate(words):
                if Path(word).name == "relay.py":
                    launches.append(words[index + 1:])
                    break
        return launches

    def decisions(self):
        return (self.coord / "decisions.md").read_text(encoding="utf-8")


class WorldCase(unittest.TestCase):
    maxDiff = None

    def the_relay(self, world, text, issue=ISSUE):
        """这次派工起的那一个接力收到的参数；没起、起了不止一个都判失败。"""
        launches = world.relay_launches()
        self.assertEqual(len(launches), 1, f"要正好起一个接力；输出：{text!r}")
        self.assertEqual(option_values(launches[0], "--issue"), [str(issue)])
        return launches[0]

    def assert_nothing_started(self, world, text):
        self.assertEqual(world.started(), [], f"不该起工人；输出：{text!r}")
        self.assertEqual(world.opened_tabs(), [], f"不该开窗口；输出：{text!r}")
        self.assertEqual(world.relay_launches(), [], f"不该起接力；输出：{text!r}")


class TestsFirstOnlyAtHighRiskTest(WorldCase):
    def test_only_a_high_risk_relay_starts_at_test_writer(self):
        """验收 1：`dispatch --relay` 按风险。low、normal 起接力时不带 `--start test-writer`、不打印「先写测试」，
        写代码的人当场起；high 照旧带 `--start test-writer`、打印高风险那一行，写代码的人留给接力。"""
        for risk in ("low", "normal"):
            world = DispatchWorld(self)
            code, text = world.dispatch(risk)
            with self.subTest(风险=risk, 看="接力从哪一步起"):
                self.assertEqual(code, 0, text)
                starts = option_values(self.the_relay(world, text), "--start")
                self.assertNotIn("test-writer", starts, f"{risk} 风险不先派测试写手；输出：{text!r}")
                self.assertNotIn("queued-implement", starts, "有空位，不该排队")
            with self.subTest(风险=risk, 看="不打印「先写测试」"):
                self.assertEqual(lines_starting(text, TESTS_FIRST_WORDS), [])
                self.assertNotIn(HIGH_RISK_LINE, text)
            with self.subTest(风险=risk, 看="写代码的人当场起"):
                self.assertEqual(sorted(world.opened_tabs()), sorted([WORKER, RELAY_TAB]), f"输出：{text!r}")
                self.assertEqual(world.started(), [(WORKER, world.pane_of(WORKER))], "要起在它自己的新窗口里")
                self.assertEqual(world.prompted(), [(WORKER, PROMPT)])
                self.assertEqual(len(lines_starting(text, f"started: name={WORKER} ")), 1, text)

        # 保持（不变式）：高风险单先派测试写手。
        with self.subTest(风险="high（保持）"):
            world = DispatchWorld(self)
            code, text = world.dispatch("high")
            self.assertEqual(code, 0, text)
            self.assertEqual(option_values(self.the_relay(world, text), "--start"), ["test-writer"])
            self.assertIn(HIGH_RISK_LINE, text)
            self.assertEqual(world.started(), [], "高风险单写代码的人由接力在测试就位后派，不在这里起")
            self.assertEqual(world.opened_tabs(), [RELAY_TAB])

    def test_no_tests_first_is_only_noted_below_high_risk_and_refused_at_high(self):
        """验收 2：`--risk normal --no-tests-first "<理由>"` 照常派出、退出码 0、打出 `note:` 行、`decisions.md`
        不多行（low 一样）；`--risk high --no-tests-first "<理由>"` 仍是 `refused:`、退出码 3。"""
        for risk in ("low", "normal"):
            world = DispatchWorld(self)
            code, text = world.dispatch(risk, "--no-tests-first", NO_TESTS_REASON)
            with self.subTest(风险=risk, 看="照常派出（保持）"):
                self.assertEqual(code, 0, text)
                self.assertEqual(lines_starting(text, "refused:"), [])
                self.assertEqual(sorted(world.opened_tabs()), sorted([WORKER, RELAY_TAB]), f"输出：{text!r}")
                self.assertEqual(world.started(), [(WORKER, world.pane_of(WORKER))])
                self.assertNotIn("test-writer", option_values(self.the_relay(world, text), "--start"))
            with self.subTest(风险=risk, 看="打出 note: 行"):
                self.assertTrue(lines_starting(text, "note:"),
                                f"这个开关对 {risk} 风险是多余的，要打一行 note: 说明；输出：{text!r}")
            with self.subTest(风险=risk, 看="decisions.md 不多行"):
                self.assertEqual(world.decisions(), DECISIONS)

        # 保持（不变式）：高风险单拒绝 --no-tests-first，什么都不起、不记。
        with self.subTest(风险="high（保持）"):
            world = DispatchWorld(self)
            code, text = world.dispatch("high", "--no-tests-first", NO_TESTS_REASON)
            self.assertEqual(code, 3, text)
            self.assertEqual(len(lines_starting(text, "refused:")), 1, text)
            self.assert_nothing_started(world, text)
            self.assertEqual(world.decisions(), DECISIONS)

    def test_a_relay_below_high_risk_may_run_in_a_pane_the_lead_gives(self):
        """验收 3：普通风险的 `--relay` 带 `--name`/`--pane`（不带 `--new-tab`）不再被
        「先写测试的 --relay 要用 --new-tab」拒绝（low 一样）；高风险先写测试，照旧要 `--new-tab`。"""
        for risk in ("low", "normal"):
            with self.subTest(风险=risk):
                world = DispatchWorld(self)
                code, text = world.dispatch(risk, new_tab=False)
                self.assertEqual(lines_starting(text, "refused:"), [])
                self.assertEqual(code, 0, text)
                self.assertEqual(world.started(), [(WORKER, OWN_PANE)], "写代码的人要起在领队给的窗格里")
                self.assertEqual(world.prompted(), [(WORKER, PROMPT)])
                self.assertEqual(world.opened_tabs(), [RELAY_TAB], "只给接力开窗口")
                self.assertNotIn("test-writer", option_values(self.the_relay(world, text), "--start"))

        with self.subTest(风险="high（保持）"):
            world = DispatchWorld(self)
            code, text = world.dispatch("high", new_tab=False)
            self.assertEqual(code, 3, text)
            refused = lines_starting(text, "refused:")
            self.assertEqual(len(refused), 1, text)
            self.assertIn("--new-tab", refused[0])
            self.assert_nothing_started(world, text)

    def test_a_full_machine_queues_the_implementer_below_high_risk(self):
        """验收 4：普通风险、全机已满时打 `queued: capacity …`，接力以 `--start queued-implement` 起，退出码 0
        （和今天带 `--no-tests-first` 时一样；low 一样）。不变式：全机上限和排队照常算；高风险的流程不变。"""
        rows = (
            ("low", "low", ()),
            ("normal", "normal", ()),
            ("normal，带 --no-tests-first（保持）", "normal", ("--no-tests-first", NO_TESTS_REASON)),
        )
        for label, risk, extra in rows:
            with self.subTest(风险=label):
                world = DispatchWorld(self, full=True)
                code, text = world.dispatch(risk, *extra)
                self.assertEqual(code, 0, text)
                self.assertEqual(len(lines_starting(text, "queued: capacity ")), 1,
                                 f"全机已满（{MAX_WORKING}/{MAX_WORKING}），要排队；输出：{text!r}")
                self.assertEqual(option_values(self.the_relay(world, text), "--start"), ["queued-implement"])
                self.assertEqual(world.started(), [], "满了不当场起工人，等接力在空出名额后起")
                self.assertEqual(world.opened_tabs(), [RELAY_TAB])

        # 保持（不变式）：高风险先写测试，这一步不查上限、不排队。
        with self.subTest(风险="high（保持）"):
            world = DispatchWorld(self, full=True)
            code, text = world.dispatch("high")
            self.assertEqual(code, 0, text)
            self.assertEqual(lines_starting(text, "queued:"), [])
            self.assertEqual(option_values(self.the_relay(world, text), "--start"), ["test-writer"])
            self.assertIn(HIGH_RISK_LINE, text)
            self.assertEqual(world.started(), [])


# 验收 6 的那条命令查的四种旧说法，和今天还带着它们的五处：（文件, 旧说法）。
OLD_WORDINGS = ("every risk level", "每张单先写红测试", "Every ticket starts at test-writer", "at every risk")
OLD_WORDING_SITES = (
    ("skills/lead/DELIVERY.md", "at every risk"),
    ("skills/lead/DISPATCH.md", "每张单先写红测试"),
    ("skills/lead/DISPATCH.md", "every risk level"),
    ("skills/lead/scripts/go.py", "Every ticket starts at test-writer"),
    ("skills/lead/scripts/roles.py", "at every risk"),
)


class OldWordingTest(unittest.TestCase):
    maxDiff = None

    def hits(self, wordings, path):
        """`git grep -n -i` 在受版本控制的文件里找这几种说法（不分大小写、按原文不按正则），返回命中的行。"""
        patterns = [part for wording in wordings for part in ("-e", wording)]
        done = run(["git", "grep", "-n", "-i", "-F", *patterns, "--", path], cwd=ROOT)
        if done.code not in (0, 1):
            self.fail(f"git grep 没跑成（退出码 {done.code}）：{done.err.strip()}")
        return done.out.splitlines()

    def test_the_lead_skill_no_longer_says_every_ticket_gets_tests_first(self):
        """验收 6：`git grep -n -i 'every risk level\\|每张单先写红测试\\|Every ticket starts at test-writer\\|at every risk'
        -- skills/lead` 没有命中。今天有旧说法的五处各一行，最后一行是整个目录。"""
        for path, wording in OLD_WORDING_SITES:
            with self.subTest(文件=path, 旧说法=wording):
                self.assertEqual(self.hits([wording], path), [])
        with self.subTest(文件="skills/lead 整个目录"):
            self.assertEqual(self.hits(OLD_WORDINGS, "skills/lead"), [])


if __name__ == "__main__":
    unittest.main()
