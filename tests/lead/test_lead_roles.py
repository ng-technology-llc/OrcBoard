"""外发拦截在异常情况下不放行（#3）：`roles.py` 的拦截设置检查、派工和 `relay-restart`。

拦截目录经 `roles.SHIM_DIR` 注入：每条用例把它指到临时目录里的一份拷贝（`gh`、`git` 拷自检出里的
`skills/lead/scripts/shim/`），再按那一行的情况删掉文件、去掉可执行位。`privacy_guard_env` 本身不打桩。
`herdr` 用的是 `tests/support/fake_herdr.py` 的假 herdr（`NewTabTest` 在测试进程里直接调 `roles.open_tab`），
断言看假世界的状态；`git` 是本机真的 git。测试不读本机已安装的那份领队工具。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
其余的行今天不通过，等实现。

只有高风险单先派测试写手（#46）：文件后半（`DispatchWorld` 往下）。被测的是检出里的 `roles.py`，经命令行起
（`tests/support/run.py`），不在测试进程里导入；它会碰到的外部命令全是假程序：`herdr` 用的是
`tests/support/fake_herdr.py`，断言看假世界的状态；记账的假 `gh` 装在 `PATH` 上，账号池经 `LEAD_POOL_SCRIPT` 指过去。仓库、协作目录、全机名额的记录都在每一行自己的临时目录里。

重置清得掉默认表已经删掉的角色（#108）：文件末尾（`RoleTables` 往下）。被测的也是检出里的 `roles.py`，经命令行起；
默认表和本机表都是临时目录里的，经 `LEAD_ROLES_DEFAULT_TABLE`、`LEAD_ROLES_LOCAL` 指过去，命令一律不带 `--table`。

开新窗口改调底座、拦截环境原样带进新窗口（#144）：文件最末的 `LaunchViaBaseTest`。经命令行起检出里的 `roles.py`，
假 herdr 是 `tests/support/fake_herdr.py` 的，夹具从 `tests.lead.test_base_dispatch` 照名字导入。失败信息会进公开的
检查日志：比输出、新窗格环境的断言先算成真假再断言，配固定的说明文字，不把 `PATH` 打出来。
"""

import contextlib
import fcntl
import hashlib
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

from tests.lead.test_base_dispatch import (  # noqa: E402
    BRIEF, EMPTY_INPUT, MODEL_ARGS, TRUST_DIALOG, base_env, dispatch_args, make_github, make_project,
    make_roles, make_world)
from tests.support import clock  # noqa: E402
from tests.support import fake_hc as fhc  # noqa: E402
from tests.support import fake_herdr as fh  # noqa: E402
from tests.support import run as run_support  # noqa: E402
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
    def setUp(self):
        super().setUp()
        self.addCleanup(clear_fakes)
        self.herdr = make_world(self.tmp)
        # 调用者所在的工作区和窗格；本机带来的 `HERDR_*` 先拿掉。外层的 `patch.dict` 收尾时整份还原。
        for key in [key for key in os.environ if key.startswith("HERDR_")]:
            del os.environ[key]
        os.environ.update({**run_support.fake_env(), "HERDR_WORKSPACE_ID": "w1", "HERDR_PANE_ID": "w1:p1"})
        # 假 herdr 所在的目录：`fake_env` 的 PATH 里后装的排在最前。
        self.fake_dir = os.environ["PATH"].split(os.pathsep)[0]
        self.cwd = self.tmp / "worktree"
        self.cwd.mkdir()

    def test_new_tab_is_not_opened_when_a_shim_file_is_missing(self):
        """同一规则的调用处 `roles.open_tab`：缺文件时不开窗口；完整时窗口带上 LEAD_PRIVACY 和 PATH。"""
        for label, broken, name in BROKEN_SHIMS[:3]:
            with self.subTest(拦截目录=label):
                before = fh.tabs(self.herdr)
                shim = self.shim(**broken)
                with mock.patch.object(roles, "SHIM_DIR", shim), \
                        self.assertRaises(roles.PrivacyGuardError) as refused:
                    roles.open_tab("orc-x3", self.cwd, self.coord("required"))
                self.assertEqual(fh.tabs(self.herdr), before, f"{label}：拦截目录不起作用，不许开窗口")
                self.assertRegex(str(refused.exception).replace(str(shim), "<拦截目录>"), names_file(name))

        # 保持：完整时新窗口的环境。
        with self.subTest(拦截目录="完整（保持）"):
            shim = self.shim()
            already = os.pathsep.join([self.fake_dir, "/usr/local/bin", str(shim), "/usr/bin"])
            with mock.patch.dict(os.environ, {"PATH": already}), mock.patch.object(roles, "SHIM_DIR", shim):
                info = roles.open_tab("orc-x3", self.cwd, self.coord("required"))
            self.assertEqual([tab["tab_id"] for tab in fh.tabs(self.herdr) if tab["label"] == "orc-x3"],
                             [info.group])
            self.assertEqual(fh.env_of(self.herdr, info.ref), {
                "LEAD_PRIVACY": "required",
                "PATH": os.pathsep.join([str(shim), self.fake_dir, "/usr/local/bin", "/usr/bin"]),
            })

        # 保持（不变式）：privacy 为 off 时照旧开窗口，不带这两个变量。
        with self.subTest(拦截目录="缺 gh，privacy 是 off（保持）"):
            with mock.patch.object(roles, "SHIM_DIR", self.shim(drop=("gh",))):
                info = roles.open_tab("orc-x4", self.cwd, self.coord("off"))
            self.assertEqual(fh.env_of(self.herdr, info.ref), {})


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
    # 每个标签页里的窗格；`w1:p4` 是状态文件里工人的窗格。
    PANES = {"w1:t3": "w1:p3", "w1:t4": "w1:p4"}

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
        """跑一次 `roles.py relay-restart --prefix orc --issue 7`，返回（退出码, 输出, 假 herdr 的状态文件）。
        每跑一次是一个新的假世界：工作区 `w1`，`OLD_TAB`、`OTHER_TAB` 各带一个窗格。"""
        self.write_dispatch(self.coord_dir, document)
        clear_fakes()
        self.addCleanup(clear_fakes)
        self.made += 1
        state = fh.new_world(self.tmp / f"herdr{self.made}")
        fh.add_workspace(state, "w1", label="orc", cwd=self.repo)
        for tab in (self.OLD_TAB, self.OTHER_TAB):
            fh.add_tab(state, tab["tab_id"], ws=tab["workspace_id"], label=tab["label"])
            fh.add_pane(state, self.PANES[tab["tab_id"]], tab=tab["tab_id"], cwd=self.repo)
        fh.install_fake_herdr(state)
        printed = io.StringIO()
        with mock.patch.object(roles, "SHIM_DIR", shim), mock.patch.dict(os.environ, run_support.fake_env()), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = roles.main(["relay-restart", "--prefix", "orc", "--issue", "7"])
        return code, printed.getvalue(), state

    def new_tabs(self, state):
        """跑完以后多出来的标签页（不是 `OLD_TAB`、`OTHER_TAB` 的）。"""
        return [tab for tab in fh.tabs(state) if tab["tab_id"] not in (self.OLD_TAB["tab_id"], self.OTHER_TAB["tab_id"])]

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
                code, printed, state = self.restart(shim, document)
                self.assertEqual(fh.closed(state), [], f"{label}：拦截设置不满足，旧窗口不许关（记到了关闭）")
                self.assertEqual(self.new_tabs(state), [], f"{label}：不许开新窗口")
                self.assertNotEqual(code, 0, f"{label}：要以非 0 退出")
                self.assertTrue(printed.strip(), f"{label}：要打印原因")
                if name is not None:
                    self.assertRegex(printed.replace(str(shim), "<拦截目录>"), names_file(name),
                                     f"{label}：原因里要有文件名 {name}")

        # 保持：拦截设置满足时照旧先关旧窗口、再开新窗口，新窗口带上拦截环境。
        for label, document, expected in (("required，拦截目录完整", "required", "required"), ("off", "off", None)):
            with self.subTest(拦截设置=label + "（保持）"):
                code, printed, state = self.restart(self.shim(), document)
                self.assertEqual(code, 0, f"输出：{printed!r}")
                closed_tabs = [record["tab"] for record in fh.closed(state) if record["what"] == "tab"]
                self.assertEqual(closed_tabs, [self.OLD_TAB["tab_id"]], "要关的正好是旧的接力窗口")
                new_tabs = self.new_tabs(state)
                self.assertEqual([tab["label"] for tab in new_tabs], [self.OLD_TAB["label"]], "要正好开一个新窗口")
                panes = fh.load(state)["machines"][""]["panes"]
                new_panes = [pane for pane, info in panes.items() if info["tab"] == new_tabs[0]["tab_id"]]
                self.assertEqual(len(new_panes), 1, "新窗口里要正好一个窗格")
                new_pane = new_panes[0]
                records = fh.load(state)["records"]
                close_at = [index for index, record in enumerate(records)
                            if record["action"] == "close" and record.get("what") == "tab"
                            and record["tab"] == self.OLD_TAB["tab_id"]]
                run_at = [index for index, record in enumerate(records)
                          if record["action"] == "run" and record["pane"] == new_pane]
                self.assertTrue(close_at and run_at and close_at[0] < run_at[0], "要先关旧窗口、再在新窗口里跑接力")
                self.assertEqual(fh.env_of(state, new_pane).get("LEAD_PRIVACY"), expected)
                self.assertEqual(len(fh.commands_run(state, new_pane)), 1, "接力要在新窗口里重新跑起来")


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
# 领队自己的标签页：label 不以 `orc-` 打头，不碰 `check_tab_availability`。
LEAD_TAB = {"tab_id": "w1:t1", "label": "lead", "workspace_id": "w1"}
# 每个窗格在哪个标签页：各 AI 所在的窗格，和领队给的现成窗格 `OWN_PANE`。
PANE_TABS = {"w1:p1": "w1:t1", "w1:p3": "w1:t3", "w2:p5": "w2:t5", OWN_PANE: "w1:t1"}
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
        install_fake("gh", self.write(self.tmp / "fake_gh.py", FAKE_GH), "FAKE_GH_WORLD", self.world)

        # 假 herdr 的世界：两个工作区，已有的标签页、窗格和 AI；工人接了活就一直在干。
        self.herdr_state = fh.new_world(self.tmp / "herdr")
        for ws in ("w1", "w2"):
            fh.add_workspace(self.herdr_state, ws, label=ws, cwd=self.tmp)
        for tab in (LEAD_TAB, *TABS):
            fh.add_tab(self.herdr_state, tab["tab_id"], ws=tab["workspace_id"], label=tab["label"])
        for pane, tab in PANE_TABS.items():
            fh.add_pane(self.herdr_state, pane, tab=tab, cwd=self.tmp)
        for agent in AGENTS_ON_A_FULL_MACHINE if full else AGENTS_WITH_A_FREE_SLOT:
            fh.add_agent(self.herdr_state, agent["pane_id"], name=agent["name"], status=agent["agent_status"])
        fh.add_reaction(self.herdr_state, on="prompt", who=None, then=[{"status": "working"}])
        fh.install_fake_herdr(self.herdr_state)
        # 跑之前就有的标签页和有 AI 的窗格：读出函数靠它分出新开的。
        self.tabs_before = {tab["tab_id"] for tab in fh.tabs(self.herdr_state)}
        self.agent_panes_before = set(fh.load(self.herdr_state)["machines"][""]["agents"])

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

    def started(self):
        """派工当场起的工人：跑完以后多出来的 AI 的（名字, 窗格），照起的先后。"""
        agents = fh.load(self.herdr_state)["machines"][""]["agents"]
        return [(agent.get("name"), pane) for pane, agent in agents.items() if pane not in self.agent_panes_before]

    def prompted(self):
        """收到提示词的工人：假 herdr 记下的每次发话的（名字, 提示词），照先后。"""
        return [(record["agent"], record["text"])
                for record in fh.load(self.herdr_state)["records"] if record["action"] == "prompt"]

    def new_tabs(self):
        """跑完以后多出来的标签页，照开的先后。"""
        return [tab for tab in fh.tabs(self.herdr_state) if tab["tab_id"] not in self.tabs_before]

    def opened_tabs(self):
        """新开的窗口的名字，照开的先后。"""
        return [tab["label"] for tab in self.new_tabs()]

    def pane_of(self, label):
        """这个新开的窗口里唯一的窗格；没开过这个窗口时是 None。"""
        tabs = [tab["tab_id"] for tab in self.new_tabs() if tab["label"] == label]
        if not tabs:
            return None
        panes = fh.load(self.herdr_state)["machines"][""]["panes"]
        found = [pane for pane, info in panes.items() if info["tab"] in tabs]
        if len(found) != 1:
            self.case.fail(f"新开的窗口 {label} 要正好一个窗格，有 {len(found)} 个")
        return found[0]

    def relay_launches(self):
        """接力是在它自己的窗口里起的（在窗格里跑一行命令）；每起一次，返回 relay.py 收到的参数。"""
        launches = []
        for record in fh.load(self.herdr_state)["records"]:
            if record["action"] != "run":
                continue
            words = shlex.split(record["command"])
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


