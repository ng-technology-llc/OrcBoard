"""外发拦截在异常情况下不放行（#3）：`roles.py` 的拦截设置检查、派工和 `relay-restart`。

拦截目录经 `roles.SHIM_DIR` 注入：每条用例把它指到临时目录里的一份拷贝（`gh`、`git` 拷自检出里的
`skills/lead/scripts/shim/`），再按那一行的情况删掉文件、去掉可执行位。`privacy_guard_env` 本身不打桩。
`herdr` 一律是桩（记下每次调用），`git` 是本机真的 git。测试不读本机已安装的那份领队工具。

每条用例是一张表，表里每一行是一个 subTest。标着「保持」的行今天就是通过的，是不许改坏的现有行为；
其余的行今天不通过，等实现。
"""

import contextlib
import io
import json
import os
import re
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


if __name__ == "__main__":
    unittest.main()