# ── 重置清得掉默认表已经删掉的角色（#108）──

LEAD_SKILL = ROOT / "skills" / "lead"
# 只在本机表里的角色（默认表早先删掉了它）；两边都没有的名字。
GHOST = "ghost"
NOBODY = "nobody"
# 手工加进本机表的行，照 `roles.py set` 当年写下的样子。
LOCAL_ONLY_ROWS = {
    "ghost": {"use": "opus", "fallback": ["sonnet"], "model": None, "pool": None},
    "wraith": {"by_risk": {"high": {"use": "opus", "model": None, "pool": None}}},
}
# 读表时为这种角色打的那一行；验收只认里头 `is not in the default table` 这几个词。
GHOST_WARNING = "warning: roles.local.json role 'ghost' is not in the default table, ignored"
WRAITH_WARNING = "warning: roles.local.json role 'wraith' is not in the default table, ignored"
NOT_IN_DEFAULT = "is not in the default table"
# 本机表里别的设置，全经 `roles.py` 的命令写出来（合并后合法）：一项顶层设置、一个本机自己加的 agent、
# 两个默认表里有的角色。
OTHER_SETTINGS_COMMANDS = (
    ("top", "set", "max_working_workers", "6"),
    ("agent", "add", "scout", "--kind", "claude", "--family", "anthropic",
     "--args", "--model", "claude-haiku-5-5", "--permission-mode", "auto"),
    ("set", "implement", "codex", "--fallback", "haiku"),
    ("set", "review", "sonnet", "--risk", "low"),
)
# 上面四条命令写出来的本机表。清掉 ghost 以后，本机表要正好是它。
OTHER_SETTINGS = {
    "max_working_workers": 6,
    "agents": {
        "scout": {"kind": "claude", "family": "anthropic",
                  "args": ["--model", "claude-haiku-5-5", "--permission-mode", "auto"]},
    },
    "roles": {
        "implement": {"use": "codex", "fallback": ["haiku"], "model": None, "pool": None},
        "review": {"by_risk": {"low": {"use": "sonnet", "model": None, "pool": None}}},
    },
}
# `apply` 的一条重置项。
RESET_GHOST = [{"role": "ghost", "reset": True}]
# 和本机表文件对不上的 sha256。
WRONG_SHA = "5" * 64
# 等写锁的上限压到 0：锁被占着就立刻报 busy，结论不看机器快慢。
NO_WAIT = {"LEAD_ROLES_LOCK_TIMEOUT_SECONDS": "0"}
# 合并后不合法的一条设置：fixer 指着一个两张表里都没有的 agent。
BROKEN_ROW = {"use": "retired-agent", "fallback": ["haiku"]}
BROKEN_REASON = "role 'fixer' use references unknown agent 'retired-agent'"
# 默认表自己列了 ghost 时的那一行（默认表只许有固定的那几个角色）。
GHOST_IN_DEFAULT_ROW = {"letter": "g", "use": "opus", "fallback": ["sonnet"]}
WORKER_108 = "orc-x108"
PROMPT_108 = "Read and follow briefs/implement.md exactly. Parameters: ISSUE=108 BRANCH=issue-108 TARGET=dev."


def default_table(directory, also=None):
    """临时的默认表：检出里的 `roles.json` 和 `briefs/` 各拷一份（不读已投递的那份）。
    `also` 是往默认表里多列的角色（名字到那一行），连它的任务书一起补上。返回表的路径。"""
    directory.mkdir(parents=True)
    shutil.copytree(LEAD_SKILL / "briefs", directory / "briefs")
    table = directory / "roles.json"
    shutil.copy2(LEAD_SKILL / "roles.json", table)
    if also:
        document = json.loads(table.read_text(encoding="utf-8"))
        for name, row in also.items():
            document["roles"][name] = row
            (directory / "briefs" / f"{name}.md").write_text(f"# {name}\n", encoding="utf-8")
        table.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return table


class RoleTables:
    """一套临时的角色表：默认表，和拷自底稿、再手工加了几行的本机表。每造一个就是新的一套，互不相干。

    本机真的那张角色表不读也不写：`roles.py` 经这里给的两个环境变量找表，命令一律不带 `--table`。"""

    def __init__(self, directory, table, template, local_only, broken):
        self.directory = directory
        config = directory / "config"
        # 底稿连它的改动记录一起拷：和一台用了一阵子的机器一样，本机表旁边已经有几条记录。
        shutil.copytree(template, config)
        self.local = config / "roles.local.json"
        self.env = {
            "LEAD_ROLES_DEFAULT_TABLE": str(table),
            "LEAD_ROLES_LOCAL": str(self.local),
            "LEAD_STATE_DIR": str(directory / "state"),
        }
        document = self.table()
        for name in local_only:
            document["roles"][name] = LOCAL_ONLY_ROWS[name]
        if broken:
            document["roles"]["fixer"] = BROKEN_ROW
        self.local.write_text(json.dumps(document, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def run(self, *arguments, env=None):
        """跑一次 `roles.py <arguments…>`。"""
        return lead("roles.py", *arguments, cwd=self.directory, env={**self.env, **(env or {})})

    def apply(self, changes, sha=None, env=None):
        """跑一次 `roles.py apply`；`--expect-sha256` 不另给时，用本机表文件现在的 sha256。"""
        return self.run("apply", "--expect-sha256", sha or self.sha(), "--changes",
                        json.dumps(changes, ensure_ascii=False), env=env)

    def bytes(self):
        return self.local.read_bytes()

    def table(self):
        return json.loads(self.local.read_text(encoding="utf-8"))

    def sha(self):
        return hashlib.sha256(self.bytes()).hexdigest()

    def history(self):
        """`roles.py history --json` 列出的改动记录。"""
        done = self.run("history", "--json")
        if done.code != 0:
            raise AssertionError(f"roles.py history --json 没跑成（退出码 {done.code}）：{done.err.strip()}")
        return json.loads(done.out)

    @contextlib.contextmanager
    def lock_held(self):
        """占住本机表的写锁（`roles.py` 用的那个锁文件：本机表文件名后面加 `.lock`），出了 with 就放。"""
        descriptor = os.open(f"{self.local}.lock", os.O_CREAT | os.O_RDWR, 0o600)
        try:
            fcntl.flock(descriptor, fcntl.LOCK_EX | fcntl.LOCK_NB)
            yield
        finally:
            os.close(descriptor)


class LocalOnlyRoleTest(unittest.TestCase):
    """本机表里留着一个默认表已经删掉的角色 `ghost`（#108）。

    每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
    其余的行今天不通过，等实现。"""

    maxDiff = None

    @classmethod
    def setUpClass(cls):
        super().setUpClass()
        cls.base = Path(tempfile.mkdtemp(prefix="lead-roles-reset-")).resolve()
        cls.addClassCleanup(shutil.rmtree, cls.base, ignore_errors=True)
        cls.made = 0
        cls.default = default_table(cls.base / "skill")
        # 本机表的底稿：四条命令各跑一次，以后每套表拷一份。
        cls.template = cls.base / "template"
        env = {"LEAD_ROLES_DEFAULT_TABLE": str(cls.default),
               "LEAD_ROLES_LOCAL": str(cls.template / "roles.local.json")}
        for command in OTHER_SETTINGS_COMMANDS:
            done = lead("roles.py", *command, cwd=cls.base, env=env)
            if done.code != 0:
                raise AssertionError(
                    f"夹具：roles.py {' '.join(command)} 没跑成（退出码 {done.code}）：{done.err.strip()}")
        written = json.loads((cls.template / "roles.local.json").read_text(encoding="utf-8"))
        if written != OTHER_SETTINGS:
            raise AssertionError(f"夹具：四条命令写出来的本机表和 OTHER_SETTINGS 对不上：{written!r}")

    def tables(self, local_only=(GHOST,), broken=False, default_also=None):
        """新的一套表。`local_only` 是本机表里多出来的、默认表没有的角色；`broken` 再加一条合并后不合法的设置；
        `default_also` 给了就另造一张多列了这些角色的默认表。"""
        cls = type(self)
        cls.made += 1
        directory = cls.base / f"tables{cls.made}"
        directory.mkdir()
        table = cls.default if default_also is None else default_table(directory / "skill", default_also)
        return RoleTables(directory, table, cls.template, local_only, broken)

    def assert_untouched(self, tables, before, history, label):
        """被拒的命令没有写：本机表文件逐字节没变，改动记录也没多。"""
        self.assertEqual(tables.bytes(), before, f"{label}：本机表文件不许变")
        self.assertEqual(tables.history(), history, f"{label}：不许多出改动记录")

    def test_reset_clears_a_role_the_default_table_no_longer_has(self):
        """验收 2、3（要做的事 1、3）：本机表里有默认表没有的 ghost，还有默认表里有的角色的设置。清之前 `show`
        退出 0、标准错误里有那行 warning；`reset ghost` 退出 0、标准输出是 `reset: ghost`；之后本机表里没有
        ghost，别的设置原样还在；再 `show` 退出 0，标准错误里没有 `is not in the default table`。"""
        tables = self.tables()
        shown = tables.run("show")
        with self.subTest(看="清之前 show 有那行 warning（保持）"):
            self.assertEqual(shown.code, 0, shown.err)
            self.assertIn(GHOST_WARNING, shown.err.splitlines())

        done = tables.run("reset", GHOST)
        with self.subTest(看="reset ghost 退出 0，标准输出是 reset: ghost"):
            self.assertEqual((done.code, done.out), (0, "reset: ghost\n"), done.err)
        with self.subTest(看="本机表里没有 ghost，别的设置原样还在"):
            self.assertEqual(tables.table(), OTHER_SETTINGS)

        shown = tables.run("show")
        with self.subTest(看="清之后 show 没有那行 warning"):
            self.assertEqual(shown.code, 0, shown.err)
            self.assertNotIn(NOT_IN_DEFAULT, shown.err)

    def test_reset_still_refuses_a_name_neither_table_has(self):
        """验收 4（要做的事 1 后半）：`reset nobody`（两边都没有）退出 2，标准错误是 `unknown role 'nobody'`，
        本机表文件逐字节没变、不留记录。同一张表上 ghost 清得掉：拒的是两边都没有的名字，不是「默认表里没有」。"""
        tables = self.tables()
        before, history = tables.bytes(), tables.history()
        done = tables.run("reset", NOBODY)
        with self.subTest(名字="nobody：两边都没有（保持）"):
            self.assertEqual((done.code, done.out, done.err), (2, "", "unknown role 'nobody'\n"))
            self.assert_untouched(tables, before, history, "reset nobody")

        done = tables.run("reset", GHOST)
        with self.subTest(名字="ghost：只在本机表里"):
            self.assertEqual((done.code, done.out), (0, "reset: ghost\n"), done.err)

    def test_reset_removes_only_the_role_it_names(self):
        """要做的事 1：删掉的是「本机那一条」。本机表里有两个默认表没有的角色时，`reset ghost` 只清 ghost：
        另一个（wraith）的设置还在，`show` 也还为它打那行 warning，不再为 ghost 打。"""
        tables = self.tables(local_only=(GHOST, "wraith"))
        done = tables.run("reset", GHOST)
        self.assertEqual((done.code, done.out), (0, "reset: ghost\n"), done.err)
        kept = {**OTHER_SETTINGS, "roles": {**OTHER_SETTINGS["roles"], "wraith": LOCAL_ONLY_ROWS["wraith"]}}
        self.assertEqual(tables.table(), kept)
        shown = tables.run("show")
        self.assertEqual(shown.code, 0, shown.err)
        self.assertEqual([line for line in shown.err.splitlines() if NOT_IN_DEFAULT in line], [WRAITH_WARNING])

    def test_apply_reset_item_clears_a_role_the_default_table_no_longer_has(self):
        """验收 5（要做的事 2 前半、3）：`apply` 带 `--expect-sha256`（当前本机表文件的 sha256）和一条
        `{"role": "ghost", "reset": true}`，退出 0，ghost 没了，别的设置还在，之后 `show` 没有那行 warning。
        同一批里再带一条给默认表里的角色的改动，两条都写进去。"""
        with self.subTest(一批="只有一条重置"):
            tables = self.tables()
            done = tables.apply(RESET_GHOST)
            self.assertEqual(done.code, 0, done.out + done.err)
            self.assertEqual(tables.table(), OTHER_SETTINGS)
            shown = tables.run("show")
            self.assertEqual(shown.code, 0, shown.err)
            self.assertNotIn(NOT_IN_DEFAULT, shown.err)

        with self.subTest(一批="重置 ghost，同时给默认表里的 fixer 改 agent"):
            tables = self.tables()
            done = tables.apply(RESET_GHOST + [{"role": "fixer", "agent": "codex"}])
            self.assertEqual(done.code, 0, done.out + done.err)
            document = tables.table()
            fixer = document.get("roles", {}).pop("fixer", {})
            self.assertEqual(document, OTHER_SETTINGS, "ghost 清掉，原有的设置原样还在")
            self.assertEqual(fixer.get("use"), "codex", "同一批里的另一条改动也要写进去")

    def test_apply_still_refuses_what_is_not_a_reset_of_a_local_role(self):
        """验收 6（要做的事 2 后半，不变式）：`apply` 给 ghost 改 agent 照旧拒绝（输出里有 `unknown role 'ghost'`），
        本机表文件逐字节没变；重置项的名字两边都没有，也照旧拒绝。放行的只是重置项：同一批里先重置 ghost、
        再给 ghost 改 agent，被拒的是第 2 条，整批不写。"""
        rows = (
            ("给 ghost 改 agent（保持）", [{"role": "ghost", "agent": "codex"}], "unknown role 'ghost'"),
            ("重置一个两边都没有的名字（保持）", [{"role": "nobody", "reset": True}], "unknown role 'nobody'"),
            ("先重置 ghost、再给 ghost 改 agent",
             RESET_GHOST + [{"role": "ghost", "agent": "codex"}], "item 2: unknown role 'ghost'"),
        )
        for label, changes, said in rows:
            with self.subTest(一批=label):
                tables = self.tables()
                before, history = tables.bytes(), tables.history()
                done = tables.apply(changes)
                self.assertEqual(done.code, 2, done.out + done.err)
                self.assertIn(said, done.out + done.err)
                self.assert_untouched(tables, before, history, label)

    def test_expect_sha256_still_guards_the_reset_of_a_local_only_role(self):
        """要做的事 4（`--expect-sha256` 照旧走）：带的 sha256 和本机表文件对不上时，清 ghost 的 `reset`、`apply`
        都以 `conflict:` 拒绝、退出 3、不写；对得上时照常清掉。"""
        rows = (
            ("reset ghost（保持）", lambda tables: tables.run("reset", GHOST, "--expect-sha256", WRONG_SHA)),
            ("apply 的重置项", lambda tables: tables.apply(RESET_GHOST, sha=WRONG_SHA)),
        )
        for label, act in rows:
            with self.subTest(sha256对不上=label):
                tables = self.tables()
                before, history = tables.bytes(), tables.history()
                found = hashlib.sha256(before).hexdigest()
                done = act(tables)
                self.assertEqual(done.code, 3, done.out + done.err)
                self.assertIn(f"conflict: expected {WRONG_SHA} found {found}", done.err.splitlines())
                self.assert_untouched(tables, before, history, label)

        with self.subTest(sha256对得上="reset ghost"):
            tables = self.tables()
            done = tables.run("reset", GHOST, "--expect-sha256", tables.sha())
            self.assertEqual((done.code, done.out), (0, "reset: ghost\n"), done.err)
            self.assertEqual(tables.table(), OTHER_SETTINGS)

    def test_write_lock_still_guards_the_reset_of_a_local_only_role(self):
        """要做的事 4（写锁照旧走）：别人占着本机表的写锁时，清 ghost 的 `reset`、`apply` 都报 `busy:`、退出 3、
        不写；锁放开以后同一条 `apply` 就清得掉。第一行是对照：占的确实是 `roles.py` 用的那把锁。"""
        rows = (
            ("对照：reset implement（保持）", lambda tables: tables.run("reset", "implement", env=NO_WAIT)),
            ("reset ghost（保持）", lambda tables: tables.run("reset", GHOST, env=NO_WAIT)),
            ("apply 的重置项", lambda tables: tables.apply(RESET_GHOST, env=NO_WAIT)),
        )
        for label, act in rows:
            with self.subTest(写锁被占着=label):
                tables = self.tables()
                before, history = tables.bytes(), tables.history()
                with tables.lock_held():
                    done = act(tables)
                self.assertEqual(done.code, 3, done.out + done.err)
                self.assertEqual(done.err[:5], "busy:", done.err)
                self.assert_untouched(tables, before, history, label)

        with self.subTest(写锁放开以后="同一条 apply 的重置项"):
            tables = self.tables()
            with tables.lock_held():
                held = tables.apply(RESET_GHOST, env=NO_WAIT)
            done = tables.apply(RESET_GHOST, env=NO_WAIT)
            self.assertEqual((held.code, done.code), (3, 0), held.out + held.err + done.out + done.err)
            self.assertEqual(tables.table(), OTHER_SETTINGS)

    def test_reset_of_a_local_only_role_leaves_a_snapshot_to_restore(self):
        """要做的事 4（快照照旧留）：清 ghost 的那次写多出正好一条改动记录，记录里的 sha256 是写回后的本机表；
        照这条记录 `restore`，本机表回到清之前的样子（逐字节）。`reset` 和 `apply` 的重置项各一行。"""
        rows = (
            ("reset ghost", lambda tables: tables.run("reset", GHOST)),
            ("apply 的重置项", lambda tables: tables.apply(RESET_GHOST)),
        )
        for label, act in rows:
            with self.subTest(命令=label):
                tables = self.tables()
                before, history = tables.bytes(), tables.history()
                done = act(tables)
                self.assertEqual(done.code, 0, done.out + done.err)
                added = [record for record in tables.history() if record not in history]
                self.assertEqual(len(added), 1, f"{label}：要多出正好一条改动记录；多出来的：{added!r}")
                self.assertEqual(added[0].get("sha256"), tables.sha(), "记录里的 sha256 是写回后的本机表文件")
                back = tables.run("restore", added[0]["at"])
                self.assertEqual(back.code, 0, back.out + back.err)
                self.assertEqual(tables.bytes(), before, "照这条记录恢复，要回到清之前的本机表")

    def test_merged_table_is_still_validated_before_the_reset_is_written(self):
        """要做的事 4（写回前对合并结果的校验照旧走）：本机表里另有一条合并后不合法的设置（fixer 指着一个不存在的
        agent）时，清 ghost 的 `reset`、`apply` 和重置默认表里的角色一样被校验拦下：退出 4，报出那条问题，不写。"""
        rows = (
            ("对照：reset implement（保持）", lambda tables: tables.run("reset", "implement")),
            ("reset ghost", lambda tables: tables.run("reset", GHOST)),
            ("apply 的重置项", lambda tables: tables.apply(RESET_GHOST)),
        )
        for label, act in rows:
            with self.subTest(合并后不合法=label):
                tables = self.tables(broken=True)
                before, history = tables.bytes(), tables.history()
                done = act(tables)
                self.assertEqual(done.code, 4, done.out + done.err)
                self.assertIn(BROKEN_REASON, done.err.splitlines())
                self.assert_untouched(tables, before, history, label)

    def test_each_unknown_role_site_treats_a_local_only_role_as_the_issue_lists(self):
        """同一规则的其他地方：`git grep -n 'unknown role' -- skills/lead/scripts/roles.py` 的九处各一行，
        每行一套新的表。只有 `reset` 和 `apply` 的重置项改成认本机表里的 ghost；`set`、`get`、`letter`、派工、
        派工的 `--pin` 和 `--pick`、默认表自己的校验照旧只认默认表里的角色。"""
        accepted = (
            ("reset（command_reset）", lambda tables: tables.run("reset", GHOST)),
            ("apply 的重置项（parse_apply_changes）", lambda tables: tables.apply(RESET_GHOST)),
        )
        for label, act in accepted:
            with self.subTest(哪一处=label):
                tables = self.tables()
                done = act(tables)
                self.assertEqual(done.code, 0, done.out + done.err)
                self.assertEqual(tables.table(), OTHER_SETTINGS)

        def dispatch(role, *extra):
            return lambda tables: tables.run(
                "dispatch", role, "--name", WORKER_108, "--pane", OWN_PANE, "--prompt", PROMPT_108,
                "--coord-dir", str(tables.directory / "coord"), *extra)

        # （哪一处, 命令, 退出码, 哪一路输出, 里头要有的一整行）
        refused = (
            ("set（command_set，保持）", lambda tables: tables.run("set", GHOST, "codex"),
             2, "err", "unknown role 'ghost'"),
            ("get（保持）", lambda tables: tables.run("get", GHOST), 2, "err", "unknown role 'ghost'"),
            ("letter（保持）", lambda tables: tables.run("letter", GHOST), 2, "err", "unknown role 'ghost'"),
            ("派工（保持）", dispatch(GHOST), 4, "out", "failed: unknown role 'ghost'"),
            ("派工的 --pin（validate_pins，保持）", dispatch("implement", "--pin", "ghost=codex"),
             4, "out", "failed: pin unknown role ghost"),
            ("派工的 --pick（validate_picks，保持）", dispatch("implement", "--pick", "ghost=codex"),
             4, "out", "failed: pick unknown role ghost"),
        )
        for label, act, code, stream, line in refused:
            with self.subTest(哪一处=label):
                tables = self.tables()
                before, history = tables.bytes(), tables.history()
                done = act(tables)
                self.assertEqual(done.code, code, done.out + done.err)
                self.assertIn(line, getattr(done, stream).splitlines())
                self.assert_untouched(tables, before, history, label)

        # 默认表自己列了 ghost：默认表只许有固定的那几个角色，这张表不合法，重置也不拿它当依据。
        with self.subTest(哪一处="默认表自己的校验（validate_table，保持）"):
            tables = self.tables(default_also={GHOST: GHOST_IN_DEFAULT_ROW})
            before, history = tables.bytes(), tables.history()
            done = tables.run("reset", GHOST)
            self.assertEqual(done.code, 4, done.out + done.err)
            self.assertIn("unknown role 'ghost' in roles", done.err.splitlines())
            self.assert_untouched(tables, before, history, "默认表自己列了 ghost")


# ---------------------------------------------------------------------------------------------- #144

LAUNCH_ISSUE = "7"
LAUNCH_WORKER = "orc-x7"
LAUNCH_RELAY_TAB = "orc-q7"
# 检出里的外壳目录：拦截环境的 `PATH` 拿它打头。
CHECKOUT_SHIM = run_support.CHECKOUT / "skills" / "lead" / "scripts" / "shim"
LAUNCH_TAB_LINE = re.compile(r"tab: (\S+) pane: (\S+)")
LAUNCH_RELAY_LINE = re.compile(r"relay: (\S+)")
# 一次性的 herdr：`tab create` 照真 herdr 的样子把全部参数回显进报错、退出 1；别的命令原样交给假 herdr。
# `@PYTHON@`、`@FAKE_HERDR@` 在写文件时换成解释器路径和假 herdr 的路径（后者是 Python 字面量）。
ECHOING_HERDR = """#!@PYTHON@
import json
import os
import sys

args = sys.argv[1:]
if args[:2] == ["tab", "create"]:
    error = {"error": {"code": "invalid_request", "message": " ".join(args)}}
    sys.stderr.write(json.dumps(error) + "\\n")
    sys.exit(1)
fake = @FAKE_HERDR@
os.execv(fake, [fake, *args])
"""


class LaunchViaBaseTest(unittest.TestCase):
    """#144：`roles.py tab`、`dispatch --new-tab`、`relay-restart` 开新窗口改调底座的 `terminal.launch`。

    前四条：`tab create` 失败时 herdr 回显的参数里带着拦截环境，输出里只许见到 `<env>`，不许见到外壳目录；
    只读实例下一个窗口都不开。后三条：新窗口的环境就是拦截环境，同样的键、同样的值、同样的次序。
    """

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="launch-via-base-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.worktree_root = self.tmp / "worktrees"
        self.worktree_root.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
        path_before = run_support.fake_env()["PATH"].split(os.pathsep)
        self.herdr = make_world(self.tmp)
        added = [entry for entry in run_support.fake_env()["PATH"].split(os.pathsep) if entry not in path_before]
        # 假 herdr 所在的目录：装之后 PATH 上多出来的、里面有 `herdr` 这个文件的那一项。
        herdr_dirs = [entry for entry in added if (Path(entry) / "herdr").is_file()]
        self.assertEqual(len(herdr_dirs), 1, "装假 herdr 以后 PATH 上多出来的目录里，有 herdr 的不是正好一项")
        self.fake_herdr_dir = Path(herdr_dirs[0])
        self.github = make_github(self.tmp)
        self.env = base_env(self.tmp)

    # ------------------------------------------------------------------ 夹具

    def write_privacy(self, value):
        (self.coord / "dispatch.json").write_text(json.dumps({"privacy": value}) + "\n", encoding="utf-8")

    def roles(self, *args, env=None, path_first=()):
        return run_support.lead("roles.py", *args, cwd=self.project, env=self.env if env is None else env,
                                path_first=path_first)

    def tab_args(self):
        return ["tab", "--prefix", "orc", "--issue", LAUNCH_ISSUE, "--cwd", str(self.project)]

    def restart_args(self):
        return ["relay-restart", "--prefix", "orc", "--issue", LAUNCH_ISSUE]

    def echoing_herdr(self):
        """装一个一次性的 `herdr`（见 `ECHOING_HERDR`），返回它所在的目录，经 `path_first` 放到最前面。"""
        directory = Path(tempfile.mkdtemp())
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "herdr"
        fake = str(self.fake_herdr_dir / "herdr")
        program.write_text(
            ECHOING_HERDR.replace("@PYTHON@", sys.executable).replace("@FAKE_HERDR@", repr(fake)), encoding="utf-8")
        program.chmod(0o755)
        return directory

    def stopped_relay(self):
        """照 `tests/lead/test_base_relay_tab.py` 的 `RelayRestartCase` 摆一个停住的接力：旧标签页 `orc-q7` 还在，
        记下的进程号已经结束。"""
        fh.add_tab(self.herdr, "w1:t3", ws="w1", label=LAUNCH_RELAY_TAB)
        fh.add_pane(self.herdr, "w1:p3", tab="w1:t3", cwd=self.project)
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=TIMEOUT)
        state = {
            "pid": finished.pid,
            "step": "woken",
            "launch_args": [
                "--issue", LAUNCH_ISSUE, "--prefix", "orc", "--repo", str(self.project), "--target", "dev",
                "--worktree-root", str(self.worktree_root), "--risk", "high", "--start", "test-writer",
            ],
        }
        (self.coord / "relay-7.json").write_text(json.dumps(state, indent=2) + "\n", encoding="utf-8")

    def assert_echo_hidden(self, done):
        """退出 4；标准输出和标准错误合起来不含检出里的外壳目录，含 `<env>`。"""
        both = done.out + done.err
        self.assertEqual(done.code, 4, "退出码不是 4")
        self.assertFalse(str(CHECKOUT_SHIM) in both, "标准输出或标准错误里带了检出里外壳目录的路径")
        self.assertTrue("<env>" in both, "标准输出或标准错误里没有 <env>")

    def assert_env_is_guard_env(self, pane):
        """新窗格的环境正好是 `LEAD_PRIVACY`、`PATH` 两个键，值是 `required` 和外壳目录加子进程收到的整串 `PATH`。"""
        env = fh.env_of(self.herdr, pane)
        # `run.lead` 不带 `path_first` 时，子进程的 PATH 就是 `run.fake_env()["PATH"]`。
        expected_path = str(CHECKOUT_SHIM) + os.pathsep + run_support.fake_env()["PATH"]
        self.assertEqual(list(env), ["LEAD_PRIVACY", "PATH"], "新窗格环境的键或次序不对")
        self.assertTrue(env["LEAD_PRIVACY"] == "required", "新窗格的 LEAD_PRIVACY 不是 required")
        self.assertTrue(env["PATH"] == expected_path, "新窗格的 PATH 不是外壳目录后面跟子进程收到的整串 PATH")

    # ------------------------------------------------------------------ 第 1 步第 1 小条：报错回显不带 PATH

    def test_tab_create_echo_does_not_print_path(self):
        self.write_privacy("required")

        done = self.roles(*self.tab_args(), path_first=[self.echoing_herdr()])

        self.assert_echo_hidden(done)

    def test_dispatch_tab_create_echo_does_not_print_path(self):
        self.write_privacy("required")

        done = self.roles(*dispatch_args(self.project, self.worktree), path_first=[self.echoing_herdr()])

        self.assert_echo_hidden(done)

    def test_relay_restart_tab_create_echo_does_not_print_path(self):
        self.write_privacy("required")
        self.stopped_relay()

        done = self.roles(*self.restart_args(), path_first=[self.echoing_herdr()])

        self.assert_echo_hidden(done)

    def test_readonly_tab_opens_nothing(self):
        before = fh.tabs(self.herdr)

        done = self.roles(*self.tab_args(), env={**self.env, "ORCBOARD_READONLY": "1"})

        self.assertEqual(done.code, 4, "只读实例下 roles.py tab 的退出码不是 4")
        self.assertTrue(fh.tabs(self.herdr) == before, "只读实例下假 herdr 里的标签页变了")

    # ------------------------------------------------------------------ 第 1 步第 2 小条：新窗口的环境整个比一遍

    def test_tab_env_is_exactly_the_guard_env(self):
        self.write_privacy("required")

        done = self.roles(*self.tab_args())

        self.assertEqual(done.code, 0, "roles.py tab 的退出码不是 0")
        lines = done.out.splitlines()
        match = LAUNCH_TAB_LINE.fullmatch(lines[0]) if len(lines) == 1 else None
        self.assertTrue(match is not None, "标准输出不是恰好一行 tab: <标签页> pane: <窗格>")
        self.assert_env_is_guard_env(match[2])

    def test_dispatch_new_tab_env_is_exactly_the_guard_env(self):
        self.write_privacy("required")
        fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])

        done = self.roles(*dispatch_args(self.project, self.worktree))

        self.assertEqual(done.code, 0, "roles.py dispatch --new-tab 的退出码不是 0")
        self.assert_env_is_guard_env(LAUNCH_WORKER)

    def test_relay_restart_env_is_exactly_the_guard_env(self):
        self.write_privacy("required")
        self.stopped_relay()

        done = self.roles(*self.restart_args())

        self.assertEqual(done.code, 0, "roles.py relay-restart 的退出码不是 0")
        lines = done.out.splitlines()
        match = LAUNCH_RELAY_LINE.fullmatch(lines[-1]) if lines else None
        self.assertTrue(match is not None, "标准输出最后一行不是 relay: <窗格>")
        self.assert_env_is_guard_env(match[1])


# 一次性的 herdr 包装：首次 `agent wait` 模拟 herdr 丢掉名字（返回 `agent_not_found`），
# 只有在看到第二次 `agent start` 后才记下重启完成并把后续 `agent wait` 交回假 herdr。
RESTART_AFTER_NOT_FOUND_HERDR = """#!@PYTHON@
import json
import os
import sys
from pathlib import Path

args = sys.argv[1:]
state_dir = Path(@STATE_DIR@)
started_once = state_dir / "started_once"
restarted = state_dir / "restarted"
fake = @FAKE_HERDR@

if args[:2] == ["agent", "wait"]:
    if not restarted.exists():
        error = {"error": {"code": "agent_not_found", "message": "agent target not found"}}
        sys.stderr.write(json.dumps(error) + "\\n")
        sys.exit(1)
    os.execv(fake, [fake, *args])

if args[:2] == ["agent", "start"]:
    if started_once.exists():
        restarted.write_text("ok", encoding="utf-8")
        sys.stdout.write(json.dumps({"id": "cli:agent:start", "result": {"type": "ok"}}) + "\\n")
        sys.exit(0)
    started_once.write_text("ok", encoding="utf-8")

os.execv(fake, [fake, *args])
"""


class DispatchAndRestartPathsViaBaseTest(unittest.TestCase):
    """#146 / PR #202 领队裁定补测：起 AI、答启动弹窗、agy 换号前置与 `relay-restart` 关旧页五条路径。"""

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="roles-base-paths-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.worktree_root = self.tmp / "worktrees"
        self.worktree_root.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        self.table = make_roles(self.tmp)
        path_before = run_support.fake_env()["PATH"].split(os.pathsep)
        self.herdr = make_world(self.tmp)
        added = [entry for entry in run_support.fake_env()["PATH"].split(os.pathsep) if entry not in path_before]
        herdr_dirs = [entry for entry in added if (Path(entry) / "herdr").is_file()]
        self.assertEqual(len(herdr_dirs), 1, "装假 herdr 以后 PATH 上多出来的目录里，有 herdr 的不是正好一项")
        self.fake_herdr_dir = Path(herdr_dirs[0])
        self.github = make_github(self.tmp)
        self.env = {
            **base_env(self.tmp),
            "LEAD_ROLES_LOCAL": str(self.tmp / "roles" / "local.json"),
        }

    def tab_ids(self):
        return {tab["tab_id"] for tab in fh.tabs(self.herdr)}

    def assert_closed_new_tab(self, before):
        closed_tabs = [record["tab"] for record in fh.closed(self.herdr) if record["what"] == "tab"]
        self.assertEqual(len(closed_tabs), 1, closed_tabs)
        self.assertNotIn(closed_tabs[0], before)
        self.assertEqual(self.tab_ids(), before)

    def update_roles_table(self, *, agents=None, implement=None, claude_usage_threshold=None):
        table = json.loads(self.table.read_text(encoding="utf-8"))
        if agents is not None:
            table["agents"].update(agents)
        if implement is not None:
            table["roles"]["implement"].update(implement)
        if claude_usage_threshold is not None:
            table["claude_usage_threshold"] = claude_usage_threshold
        self.table.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def stopped_relay(self):
        fh.add_tab(self.herdr, "w1:t3", ws="w1", label=LAUNCH_RELAY_TAB)
        fh.add_pane(self.herdr, "w1:p3", tab="w1:t3", cwd=self.project)
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=TIMEOUT)
        state = {
            "pid": finished.pid,
            "step": "woken",
            "launch_args": [
                "--issue", LAUNCH_ISSUE, "--prefix", "orc", "--repo", str(self.project), "--target", "dev",
                "--worktree-root", str(self.worktree_root), "--risk", "high", "--start", "test-writer",
            ],
        }
        (self.coord / f"relay-{LAUNCH_ISSUE}.json").write_text(
            json.dumps(state, indent=2) + "\n", encoding="utf-8"
        )

    def test_busy_pane_retries_start_until_ready(self):
        fh.add_failure(self.herdr, command="agent start", who=LAUNCH_WORKER, code="agent_pane_busy", times=1)
        fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])
        env = {
            **self.env,
            "LEAD_PANE_BUSY_TIMEOUT_SECONDS": str(max(2.0, 2.0 * clock.SCALE)),
            "LEAD_PANE_BUSY_INTERVAL_SECONDS": "0",
        }

        done = run_support.lead(
            "roles.py", *dispatch_args(self.project, self.worktree), cwd=self.project, env=env
        )

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertTrue(
            any(line.startswith(f"started: name={LAUNCH_WORKER} ") for line in done.out.splitlines()),
            done.out,
        )
        self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [BRIEF])

    def test_agy_subprocess_timeout_without_code_falls_back_to_next_agent(self):
        self.update_roles_table(
            agents={
                "a_agy": {"kind": "agy", "args": [], "family": "google"},
                "w": {"kind": "claude", "args": list(MODEL_ARGS), "family": "anthropic"},
            },
            implement={"use": "a_agy", "fallback": ["w"]},
            claude_usage_threshold="off",
        )
        fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])

        def run_with_agy_timeout(cmd, *args, **kwargs):
            if (
                isinstance(cmd, (list, tuple))
                and cmd[:3] == ["herdr", "agent", "start"]
                and "--kind" in cmd
                and "--pane" in cmd
            ):
                kind_idx = cmd.index("--kind")
                pane_idx = cmd.index("--pane")
                if kind_idx + 1 < len(cmd) and cmd[kind_idx + 1] == "agy" and pane_idx + 1 < len(cmd):
                    fh.set_screen(self.herdr, cmd[pane_idx + 1], "Individual quota reached\nResets in 1h.\n")
                    raise subprocess.TimeoutExpired(cmd, 40)
            return REAL_RUN(cmd, *args, **kwargs)

        previous = os.getcwd()
        os.chdir(self.project)
        self.addCleanup(os.chdir, previous)
        env = {
            **run_support.fake_env(),
            **self.env,
            "HOME": str(self.tmp),
            "LEAD_ROLES_LOCAL": str(self.tmp / "roles" / "local.json"),
            "ACCOUNT_POOL_STATE_DIR": str(self.tmp / "pool-state"),
            "LEAD_POOL_SCRIPT": str(self.tmp / "no-pool.py"),
            "CLAUDE_LIMITS_FILE": str(self.tmp / "no-claude-limits.json"),
            "CLAUDE_CONFIG_PATH": str(self.tmp / "no-claude-config.json"),
            "CLAUDE_DIR": str(self.tmp / "no-claude-dir"),
            "CODEX_HOME": str(self.tmp / "codex-home"),
        }
        out_buf = io.StringIO()
        err_buf = io.StringIO()
        with mock.patch("subprocess.run", side_effect=run_with_agy_timeout), \
                mock.patch.dict(os.environ, env, clear=False), \
                contextlib.redirect_stdout(out_buf), contextlib.redirect_stderr(err_buf):
            code = roles.main(dispatch_args(self.project, self.worktree))

        out = out_buf.getvalue()
        err = err_buf.getvalue()
        self.assertEqual(code, 0, out + err)
        self.assertTrue(
            any(
                line.startswith(f"started: name={LAUNCH_WORKER} ") and "agent=w " in line
                for line in out.splitlines()
            ),
            out,
        )
        agents = fh.load(self.herdr)["machines"][""]["agents"]
        started = [agent for agent in agents.values() if agent.get("name") == LAUNCH_WORKER]
        self.assertEqual(len(started), 1, agents)
        self.assertEqual(started[0]["kind"], "claude")
        self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [BRIEF])

    def test_answer_startup_dialogs_restarts_agent_after_agent_not_found_wait(self):
        fh.add_failure(
            self.herdr, command="agent start", who=LAUNCH_WORKER, code="agent_not_ready", apply=True, times=1
        )
        fh.add_reaction(self.herdr, on="start", who=LAUNCH_WORKER, then=[{"screen": TRUST_DIALOG}])
        fh.add_reaction(self.herdr, on="send-keys", who=LAUNCH_WORKER, key="enter", then=[{"screen": EMPTY_INPUT}])
        fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])

        wrapper_dir = self.tmp / "wrap-herdr"
        wrapper_state = self.tmp / "wrap-state"
        wrapper_dir.mkdir()
        wrapper_state.mkdir()
        program = wrapper_dir / "herdr"
        fake = str(self.fake_herdr_dir / "herdr")
        program.write_text(
            RESTART_AFTER_NOT_FOUND_HERDR
            .replace("@PYTHON@", sys.executable)
            .replace("@STATE_DIR@", repr(str(wrapper_state)))
            .replace("@FAKE_HERDR@", repr(fake)),
            encoding="utf-8",
        )
        program.chmod(0o755)
        env = {
            **self.env,
            "LEAD_STARTUP_DIALOG_POLL_SECONDS": str(max(1.0, 1.0 * clock.SCALE)),
        }

        done = run_support.lead(
            "roles.py",
            *dispatch_args(self.project, self.worktree),
            cwd=self.project,
            env=env,
            path_first=[wrapper_dir],
        )

        self.assertEqual(done.code, 0, done.out + done.err)
        self.assertTrue(
            any(line.startswith(f"started: name={LAUNCH_WORKER} ") for line in done.out.splitlines()),
            done.out,
        )
        self.assertEqual(fh.keys(self.herdr, LAUNCH_WORKER), ["enter"])
        self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [BRIEF])

    def test_agy_swap_run_line_failure_prints_failed_and_closes_new_tab(self):
        self.update_roles_table(
            agents={"v": {"kind": "agy", "args": [], "family": "google", "launcher": "agy-swap-run"}},
            implement={"use": "v"},
        )
        bin_dir = self.tmp / "bin"
        bin_dir.mkdir()
        stub = bin_dir / "agy-swap"
        stub.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        stub.chmod(0o755)
        fh.add_failure(self.herdr, command="pane run", stderr="pane run failed", exit=1)
        fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])
        before = self.tab_ids()

        done = run_support.lead(
            "roles.py",
            *dispatch_args(self.project, self.worktree),
            cwd=self.project,
            env=self.env,
            path_first=[bin_dir],
        )

        self.assertEqual(done.code, 4, done.out + done.err)
        failed_lines = [line for line in done.out.splitlines() if line.startswith("failed: ")]
        self.assertEqual(len(failed_lines), 1, done.out)
        self.assertIn("pane run failed", failed_lines[0])
        self.assert_closed_new_tab(before)
        self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [])

    def test_relay_restart_close_old_tab_failure_exits_4_without_new_relay(self):
        self.stopped_relay()
        fh.add_failure(self.herdr, command="tab close", code="close_failed")
        before = self.tab_ids()

        done = run_support.lead(
            "roles.py", "relay-restart", "--prefix", "orc", "--issue", LAUNCH_ISSUE,
            cwd=self.project, env=self.env,
        )

        self.assertEqual(done.code, 4, done.out + done.err)
        failed_lines = [line for line in done.out.splitlines() if line.startswith("failed: ")]
        self.assertEqual(failed_lines, ["failed: close failed"], done.out)
        self.assertEqual(self.tab_ids(), before)
        self.assertFalse(any(line.startswith("relay: ") for line in done.out.splitlines()), done.out)


CODEX_HOOKS_SCREEN_148 = (
    "Hooks need review\n"
    "\n"
    "1 hook from this project has not been trusted yet.\n"
    "\n"
    "> Continue without trusting (hooks won't run)\n"
    "\n"
    "esc skip\n"
)
CODEX_INPUT_SCREEN_148 = "\n› Ask Codex to do anything\n"

SNAPSHOT_CWD_HERDR = """#!@PYTHON@
import json
import os
import subprocess
import sys

args = sys.argv[1:]
fake = @FAKE_HERDR@
if args[:2] == ["api", "snapshot"]:
    proc = subprocess.run([fake, *args], text=True, capture_output=True)
    if proc.returncode != 0:
        sys.stdout.write(proc.stdout)
        sys.stderr.write(proc.stderr)
        sys.exit(proc.returncode)
    payload = json.loads(proc.stdout)
    snap = payload["result"]["snapshot"]
    target_pane = @TARGET_PANE@
    pane_cwd = @PANE_CWD@
    fg_cwd = @FG_CWD@
    for collection in ("panes", "agents"):
        for entry in snap.get(collection) or ():
            if entry.get("pane_id") == target_pane:
                entry["cwd"] = pane_cwd
                entry["foreground_cwd"] = fg_cwd
    sys.stdout.write(json.dumps(payload, ensure_ascii=False) + "\\n")
    sys.exit(0)
os.execv(fake, [fake, *args])
"""


class DispatchWaitAndResendViaBaseTest(unittest.TestCase):
    """#148：答完弹窗等 idle、发任务书遮罩与重发、等 working/done、读窗格目录优先序与 codex 关框重发。"""

    def setUp(self):
        self.addCleanup(clear_fakes)
        self._init_world()

    def _init_world(self):
        clear_fakes()
        self.tmp = Path(tempfile.mkdtemp(prefix="roles-wait-resend-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.coord = self.project / ".scratch" / "coord"
        self.table = make_roles(self.tmp)
        path_before = run_support.fake_env()["PATH"].split(os.pathsep)
        self.herdr = make_world(self.tmp)
        added = [entry for entry in run_support.fake_env()["PATH"].split(os.pathsep) if entry not in path_before]
        herdr_dirs = [entry for entry in added if (Path(entry) / "herdr").is_file()]
        self.assertEqual(len(herdr_dirs), 1, "装假 herdr 以后 PATH 上多出来的目录里，有 herdr 的不是正好一项")
        self.fake_herdr_dir = Path(herdr_dirs[0])
        self.github = make_github(self.tmp)
        codex_home = self.tmp / "codex-home"
        codex_home.mkdir()
        dialog_wait = str(max(1.0, 1.0 * clock.SCALE))
        self.env = {
            **base_env(self.tmp),
            "LEAD_ROLES_LOCAL": str(self.tmp / "roles" / "local.json"),
            "LEAD_STARTUP_DIALOG_POLL_SECONDS": dialog_wait,
            "LEAD_CODEX_HOOKS_OPENING_SECONDS": dialog_wait,
            "LEAD_CODEX_HOOKS_CLOSE_SECONDS": dialog_wait,
            "CODEX_HOME": str(codex_home),
        }

    def update_roles_table(self, *, agents=None, implement=None):
        table = json.loads(self.table.read_text(encoding="utf-8"))
        if agents is not None:
            table["agents"].update(agents)
        if implement is not None:
            table["roles"]["implement"].update(implement)
        self.table.write_text(json.dumps(table, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    def setup_trust_dialog(self):
        fh.add_failure(
            self.herdr, command="agent start", who=LAUNCH_WORKER, code="agent_not_ready", apply=True, times=1
        )
        fh.add_reaction(self.herdr, on="start", who=LAUNCH_WORKER, then=[{"screen": TRUST_DIALOG}])
        fh.add_reaction(self.herdr, on="send-keys", who=LAUNCH_WORKER, key="enter", then=[{"screen": EMPTY_INPUT}])

    def dispatch(self, *extra_args, path_first=()):
        args = (
            extra_args
            if extra_args
            else tuple(dispatch_args(self.project, self.worktree))
        )
        return run_support.lead(
            "roles.py", *args, cwd=self.project, env=self.env, path_first=path_first
        )

    def failed_lines(self, out):
        return [line for line in out.splitlines() if line.startswith("failed:")]

    def test_startup_dialog_non_idle_wait_status_reports_timeout_and_fails(self):
        self.setup_trust_dialog()
        fh.add_failure(
            self.herdr,
            command="agent wait",
            who=LAUNCH_WORKER,
            stdout=json.dumps({"id": "cli:agent:wait", "result": {"agent": {"agent_status": "working"}}}) + "\n",
            exit=0,
            times=1,
        )

        done = self.dispatch()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(self.failed_lines(done.out), ["failed: agent_not_ready timeout >"])
        self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [])

    def test_startup_dialog_wait_error_formats_code_only_when_present(self):
        cases = (
            (
                "无码报错不拼 None",
                {"stderr": "wait worker timed out\n", "exit": 1},
                "failed: agent_not_ready wait worker timed out >",
            ),
            (
                "有码报错保留错误码",
                {"code": "server_not_running"},
                "failed: agent_not_ready server_not_running: server not running >",
            ),
        )
        for index, (label, failure_kwargs, expected_line) in enumerate(cases):
            with self.subTest(情况=label):
                if index:
                    self._init_world()
                self.setup_trust_dialog()
                fh.add_failure(
                    self.herdr, command="agent wait", who=LAUNCH_WORKER, times=1, **failure_kwargs
                )

                done = self.dispatch()

                self.assertEqual(done.code, 4, done.out + done.err)
                self.assertEqual(self.failed_lines(done.out), [expected_line])
                self.assertNotIn("None:", done.out + done.err)
                self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [])

    def test_prompt_failure_redacts_brief_and_exits_4(self):
        fh.add_failure(
            self.herdr,
            command="agent prompt",
            who=LAUNCH_WORKER,
            stderr=f"agent prompt {LAUNCH_WORKER} {BRIEF} failed\n",
            exit=1,
            times=1,
        )

        done = self.dispatch()

        self.assertEqual(done.code, 4, done.out + done.err)
        self.assertEqual(self.failed_lines(done.out), [f"failed: agent prompt {LAUNCH_WORKER} <text> failed"])
        self.assertFalse(BRIEF in (done.out + done.err), "任务书内容不应出现在输出中")

    def test_wait_working_recovers_after_non_working_status_and_transient_error(self):
        cases = (
            (
                "首次等 working 退回 idle",
                {
                    "stdout": json.dumps({"id": "cli:agent:wait", "result": {"agent": {"agent_status": "idle"}}}) + "\n",
                    "exit": 0,
                },
            ),
            (
                "首次等 working 抛 TerminalError",
                {"code": "internal_error"},
            ),
        )
        for index, (label, failure_kwargs) in enumerate(cases):
            with self.subTest(情况=label):
                if index:
                    self._init_world()
                fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{}, {"status": "working"}])
                fh.add_failure(self.herdr, command="agent wait", who=LAUNCH_WORKER, times=1, **failure_kwargs)

                done = self.dispatch()

                self.assertEqual(done.code, 0, done.out + done.err)
                self.assertTrue(
                    any(line.startswith(f"started: name={LAUNCH_WORKER} ") for line in done.out.splitlines()),
                    done.out,
                )
                self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [BRIEF, BRIEF])

    def test_wait_done_detects_early_model_error_and_ignores_wait_error(self):
        with self.subTest(情况="返回 done 且屏幕有模型报错时失败退出 4"):
            fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])
            fh.add_reaction(
                self.herdr,
                on="poll",
                who=LAUNCH_WORKER,
                then=[
                    {},
                    {"status": "done", "screen": "There's an issue with the selected model (m-test).\n"},
                ],
            )

            done = self.dispatch()

            self.assertEqual(done.code, 4, done.out + done.err)
            self.assertEqual(
                self.failed_lines(done.out),
                ["failed: model error There's an issue with the selected model (m-test). agent=w account=none model=m-test"],
            )

        with self.subTest(情况="等 done 抛 TerminalError 时按未停继续成功"):
            self._init_world()
            fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])
            fh.add_failure(self.herdr, command="agent wait", who=LAUNCH_WORKER, nth=2, code="internal_error", times=1)

            done = self.dispatch()

            self.assertEqual(done.code, 0, done.out + done.err)
            self.assertTrue(
                any(line.startswith(f"started: name={LAUNCH_WORKER} ") for line in done.out.splitlines()),
                done.out,
            )

    def test_codex_hooks_dialog_appearing_after_prompt_resends_with_confirm(self):
        self.update_roles_table(
            agents={"v": {"kind": "codex", "args": ["-m", "m-test"], "family": "openai"}},
            implement={"use": "v"},
        )

        with self.subTest(情况="关框后重发进入 working 并成功"):
            fh.add_reaction(self.herdr, on="start", who=LAUNCH_WORKER, then=[{"screen": CODEX_INPUT_SCREEN_148}])
            fh.add_reaction(
                self.herdr,
                on="prompt",
                who=LAUNCH_WORKER,
                then=[
                    {"screen": CODEX_HOOKS_SCREEN_148},
                    {"status": "working", "screen": f"› {BRIEF}\n"},
                ],
            )
            fh.add_reaction(
                self.herdr, on="send-keys", who=LAUNCH_WORKER, key="esc", then=[{"screen": CODEX_INPUT_SCREEN_148}]
            )

            done = self.dispatch()

            self.assertEqual(done.code, 0, done.out + done.err)
            self.assertEqual(fh.keys(self.herdr, LAUNCH_WORKER), ["esc"])
            self.assertEqual(fh.received(self.herdr, LAUNCH_WORKER), [BRIEF, BRIEF])

        with self.subTest(情况="关框后重发仍未进入 working 时被 confirm=True 拦下"):
            self._init_world()
            self.update_roles_table(
                agents={"v": {"kind": "codex", "args": ["-m", "m-test"], "family": "openai"}},
                implement={"use": "v"},
            )
            fh.add_reaction(self.herdr, on="start", who=LAUNCH_WORKER, then=[{"screen": CODEX_INPUT_SCREEN_148}])
            fh.add_reaction(
                self.herdr,
                on="prompt",
                who=LAUNCH_WORKER,
                then=[
                    {"screen": CODEX_HOOKS_SCREEN_148},
                    {"screen": f"› {BRIEF}\n"},
                ],
            )
            fh.add_reaction(
                self.herdr, on="send-keys", who=LAUNCH_WORKER, key="esc", then=[{"screen": CODEX_INPUT_SCREEN_148}]
            )

            done = self.dispatch()

            self.assertEqual(done.code, 4, done.out + done.err)
            self.assertEqual(
                self.failed_lines(done.out),
                ["failed: codex hooks need review; prompt not accepted after closing the dialog"],
            )

    def test_existing_pane_trust_prefers_pane_cwd_over_foreground_cwd(self):
        pane_id = "w1:p2"
        cases = (
            ("pane_cwd 非 git 而 foreground_cwd 是 worktree：不答信任框", False, 4, []),
            ("pane_cwd 为空而 foreground_cwd 是 worktree：回退答信任框", True, 0, ["enter"]),
        )
        for index, (label, empty_pane_cwd, expected_code, expected_keys) in enumerate(cases):
            with self.subTest(情况=label):
                if index:
                    self._init_world()
                plain = self.tmp / "plain"
                plain.mkdir()
                pane_cwd = "" if empty_pane_cwd else str(plain)
                fg_cwd = str(self.worktree)
                existing_args = (
                    "dispatch", "implement", "--name", LAUNCH_WORKER, "--pane", pane_id,
                    "--issue", LAUNCH_ISSUE, "--prompt", BRIEF, "--coord-dir", str(self.coord), "--gate-passed",
                )
                fh.add_tab(self.herdr, "w1:t2", ws="w1", label=LAUNCH_WORKER)
                fh.add_pane(self.herdr, pane_id, tab="w1:t2", cwd=plain)
                self.setup_trust_dialog()
                fh.add_reaction(self.herdr, on="prompt", who=LAUNCH_WORKER, then=[{"status": "working"}])

                wrap_dir = self.tmp / "wrap-cwd"
                wrap_dir.mkdir()
                program = wrap_dir / "herdr"
                fake = str(self.fake_herdr_dir / "herdr")
                program.write_text(
                    SNAPSHOT_CWD_HERDR
                    .replace("@PYTHON@", sys.executable)
                    .replace("@FAKE_HERDR@", repr(fake))
                    .replace("@TARGET_PANE@", repr(pane_id))
                    .replace("@PANE_CWD@", repr(pane_cwd))
                    .replace("@FG_CWD@", repr(fg_cwd)),
                    encoding="utf-8",
                )
                program.chmod(0o755)

                done = self.dispatch(*existing_args, path_first=[wrap_dir])

                self.assertEqual(done.code, expected_code, done.out + done.err)
                self.assertEqual(fh.keys(self.herdr, LAUNCH_WORKER), expected_keys)


class HcRolesLaunchTest(unittest.TestCase):
    """hc 下保 `roles.open_tab` 两步不受管，而 `run_relay_in_new_tab` / `relay-restart` 一步带 `orc.managed=1` 且遮罩 env（#244）。"""

    def setUp(self):
        self.addCleanup(clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="roles-hc-launch-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.project = make_project(self.tmp)
        self.worktree = self.tmp / "wt-7"
        self.worktree_root = self.tmp / "worktrees"
        self.worktree_root.mkdir()
        self.coord = self.project / ".scratch" / "coord"
        make_roles(self.tmp)
        self.hc = self.tmp / "hc" / "state.json"
        fhc.init_state(self.hc)
        fhc.add_terminal(
            self.hc,
            str(self.project),
            tid="t1",
            name="lead-orc",
            template="claude",
            status="idle",
            labels={"orc.project": "orc", "orc.managed": "1", "orc.kind": "claude", "orc.tab_label": "lead"},
        )
        fhc.install_fake_hc(self.hc)
        self.github = make_github(self.tmp)
        self.env = {
            "HC_TERMINAL_ID": "t1",
            "LEAD_ROLES_DEFAULT_TABLE": str(self.tmp / "roles" / "roles.json"),
            "LEAD_STATE_DIR": str(self.tmp / "state"),
        }

    def test_open_tab_keeps_unmanaged_while_run_relay_in_new_tab_sets_orc_managed(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
        patch_env = {**run_support.fake_env(), **self.env}
        with mock.patch.dict(os.environ, patch_env):
            open_info = roles.open_tab("orc-x3", self.worktree, self.coord)
            code, relay_info, err = roles.run_relay_in_new_tab(
                prefix="orc",
                issue=7,
                cwd=self.project,
                launch_args=["--issue", "7", "--prefix", "orc", "--repo", str(self.project),
                             "--target", "dev", "--worktree-root", str(self.worktree_root), "--risk", "normal"],
            )
        self.assertEqual(code, 0, err)
        self.assertNotIn("orc.managed", fhc.labels_of(self.hc, open_info.ref))
        self.assertEqual(fhc.labels_of(self.hc, relay_info["pane_id"]).get("orc.managed"), "1")
        env = fhc.env_of(self.hc, relay_info["pane_id"])
        self.assertEqual(env.get("LEAD_PRIVACY"), "required")
        self.assertTrue(env.get("PATH", "").split(os.pathsep)[0] == str(CHECKOUT_SHIM),
                        "hc 接力窗格的 PATH 第一项不是检出外壳目录")

    def test_hc_launch_echo_redacts_guard_env(self):
        (self.coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
        full_path = str(CHECKOUT_SHIM) + os.pathsep + run_support.fake_env()["PATH"]
        fhc.add_failure(
            self.hc,
            command="rpc:terminal.run",
            who=LAUNCH_WORKER,
            stderr=f"hc run failed --env PATH={full_path}\n",
        )
        done = run_support.lead(
            "roles.py",
            *dispatch_args(self.project, self.worktree),
            cwd=self.project,
            env=self.env,
        )
        self.assertEqual(done.code, 4, done.out + done.err)
        both = done.out + done.err
        self.assertFalse(str(CHECKOUT_SHIM) in both, "失败输出里不应带检出外壳目录")
        self.assertTrue("<env>" in both, "失败输出里应把环境值遮罩为 <env>")


class RolesMultiRootResolutionTest(unittest.TestCase):
    def test_find_pool_script_and_add_dir_expansion(self):
        with tempfile.TemporaryDirectory(prefix="roles-multi-root-") as tmp:
            root = Path(tmp)
            home = root / "home"
            skill_dir = root / "lead"
            skill_dir.mkdir(parents=True)

            codex_pool = home / ".codex" / "skills" / "account-pool" / "scripts" / "pool.py"
            codex_pool.parent.mkdir(parents=True)
            codex_pool.write_text("# codex pool\n", encoding="utf-8")

            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                os.environ.pop("LEAD_POOL_SCRIPT", None)
                os.environ.pop("ORCBOARD_SKILLS_CONFIG", None)
                self.assertEqual(roles.find_pool_script(skill_dir), codex_pool)

            cfg_pool = root / "cfg-pool.py"
            cfg_pool.write_text("# cfg pool\n", encoding="utf-8")
            cfg_file = home / ".config" / "orcboard" / "skills.json"
            cfg_file.parent.mkdir(parents=True)
            cfg_file.write_text(json.dumps({"account-pool": str(cfg_pool)}), encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(home)}, clear=False):
                os.environ.pop("LEAD_POOL_SCRIPT", None)
                self.assertEqual(roles.find_pool_script(skill_dir), cfg_pool)

            env_pool = root / "env-pool.py"
            env_pool.write_text("# env pool\n", encoding="utf-8")
            with mock.patch.dict(os.environ, {"HOME": str(home), "LEAD_POOL_SCRIPT": str(env_pool)}, clear=False):
                self.assertEqual(roles.find_pool_script(skill_dir), env_pool)

            with mock.patch.dict(os.environ, {"HOME": str(home), "LEAD_POOL_SCRIPT": str(root / "missing.py")}, clear=False):
                picked = roles.query_pool_pick("flash", skill_dir / "roles.json")
            self.assertEqual(picked.status, "unavailable")
            self.assertIn("LEAD_POOL_SCRIPT", picked.error_detail)

            expected_lead_dir = str(Path(roles.__file__).resolve().parents[1])
            self.assertEqual(
                roles.add_dir_arguments(["--add-dir", "~/.claude/skills/lead"]),
                [expected_lead_dir],
            )

    def test_delivered_copy_expands_add_dir_to_running_skill_dir_not_checkout(self):
        with tempfile.TemporaryDirectory(prefix="roles-delivered-") as tmp:
            root = Path(tmp)
            checkout_lead = str((ROOT / "skills" / "lead").resolve())
            for label, sub in (("claude", (".claude", "skills", "lead")), ("codex", (".codex", "skills", "lead"))):
                with self.subTest(installed=label):
                    home = root / f"home-{label}"
                    delivered_lead = home.joinpath(*sub)
                    shutil.copytree(ROOT / "skills" / "lead", delivered_lead)
                    env = {
                        "HOME": str(home),
                        "ORCBOARD_HOME": str(ROOT),
                        "LEAD_ROLES_LOCAL": str(root / f"no-local-{label}.json"),
                        "PATH": os.environ.get("PATH", ""),
                    }
                    for cmd in (
                        ["get", "implement", "--risk", "high", "--skip", "agy,codex"],
                        ["get", "lead"],
                    ):
                        proc = REAL_RUN(
                            [sys.executable, str(delivered_lead / "scripts" / "roles.py"), *cmd],
                            cwd=root,
                            env=env,
                            capture_output=True,
                            text=True,
                            check=True,
                        )
                        self.assertIn(f"--add-dir {delivered_lead}", proc.stdout, proc.stdout)
                        self.assertNotIn(checkout_lead, proc.stdout, proc.stdout)


class DispatchPausedBrakeTest(WorldCase):
    """dispatch-paused.json 物理刹车覆盖 roles.py 所有派工入口，corrupt 失败闭，不拦 relay-restart（#249）。"""

    def test_dispatch_refused_for_new_tab_existing_pane_and_resume_when_paused(self):
        pause_payload = json.dumps(
            {
                "paused": True,
                "pause_merge": True,
                "reason": "leader unresponsive",
                "paused_at": "2026-12-01T10:00:00Z",
                "by": "owner",
            }
        )
        for label, use_new_tab in (("new-tab", True), ("existing-pane", False)):
            with self.subTest(mode=label):
                world = DispatchWorld(self)
                world.write(world.coord / "dispatch-paused.json", pause_payload)
                code, text = world.dispatch("normal", new_tab=use_new_tab)
                self.assertEqual(code, 4, text)
                self.assertIn("dispatch_paused", text)
                self.assertIn("leader unresponsive", text)
                self.assert_nothing_started(world, text)

        with self.subTest(mode="resume"):
            world = DispatchWorld(self)
            world.write(world.coord / "dispatch-paused.json", pause_payload)
            worktree = world.worktrees / WORKER
            worktree.mkdir(parents=True, exist_ok=True)
            done = lead(
                "roles.py",
                "dispatch",
                "implement",
                "--new-tab",
                "--cwd",
                str(worktree),
                "--prefix",
                "orc",
                "--issue",
                str(ISSUE),
                "--resume",
                "sess-xyz",
                "--prompt",
                PROMPT,
                "--coord-dir",
                str(world.coord),
                cwd=world.repo,
                env=world.env,
            )
            text = done.out + done.err
            self.assertEqual(done.code, 4, text)
            self.assertIn("dispatch_paused", text)
            self.assert_nothing_started(world, text)

    def test_dispatch_without_coord_dir_resolves_coord_via_worktree_cwd(self):
        world = DispatchWorld(self)
        world.write(world.repo / "README.md", "# demo\n")
        world.git("add", "README.md")
        world.git("commit", "-q", "-m", "init")
        world.worktrees.mkdir(parents=True, exist_ok=True)
        worktree = world.worktrees / WORKER
        world.git("worktree", "add", "-q", "-b", f"issue-{ISSUE}", str(worktree))
        repo_coord = world.repo / ".scratch" / "coord"
        repo_coord.mkdir(parents=True, exist_ok=True)
        world.write(
            repo_coord / "dispatch-paused.json",
            json.dumps({"paused": True, "pause_merge": False, "reason": "cwd resolved"}),
        )

        done = lead(
            "roles.py",
            "dispatch",
            "implement",
            "--new-tab",
            "--cwd",
            str(worktree),
            "--prefix",
            "orc",
            "--issue",
            str(ISSUE),
            "--prompt",
            PROMPT,
            cwd=self.tmp if hasattr(self, "tmp") else world.tmp,
            env=world.env,
        )
        text = done.out + done.err
        self.assertEqual(done.code, 4, text)
        self.assertIn("dispatch_paused", text)
        self.assertIn("cwd resolved", text)
        self.assert_nothing_started(world, text)

    def test_dispatch_corrupt_pause_file_fails_closed(self):
        for label, writer in (
            ("invalid-json", lambda p: p.write_text("{bad json", encoding="utf-8")),
            ("non-bool-paused", lambda p: p.write_text(json.dumps({"paused": "yes"}), encoding="utf-8")),
            ("broken-symlink", lambda p: p.symlink_to(p.parent / "nonexistent.json")),
        ):
            with self.subTest(case=label):
                world = DispatchWorld(self)
                writer(world.coord / "dispatch-paused.json")
                code, text = world.dispatch("normal")
                self.assertEqual(code, 4, text)
                self.assertIn("dispatch_paused", text)
                self.assert_nothing_started(world, text)

    def test_dispatch_allowed_when_paused_false_even_if_pause_merge_true(self):
        world = DispatchWorld(self)
        world.write(
            world.coord / "dispatch-paused.json",
            json.dumps({"paused": False, "pause_merge": True, "reason": "merge hold only"}),
        )
        code, text = world.dispatch("normal")
        self.assertEqual(code, 0, text)
        self.assertTrue(world.started(), text)

    def test_read_dispatch_paused_unreadable_redacts_coord_dir(self):
        world = DispatchWorld(self)
        pause_file = world.coord / "dispatch-paused.json"
        world.write(pause_file, json.dumps({"paused": False}))
        if os.geteuid() != 0:
            pause_file.chmod(0o000)
            self.addCleanup(lambda: pause_file.exists() and pause_file.chmod(0o644))
            state = roles.read_dispatch_paused(world.coord)
        else:
            with mock.patch.object(
                Path,
                "read_text",
                side_effect=PermissionError(13, "Permission denied", str(pause_file)),
            ):
                state = roles.read_dispatch_paused(world.coord)
        self.assertTrue(state["paused"])
        self.assertTrue(state["pause_merge"])
        self.assertEqual(state["error"], "PermissionError")
        self.assertIn("PermissionError", state["reason"])
        self.assertIn("dispatch-paused.json", state["reason"])
        self.assertNotIn(str(world.coord), state["reason"])
        self.assertNotIn(str(world.coord), state["error"])
        self.assertNotIn(str(world.tmp), state["reason"])
        self.assertNotIn(str(world.tmp), state["error"])

        if os.geteuid() != 0:
            code, text = world.dispatch("normal")
            self.assertEqual(code, 4, text)
            self.assertIn("dispatch_paused", text)
            self.assertIn("PermissionError", text)
            self.assertNotIn(str(world.coord), text)


class InFlightSoftBrakeTest(WorldCase):
    """#284：默认软刹车（paused=true, pause_merge=false）只拦新单。接力给已在途的单派工时带 `--in-flight`：
    review、fixer、merge-main、test-writer、implement 都放行（退出 0，工人起来，输出里没有 dispatch_paused）；
    不带 `--in-flight` 的新派单照样拒（退出 4，带 dispatch_paused，什么都不起）；pause_merge=true（或刹车文件坏了、
    按全停处理）时，带 `--in-flight` 的 merge-main 仍拒。"""

    SOFT_BRAKE = json.dumps({
        "paused": True, "pause_merge": False, "reason": "leader unresponsive",
        "paused_at": "2026-12-01T10:00:00Z", "by": "owner",
    })

    def in_flight(self, world, role, *extra, risk="normal"):
        """照接力的样子开新窗口派一个在途工人：`roles.py dispatch <role> --new-tab … --in-flight`。"""
        worktree = world.worktrees / WORKER
        worktree.mkdir(parents=True, exist_ok=True)
        done = lead(
            "roles.py", "dispatch", role, "--new-tab", "--cwd", str(worktree), "--prefix", "orc",
            "--issue", str(ISSUE), "--risk", risk, "--prompt", PROMPT, "--coord-dir", str(world.coord),
            "--in-flight", *extra, cwd=world.repo, env=world.env,
        )
        return done.code, done.out + done.err

    def test_in_flight_dispatch_passes_the_soft_brake(self):
        rows = (
            ("review", f"orc-r{ISSUE}", "normal"),
            ("fixer", f"orc-f{ISSUE}", "normal"),
            ("merge-main", f"orc-m{ISSUE}", "normal"),
            ("test-writer", f"orc-t{ISSUE}", "high"),
            ("implement", f"orc-x{ISSUE}", "high"),
        )
        for role, name, risk in rows:
            with self.subTest(role=role):
                world = DispatchWorld(self)
                world.write(world.coord / "dispatch-paused.json", self.SOFT_BRAKE)
                code, text = self.in_flight(world, role, risk=risk)
                self.assertEqual(code, 0, text)
                self.assertNotIn("dispatch_paused", text)
                self.assertEqual([agent for agent, _ in world.started()], [name], text)
                self.assertEqual(world.opened_tabs(), [name], text)

    def test_new_dispatch_without_in_flight_is_still_refused(self):
        """go.py 那样起新单（implement --relay），和不带 --in-flight 的 test-writer：默认软刹车下都拒。
        对照：同一个 test-writer 带上 --in-flight 就放行（只差这一个开关）。"""
        with self.subTest(entry="implement --relay"):
            world = DispatchWorld(self)
            world.write(world.coord / "dispatch-paused.json", self.SOFT_BRAKE)
            code, text = world.dispatch("normal")
            self.assertEqual(code, 4, text)
            self.assertIn("dispatch_paused", text)
            self.assert_nothing_started(world, text)
        with self.subTest(entry="test-writer"):
            world = DispatchWorld(self)
            world.write(world.coord / "dispatch-paused.json", self.SOFT_BRAKE)
            worktree = world.worktrees / WORKER
            worktree.mkdir(parents=True, exist_ok=True)
            done = lead(
                "roles.py", "dispatch", "test-writer", "--new-tab", "--cwd", str(worktree), "--prefix", "orc",
                "--issue", str(ISSUE), "--risk", "high", "--prompt", PROMPT, "--coord-dir", str(world.coord),
                cwd=world.repo, env=world.env,
            )
            text = done.out + done.err
            self.assertEqual(done.code, 4, text)
            self.assertIn("dispatch_paused", text)
            self.assert_nothing_started(world, text)
        with self.subTest(entry="test-writer --in-flight（对照）"):
            world = DispatchWorld(self)
            world.write(world.coord / "dispatch-paused.json", self.SOFT_BRAKE)
            code, text = self.in_flight(world, "test-writer", risk="high")
            self.assertEqual(code, 0, text)
            self.assertEqual([agent for agent, _ in world.started()], [f"orc-t{ISSUE}"], text)

    def test_in_flight_merge_main_is_refused_while_merge_is_paused(self):
        rows = (
            ("派单和合入一起停", json.dumps({"paused": True, "pause_merge": True, "reason": "owner pause merge"})),
            ("只停合入", json.dumps({"paused": False, "pause_merge": True, "reason": "owner pause merge"})),
            ("刹车文件坏了", "{bad json"),
        )
        for label, payload in rows:
            with self.subTest(case=label):
                world = DispatchWorld(self)
                world.write(world.coord / "dispatch-paused.json", payload)
                code, text = self.in_flight(world, "merge-main")
                self.assertEqual(code, 4, text)
                self.assertIn("dispatch_paused", text)
                self.assert_nothing_started(world, text)


class RelayRestartPausedAllowedTest(GuardCase):
    """dispatch-paused.json paused=true 时不拦 relay-restart（#249）。"""

    def test_relay_restart_still_succeeds_when_paused_true(self):
        git = shutil.which("git")
        self.assertIsNotNone(git)
        repo = self.tmp / "storefront"
        repo.mkdir()
        done = REAL_RUN([git, "init", "-q", "-b", "main"], cwd=repo, capture_output=True, text=True, timeout=TIMEOUT)
        self.assertEqual(done.returncode, 0, done.stderr)
        coord_dir = repo / ".scratch" / "coord"
        coord_dir.mkdir(parents=True)
        (coord_dir / "dispatch-paused.json").write_text(
            json.dumps({"paused": True, "pause_merge": True, "reason": "pause all new work"}),
            encoding="utf-8",
        )
        finished = subprocess.Popen([sys.executable, "-c", "pass"])
        finished.wait(timeout=TIMEOUT)
        relay_state = {
            "pid": finished.pid,
            "step": "woken",
            "woken_from": "waiting_implementer",
            "launch_args": [
                "--issue", "7", "--prefix", "orc", "--repo", str(repo), "--target", "dev",
                "--worktree-root", str(self.tmp / "worktrees"), "--risk", "high", "--start", "test-writer",
            ],
            "workers": {"implement": {"name": "orc-x7", "pane": "w1:p4"}},
            "seen_checks": ["test"],
        }
        (coord_dir / "relay-7.json").write_text(json.dumps(relay_state, indent=2), encoding="utf-8")
        self.write_dispatch(coord_dir, "required")
        previous = os.getcwd()
        os.chdir(repo)
        self.addCleanup(os.chdir, previous)
        clear_fakes()
        self.addCleanup(clear_fakes)
        herdr_state = fh.new_world(self.tmp / "herdr-restart")
        fh.add_workspace(herdr_state, "w1", label="orc", cwd=repo)
        fh.add_tab(herdr_state, "w1:t3", ws="w1", label="orc-q7")
        fh.add_pane(herdr_state, "w1:p3", tab="w1:t3", cwd=repo)
        fh.add_tab(herdr_state, "w1:t4", ws="w1", label="orc-x7")
        fh.add_pane(herdr_state, "w1:p4", tab="w1:t4", cwd=repo)
        fh.install_fake_herdr(herdr_state)
        shim = self.shim()
        printed = io.StringIO()
        with mock.patch.dict(os.environ, {"HERDR_WORKSPACE_ID": "w1", **run_support.fake_env()}), \
                mock.patch.object(roles, "SHIM_DIR", shim), \
                contextlib.redirect_stdout(printed), contextlib.redirect_stderr(printed):
            code = roles.main(["relay-restart", "--prefix", "orc", "--issue", "7"])
        self.assertEqual(code, 0, printed.getvalue())
        self.assertEqual([r["tab"] for r in fh.closed(herdr_state) if r["what"] == "tab"], ["w1:t3"])


if __name__ == "__main__":
    unittest.main()
