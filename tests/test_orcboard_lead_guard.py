"""`orcboard lead` 起领队窗口前读拦截设置（#5）。

每条用例在临时目录里现建仓库、工作树、协作目录和领队工具的替身，不读本机真实的 workspace、协作目录和已安装的
领队工具。`herdr` 不真起：`subprocess.run` 换成 FakeHerdr.run，`herdr …` 由它按夹具作答并记下参数，别的命令
（算主检出用的 `git`、问领队启动参数的替身 `roles.py`）照常真跑。断言只看两样：传给 `herdr tab create`／
`herdr workspace create` 的参数，和打印出来的字。

验收条目在哪里：
- 已有 workspace、窗格停在各处：ExistingWorkspaceTest
- 协作目录的找法、设置不合法、拦截目录不完整，三处同一规则（已有 workspace、新建 workspace、
  `lead_guard_env_args` 本身）：SettingsRulesTest，一处一条规则一个用例
- 第一个窗格就在主检出里时的现有行为：FirstPaneInMainCheckoutTest
- 新建 workspace：NewWorkspaceTest
- 输出不带 PATH 的值：PathValueNeverPrintedTest（herdr 报错回显参数、截短了回显、卡住到超时；每条「照常启动」
  「不启动」的用例也都查）
- 只读不写：ProjectFilesUntouchedTest
- `main_checkout()` 不变：MainCheckoutUnchangedTest
- `lead_guard_env_args` 的说明文字：GuardDocstringTest
"""

import contextlib
import hashlib
import importlib.machinery
import importlib.util
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tempfile
import traceback
import unittest
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent
REAL_RUN = subprocess.run

# 夹具里建仓库用的身份：测试进程的 HOME 是临时目录，读不到本机的 Git 身份。占位的，不是邮箱地址。
GIT_OPTIONS = (
    "-c", "user.name=orcboard-test",
    "-c", "user.email=orcboard-test.invalid",
    "-c", "init.defaultBranch=main",
    "-c", "commit.gpgsign=false",
    "-c", "core.hooksPath=/dev/null",
)
# Git 钩子会带上这些变量，留着会让临时仓库里的 git 认错仓库。
GIT_REDIRECTS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

CLAUDE, SCRATCH = "claude", "scratch"
COORD = {CLAUDE: (".claude", "coord"), SCRATCH: (".scratch", "coord")}
_UNSET = object()

# 领队工具 roles.py 的替身：只会回答 `get lead`。
ROLES_PY_STAND_IN = """#!/usr/bin/env python3
import sys

if sys.argv[1:] == ["get", "lead"]:
    print("--kind claude -- --model claude-opus-5-5 --effort high --permission-mode auto")
    raise SystemExit(0)
raise SystemExit(2)
"""
SHIM_STAND_IN = "#!/bin/sh\n# 测试用的替身：真的外壳先查再转给真命令。\nexit 0\n"

# 「没找到主检出、这次没有带拦截」那一行要同时有这两个词。
NOTICE_WORDS = ("主检出", "没有带拦截")
LAUNCH_COMMANDS = (("tab", "create"), ("workspace", "create"), ("agent", "start"), ("agent", "prompt"))

TRUNCATED_JSON = '{"repo": "example-org/orcboard", "target": "dev", "privacy": "required"'

_cli = None


def load_cli():
    """按文件路径载入没有 .py 后缀的 `orcboard`，不往检出里写字节码。"""
    global _cli
    if _cli is None:
        loader = importlib.machinery.SourceFileLoader("orcboard_cli_under_test", str(REPO_ROOT / "orcboard"))
        spec = importlib.util.spec_from_loader(loader.name, loader)
        module = importlib.util.module_from_spec(spec)
        keep = sys.dont_write_bytecode
        sys.dont_write_bytecode = True
        try:
            loader.exec_module(module)
        finally:
            sys.dont_write_bytecode = keep
        _cli = module
    return _cli


def git(*args):
    """夹具用的真 git；失败就让用例当场失败，不留半个仓库。"""
    done = REAL_RUN(["git", *GIT_OPTIONS, *args], capture_output=True, text=True)
    if done.returncode != 0:
        raise AssertionError(f"夹具里的 git {' '.join(args)} 失败：{done.stderr.strip()}")
    return done.stdout.strip()


def option_values(argv, name):
    """命令行里某个选项的每个值；`--cwd X` 和 `--cwd=X` 都认。"""
    values = []
    for index, word in enumerate(argv):
        if word == name and index + 1 < len(argv):
            values.append(argv[index + 1])
        elif word.startswith(name + "="):
            values.append(word[len(name) + 1:])
    return values


def env_pairs(argv):
    """`--env KEY=VALUE` 的每一对，按出现的顺序。"""
    return [tuple(value.split("=", 1)) if "=" in value else (value, "") for value in option_values(argv, "--env")]


def masked(argv):
    """失败信息里用：PATH 的值不往日志里打。"""
    return ["PATH=<略>" if word.startswith("PATH=") else word for word in argv]


def mentions(text, word):
    """text 里有没有把 word 当成独立的名字写出来（`.git`、`git-common-dir`、`orcboard.git` 里的不算）。"""
    return re.search(rf"(?<![A-Za-z0-9_.\-]){re.escape(word)}(?![A-Za-z0-9_.\-])", text) is not None


def notice_lines(text):
    return [line for line in text.splitlines() if all(word in line for word in NOTICE_WORDS)]


class FakeHerdr:
    """herdr 的替身：按夹具回答查询，记下每一次调用，不起任何窗口。

    开出来的标签页、工作区和起的 AI 记进自己的表，`api snapshot` 照真 herdr 0.9.5 的形状答，底座（#66、#67）
    开完窗口、起完 AI 回头查得到；`tab close`、`pane close` 从表里去掉。`failing`、`clipped`、`hanging` 照旧先判。
    """

    def __init__(self):
        self.workspaces = []
        self.panes = []
        self.agents = []
        self.tab_labels = {}   # 开出来的标签页的名字；夹具摆的标签页没有名字
        self.calls = []        # 每次调用的参数（不含开头的 herdr）
        self.failing = set()   # 例如 {("tab", "create")}：这条命令失败，并在报错里回显参数
        self.clipped = {}      # 例如 {("tab", "create"): 120}：这条命令失败，报错里只回显带 PATH 那个参数的前 120 个字
        self.hanging = set()   # 例如 {("tab", "create")}：这条命令卡住不回来，一直到调用方给的超时
        self._serial = 40

    # ── 夹具 ──────────────────────────────────────────────────────────
    def add_workspace(self, label, cwds, workspace_id):
        """登记一个 workspace；cwds 是各窗格的工作目录，按 herdr 列出的顺序，None 表示这个窗格没有工作目录。"""
        self.workspaces.append({"workspace_id": workspace_id, "label": label})
        pane_ids = []
        for number, cwd in enumerate(cwds, start=1):
            pane = {"pane_id": f"{workspace_id}:p{number}", "workspace_id": workspace_id,
                    "tab_id": f"{workspace_id}:t{number}"}
            if cwd is not None:
                pane["cwd"] = str(cwd)
            self.panes.append(pane)
            pane_ids.append(pane["pane_id"])
        return pane_ids

    def add_agent(self, name, pane_id, kind="claude"):
        pane = next(pane for pane in self.panes if pane["pane_id"] == pane_id)
        agent = {"name": name, "agent": kind, "agent_status": "idle", "pane_id": pane_id,
                 "workspace_id": pane["workspace_id"], "tab_id": pane["tab_id"]}
        if pane.get("cwd"):
            agent["cwd"] = pane["cwd"]
        self.agents.append(agent)

    # ── 查询 ──────────────────────────────────────────────────────────
    def calls_of(self, *head):
        return [argv for argv in self.calls if tuple(argv[:len(head)]) == head]

    def launches(self):
        return [argv for argv in self.calls if tuple(argv[:2]) in LAUNCH_COMMANDS]

    # ── 顶替 subprocess.run ───────────────────────────────────────────
    def run(self, command, *args, **kwargs):
        words = [os.fsdecode(part) for part in command] if isinstance(command, (list, tuple)) else []
        prog = os.path.basename(words[0]) if words else ""
        if prog == "hc":
            code = 127
            stdout = ""
            stderr = json.dumps({"error": {"kind": "server_not_running", "message": "hc is unavailable"}}) + "\n"
            if not (kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding")
                    or kwargs.get("errors")):
                stdout, stderr = stdout.encode("utf-8"), stderr.encode("utf-8")
            if kwargs.get("check"):
                raise subprocess.CalledProcessError(code, command, output=stdout, stderr=stderr)
            return subprocess.CompletedProcess(command, code, stdout, stderr)
        if prog != "herdr":
            return REAL_RUN(command, *args, **kwargs)
        argv = words[1:]
        self.calls.append(argv)
        if tuple(argv[:2]) in self.hanging:
            limit = kwargs.get("timeout")
            if limit is None:
                raise AssertionError(f"替身 herdr 卡住了，而 herdr {' '.join(argv[:2])} 这次调用没有给超时：真的会一直等下去")
            raise subprocess.TimeoutExpired(command, limit)  # 和真的一样：异常里带着整条命令行
        code, stdout, stderr = self._answer(argv)
        if not (kwargs.get("text") or kwargs.get("universal_newlines") or kwargs.get("encoding")
                or kwargs.get("errors")):
            stdout, stderr = stdout.encode("utf-8"), stderr.encode("utf-8")
        if kwargs.get("check") and code != 0:
            raise subprocess.CalledProcessError(code, command, output=stdout, stderr=stderr)
        return subprocess.CompletedProcess(command, code, stdout, stderr)

    def _answer(self, argv):
        head = tuple(argv[:2])
        if head in self.failing:
            return self._refusal(argv)
        if head in self.clipped:
            return self._clipped_refusal(argv, self.clipped[head])
        if head == ("workspace", "list"):
            return 0, json.dumps({"result": {"workspaces": self.workspaces}}), ""
        if head == ("agent", "list"):
            return 0, json.dumps({"result": {"agents": self.agents}}), ""
        if head == ("pane", "list"):
            wanted = option_values(argv, "--workspace")
            panes = [pane for pane in self.panes if not wanted or pane["workspace_id"] in wanted]
            return 0, json.dumps({"result": {"panes": panes}}), ""
        if head == ("api", "snapshot"):
            return 0, json.dumps({"result": {"snapshot": self._snapshot()}}), ""
        if head == ("tab", "create"):
            workspace = (option_values(argv, "--workspace") or [""])[-1]
            pane = self._new_pane(workspace, argv)
            tab = {"tab_id": pane["tab_id"], "workspace_id": workspace,
                   "label": (option_values(argv, "--label") or [""])[-1]}
            self._keep(pane, tab["label"])
            return 0, json.dumps({"result": {"tab": tab, "root_pane": pane}}), ""
        if head == ("workspace", "create"):
            workspace = {"workspace_id": "wN9", "label": (option_values(argv, "--label") or [""])[-1]}
            pane = self._new_pane(workspace["workspace_id"], argv)
            self.workspaces.append(workspace)
            self._keep(pane, workspace["label"])
            return 0, json.dumps({"result": {"workspace": workspace, "root_pane": pane}}), ""
        if head == ("agent", "start"):
            return self._start_agent(argv)
        if head == ("agent", "prompt"):
            return 0, "", ""
        if head == ("tab", "close") and len(argv) > 2:
            gone = {pane["pane_id"] for pane in self.panes if pane["tab_id"] == argv[2]}
            self._drop(gone)
            self.tab_labels.pop(argv[2], None)
            return 0, "", ""
        if head == ("pane", "close") and len(argv) > 2:
            self._drop({argv[2]})
            return 0, "", ""
        raise AssertionError(f"替身 herdr 不认识这条命令：herdr {' '.join(masked(argv))}")

    def _keep(self, pane, label):
        """把开出来的窗格和它的标签页记进表；回给调用方的那份不跟着表变。"""
        self.panes.append(dict(pane))
        self.tab_labels[pane["tab_id"]] = label

    def _drop(self, pane_ids):
        self.panes = [pane for pane in self.panes if pane["pane_id"] not in pane_ids]
        self.agents = [agent for agent in self.agents if agent["pane_id"] not in pane_ids]

    def _start_agent(self, argv):
        """`agent start <名字> --pane <窗格> --kind <种类> … -- <参数>`：把新 AI 记到那个窗格上。"""
        words = argv[:argv.index("--")] if "--" in argv else argv
        name = words[2] if len(words) > 2 and not words[2].startswith("-") else ""
        pane_id = (option_values(words, "--pane") or [""])[-1]
        kind = (option_values(words, "--kind") or ["claude"])[-1]
        if not any(pane["pane_id"] == pane_id for pane in self.panes):
            error = {"error": {"code": "pane_not_found", "message": f"pane {pane_id} not found"}}
            return 1, "", json.dumps(error) + "\n"
        self.add_agent(name, pane_id, kind=kind)
        return 0, "", ""

    def _snapshot(self):
        """`api snapshot` 的 `result.snapshot`：标签页从窗格推出来，窗格上有 AI 才带 `agent`、`agent_status`。"""
        on_pane = {agent["pane_id"]: agent for agent in self.agents}
        tabs = {}
        panes = []
        for pane in self.panes:
            tab = tabs.setdefault(pane["tab_id"], {"tab_id": pane["tab_id"], "workspace_id": pane["workspace_id"],
                                                   "label": self.tab_labels.get(pane["tab_id"], ""),
                                                   "pane_count": 0})
            tab["pane_count"] += 1
            entry = {key: pane[key] for key in ("pane_id", "workspace_id", "tab_id", "cwd") if key in pane}
            agent = on_pane.get(pane["pane_id"])
            if agent is not None:
                entry["agent"] = agent["agent"]
                entry["agent_status"] = agent["agent_status"]
            panes.append(entry)
        workspaces = [{"workspace_id": ws["workspace_id"], "label": ws["label"]} for ws in self.workspaces]
        return {"workspaces": workspaces, "tabs": list(tabs.values()), "panes": panes, "agents": self.agents}

    def _new_pane(self, workspace, argv):
        self._serial += 1
        pane = {"pane_id": f"{workspace}:p{self._serial}", "workspace_id": workspace,
                "tab_id": f"{workspace}:t{self._serial}"}
        cwd = option_values(argv, "--cwd")
        if cwd:
            pane["cwd"] = cwd[-1]
        return pane

    @staticmethod
    def _refusal(argv):
        """失败并回显参数，带 PATH 的那个参数排在报错最前面（真的 herdr 报错会把不认的参数原样打出来）。"""
        env = [value for value in option_values(argv, "--env") if value.startswith("PATH=")]
        shown = env[0] if env else (argv[-1] if argv else "")
        stderr = (f"error: invalid value '{shown}' for '--env <KEY=VALUE>'\n\n"
                  f"Usage: herdr {' '.join(argv)}\n")
        return 2, "", stderr

    @staticmethod
    def _clipped_refusal(argv, keep):
        """失败，报错里只回显带 PATH 那个参数的前 keep 个字（命令行工具嫌值太长时会截短了再打出来）。"""
        env = [value for value in option_values(argv, "--env") if value.startswith("PATH=")]
        shown = env[0] if env else (argv[-1] if argv else "")
        return 2, "", f"error: value too long, got '{shown[:keep]}…'\n"


class Sandbox:
    """一条用例的全部文件：临时 HOME、仓库、工作树、协作目录、领队工具的替身。"""

    def __init__(self, root):
        self.root = root
        self.home = root / "home"
        self.home.mkdir()
        self.scripts = root / "lead-skill" / "scripts"
        self.roles_py = self.scripts / "roles.py"
        self.shim = self.scripts / "shim"
        self.scripts.mkdir(parents=True)
        self.roles_py.write_text(ROLES_PY_STAND_IN, encoding="utf-8")
        self.shim.mkdir()
        for name in ("gh", "git"):
            self.shim_file(name)

    def _path(self, where):
        where = Path(where)
        return where if where.is_absolute() else self.root / where

    def shim_file(self, name):
        path = self.shim / name
        path.write_text(SHIM_STAND_IN, encoding="utf-8")
        path.chmod(0o755)
        return path

    def repo(self, where):
        """一个主检出：有一次提交，协作目录按真仓库那样被忽略。"""
        path = self._path(where)
        path.mkdir(parents=True)
        git("init", "-q", str(path))
        (path / "README.md").write_text(f"# {path.name}\n", encoding="utf-8")
        (path / ".gitignore").write_text("/.claude/\n/.scratch/\n", encoding="utf-8")
        (path / "docs" / "design").mkdir(parents=True)
        (path / "docs" / "design" / "copy.md").write_text("# 文字规范\n", encoding="utf-8")
        git("-C", str(path), "add", "-A")
        git("-C", str(path), "commit", "-q", "-m", "初始提交")
        return path

    def worktree(self, main, where):
        """main 的一个 Git 工作树（工人的工作树就是这样的），在另一个目录下。"""
        path = self._path(where)
        path.parent.mkdir(parents=True, exist_ok=True)
        git("-C", str(main), "worktree", "add", "-q", "-b", f"issue-{path.name}", str(path))
        return path

    def bare_layout(self, where):
        """裸仓库加工作树：公共目录叫 orcboard.git，不叫 .git。返回（裸仓库, 它的工作树）。"""
        base = self._path(where)
        seed = self.repo(base / "seed")
        bare = base / "orcboard.git"
        git("clone", "-q", "--bare", str(seed), str(bare))
        shutil.rmtree(seed)
        tree = base / "orcboard-main"
        git("-C", str(bare), "worktree", "add", "-q", str(tree), "main")
        return bare, tree

    def plain(self, where):
        """不是 Git 仓库的目录。"""
        path = self._path(where)
        path.mkdir(parents=True)
        return path

    def coord(self, main, kind=CLAUDE):
        """主检出下的协作目录（本机目录，里面本来就有别的文件）。"""
        directory = main.joinpath(*COORD[kind])
        directory.mkdir(parents=True, exist_ok=True)
        notes = directory / "decisions.md"
        if not notes.exists():
            notes.write_text("# decisions\n\n- 2026-11-30 目标分支用 dev\n", encoding="utf-8")
        return directory

    def dispatch_text(self, main, text, kind=CLAUDE):
        path = self.coord(main, kind) / "dispatch.json"
        path.write_text(text, encoding="utf-8")
        return path

    def dispatch(self, main, privacy=_UNSET, kind=CLAUDE):
        """写一份 dispatch.json；不给 privacy 就不写这个键。"""
        data = {"repo": "example-org/orcboard", "target": "dev", "worktree_root": "../orcboard-wt",
                "fast_check_cmd": None, "required_checks": ["test", "drive"]}
        if privacy is not _UNSET:
            data["privacy"] = privacy
        return self.dispatch_text(main, json.dumps(data, ensure_ascii=False, indent=2) + "\n", kind)

    @staticmethod
    def snapshot(*trees):
        """这些目录下每个文件的内容摘要和每个子目录；`.git` 目录里面不看。"""
        seen = {}
        for tree in trees:
            for parent, dirs, files in os.walk(tree):
                dirs[:] = sorted(name for name in dirs if name != ".git")
                for name in dirs:
                    seen[os.path.join(parent, name)] = "目录"
                for name in files:
                    path = Path(parent, name)
                    seen[str(path)] = hashlib.sha256(path.read_bytes()).hexdigest()
        return seen


class Outcome:
    """一次 `orcboard lead` 的结果：退出码、打印出来的全部文字、替身 herdr 收到的调用。

    uncaught 是没接住的异常的类名（只在 `lead(…, uncaught=True)` 时才会有），没有就是 None。
    """

    def __init__(self, code, text, herdr, uncaught=None):
        self.code = code
        self.text = text
        self.herdr = herdr
        self.uncaught = uncaught


class LeadGuardCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.cli = load_cli()
        self.root = Path(tempfile.mkdtemp(prefix="orcboard-lead-guard-")).resolve()
        self.addCleanup(shutil.rmtree, self.root, ignore_errors=True)
        environ = mock.patch.dict(os.environ)
        environ.start()
        self.addCleanup(environ.stop)
        for name in (*GIT_REDIRECTS, "ORCBOARD_ROLES", "LEAD_PRIVACY"):
            os.environ.pop(name, None)
        self.box = Sandbox(self.root)
        os.environ["HOME"] = str(self.box.home)
        os.environ["ORCBOARD_ROLES_PY"] = str(self.box.roles_py)
        # 临时目录万一落在某个仓库里，git 也不许往上找到它。
        os.environ["GIT_CEILING_DIRECTORIES"] = str(self.root)
        # 调用方的 PATH：头尾各放一个只属于这条用例的目录，输出里出现哪一个都算带出了 PATH 的值。
        self.host_path = list(dict.fromkeys(
            entry for entry in os.environ.get("PATH", "").split(os.pathsep) if entry))
        self.path_front = str(self.root / "path-marker-front" / "bin")
        self.path_back = str(self.root / "path-marker-back" / "bin")
        self.set_caller_path([self.path_front, *self.host_path, self.path_back])
        self.herdr = FakeHerdr()
        # 别的项目的 workspace 和领队：真机上不止一个 workspace，要找的那个不排第一个。
        self.herdr.add_workspace("notes-app", [self.root / "elsewhere" / "notes-app"], "wB2")
        self.herdr.add_agent("lead-notes-app", "wB2:p1")

    # ── 夹具 ──────────────────────────────────────────────────────────
    def set_caller_path(self, entries):
        self.caller_path = list(entries)
        os.environ["PATH"] = os.pathsep.join(self.caller_path)

    def workspace(self, label, cwds, workspace_id="wA7", worker=True):
        """登记要起领队的那个 workspace；worker 为真时第一个有工作目录的窗格里有一个工人。返回各窗格的 id。"""
        panes = self.herdr.add_workspace(label, cwds, workspace_id)
        for pane, cwd in zip(panes, cwds):
            if worker and cwd is not None:
                self.herdr.add_agent("orc-x7", pane, kind="codex")
                break
        return panes

    def home_project(self, name):
        return self.box.home / "project" / name

    # ── 被测调用 ──────────────────────────────────────────────────────
    def lead(self, project, uncaught=False):
        """跑一次 `orcboard lead <project>`，herdr 换成替身。

        uncaught 为真时，没接住的异常照解释器的做法算进结果：回溯连同异常的字打到 stderr，退出码是 1。
        别的用例不开它：没接住的异常就让用例当场报错，不能被当成一次正常的「不启动」。
        """
        out, err = io.StringIO(), io.StringIO()
        code, said, escaped = None, "", None
        with mock.patch.object(self.cli.subprocess, "run", new=self.herdr.run), \
                contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            try:
                code = self.cli.main(["lead", project])
            except SystemExit as stop:  # sys.exit("…") 的字会打到 stderr，退出码是 1
                if stop.code is None:
                    code = 0
                elif isinstance(stop.code, int):
                    code = stop.code
                else:
                    code, said = 1, str(stop.code)
            except AssertionError:  # 替身和守卫自己报的错，照样让用例失败
                raise
            except Exception as error:
                if not uncaught:
                    raise
                code, said, escaped = 1, traceback.format_exc(), type(error).__name__
        text = "\n".join(part for part in (out.getvalue(), err.getvalue(), said) if part)
        return Outcome(code, text, self.herdr, escaped)

    def guard_args(self, main):
        """直接调 `lead_guard_env_args(主检出)`。返回（参数, 拒绝原因, 它打印的字）。"""
        out, err = io.StringIO(), io.StringIO()
        with contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            result = self.cli.lead_guard_env_args(main)
        self.assertIsInstance(result, tuple)
        self.assertEqual(len(result), 2)
        return result[0], result[1], out.getvalue() + err.getvalue()

    # ── 断言 ──────────────────────────────────────────────────────────
    def assert_started(self, outcome, kind="tab"):
        """照常启动：退出码 0，开了一个窗口，起了领队并发了提示词。返回开窗口那条命令的参数。"""
        self.assertEqual(outcome.code, 0, f"应当照常启动：\n{outcome.text}")
        created = outcome.herdr.calls_of(kind, "create")
        self.assertEqual(len(created), 1, f"应当开且只开一个窗口（herdr {kind} create）")
        other = "workspace" if kind == "tab" else "tab"
        self.assertEqual(len(outcome.herdr.calls_of(other, "create")), 0, f"不该走 herdr {other} create")
        self.assertEqual(len(outcome.herdr.calls_of("agent", "start")), 1, "应当起一次领队")
        self.assertEqual(len(outcome.herdr.calls_of("agent", "prompt")), 1, "应当发一次提示词")
        self.assert_no_path_value(outcome.text)
        return created[0]

    def assert_started_guarded(self, outcome, kind="tab", cwd=None):
        """照常启动并带上了拦截；没有打印「没带拦截」之类的话。给了 cwd 就连新窗口的工作目录一起查。"""
        created = self.assert_started(outcome, kind)
        self.assert_guarded(created)
        if cwd is not None:
            self.assert_cwd(created, cwd)
        self.assert_no_notice(outcome)
        self.assertNotIn(NOTICE_WORDS[1], outcome.text, "带上了拦截，不该说没有带")
        return created

    def assert_started_unguarded(self, outcome, kind="tab", cwd=None):
        """照常启动，没有多带任何 --env 参数；找到了主检出，所以也没有那一行提示。"""
        created = self.assert_started(outcome, kind)
        self.assert_unguarded(created)
        if cwd is not None:
            self.assert_cwd(created, cwd)
        self.assert_no_notice(outcome)
        return created

    def assert_refused(self, outcome, names=None, silent_about=None):
        """不启动：返回 1，没开窗口、没起领队，说了原因，原因里不带 PATH 的值。"""
        self.assertEqual(outcome.code, 1, f"应当不启动并返回 1：\n{outcome.text}")
        launches = [masked(argv) for argv in outcome.herdr.launches()]
        self.assertEqual(launches, [], "不启动时不该开窗口、起领队或发提示词")
        self.assert_refusal_text(outcome.text, names, silent_about)

    def assert_refusal_text(self, text, names=None, silent_about=None):
        self.assertTrue(text.strip(), "不启动时要说出原因")
        self.assert_no_path_value(text)
        if names:
            self.assertTrue(mentions(text, names), f"报错里要有缺的那个文件名 {names}：\n{text}")
        if silent_about:
            self.assertFalse(mentions(text, silent_about), f"缺的是 {names}，报错里不该点 {silent_about} 的名：\n{text}")

    def assert_guarded(self, argv):
        """带上了拦截：一个 LEAD_PRIVACY=required；一个 PATH，以拦截目录开头，拦截目录只出现一次，其余原样。"""
        pairs = env_pairs(argv)
        names = [name for name, _ in pairs]
        self.assertEqual(names.count("LEAD_PRIVACY"), 1, f"应当带上一个 LEAD_PRIVACY，实际的 --env：{names}")
        self.assertEqual(dict(pairs)["LEAD_PRIVACY"], "required")
        self.assertEqual(names.count("PATH"), 1, f"应当带上一个 PATH，实际的 --env：{names}")
        entries = dict(pairs)["PATH"].split(os.pathsep)
        shim = str(self.box.shim)
        self.assertTrue(entries[0] == shim, "PATH 应当以拦截目录开头")
        self.assertEqual(entries.count(shim), 1, "拦截目录在 PATH 里只应出现一次")
        rest = [entry for entry in self.caller_path if entry != shim]
        self.assertTrue(entries[1:] == rest, "PATH 里拦截目录后面应当是调用方原来的 PATH，顺序不变")

    def assert_unguarded(self, argv):
        """没有多带任何 --env 参数。"""
        extra = [word for word in argv if word == "--env" or word.startswith("--env=")]
        self.assertEqual(extra, [], "不该多带 --env 参数")

    def assert_cwd(self, argv, expected):
        values = option_values(argv, "--cwd")
        self.assertEqual(len(values), 1, "新窗口应当有且只有一个 --cwd")
        self.assertEqual(os.path.realpath(values[0]), os.path.realpath(expected), "新窗口的工作目录不对")

    def assert_no_path_value(self, text, *more):
        """任何输出都不带 PATH 的值：调用方 PATH 的头尾两项、「拦截目录 + 分隔符」这个开头，一个都不出现。

        more 是这条用例另外要查的（叫法, 那一段）。失败信息只报叫法，不把输出打出来。
        """
        pieces = (("调用方 PATH 的第一项", self.path_front), ("调用方 PATH 的最后一项", self.path_back),
                  ("拦截目录后面紧跟 PATH 分隔符", str(self.box.shim) + os.pathsep), *more)
        found = [label for label, piece in pieces if piece in text]
        self.assertEqual(found, [], "输出里带出了 PATH 的值")

    def assert_no_notice(self, outcome):
        self.assertEqual(notice_lines(outcome.text), [], "找到了主检出，不该打印「没找到主检出、这次没有带拦截」")

    def assert_notice(self, outcome):
        self.assertEqual(len(notice_lines(outcome.text)), 1,
                         f"输出里应当有一行同时说到「主检出」和「没有带拦截」：\n{outcome.text}")


class ExistingWorkspaceTest(LeadGuardCase):
    """项目已有 workspace：看每个窗格所属的主检出，再加上 ~/project/<workspace 名>。"""

    def setUp(self):
        super().setUp()
        self.main = self.box.repo("src/orcboard-main")

    def test_first_pane_in_worker_worktree(self):
        """第一个窗格在工人工作树里，主检出写 required：带上，PATH 里拦截目录只出现一次，新窗口开在主检出。"""
        self.box.dispatch(self.main, privacy="required")
        first = self.box.worktree(self.main, "wt/orc-x7")
        second = self.box.worktree(self.main, "wt/orc-t9")
        self.workspace("OrcBoard", [first, second / "docs" / "design"])
        # 调用方自己就在带拦截的窗口里：PATH 里已经有拦截目录。
        shim = str(self.box.shim)
        self.set_caller_path([self.path_front, *self.host_path, shim, self.path_back, shim])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_first_pane_in_subdirectory_of_main_checkout(self):
        """第一个窗格在主检出的子目录里，主检出写 required：带上，新窗口开在主检出。"""
        self.box.dispatch(self.main, privacy="required")
        worker = self.box.worktree(self.main, "wt/orc-x7")
        self.workspace("OrcBoard", [self.main / "docs" / "design", worker])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_first_pane_outside_git_and_another_in_main_checkout(self):
        """第一个窗格在不是 Git 仓库的目录里，另一个窗格在主检出里，主检出写 required：带上，工作目录是主检出。"""
        self.box.dispatch(self.main, privacy="required")
        plain = self.box.plain("downloads/logs")
        self.workspace("OrcBoard", [None, plain, self.main])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_first_pane_directory_gone_and_another_in_main_checkout(self):
        """第一个窗格的工作目录已经被删掉（收掉的工作树），另一个窗格在主检出里：照样带上，工作目录是主检出。"""
        self.box.dispatch(self.main, privacy="required")
        gone = self.root / "wt" / "orc-x3"
        self.workspace("OrcBoard", [gone, self.main])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_first_pane_in_another_repository(self):
        """第一个窗格在别的仓库里（那边没有设置文件），另一个窗格在本项目的工作树里，本项目主检出写 required：带上。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        worker = self.box.worktree(self.main, "wt/orc-x7")
        self.workspace("OrcBoard", [other, worker])
        self.assert_started_guarded(self.lead("OrcBoard"))

    def test_one_required_among_two_repositories(self):
        """两个窗格分属两个仓库，一个写 off、一个写 required：带上（任何一个是 required 就带）。"""
        self.box.dispatch(self.main, privacy="off")
        other = self.box.repo("src/shop-demo")
        self.box.dispatch(other, privacy="required")
        self.workspace("OrcBoard", [self.main, self.box.worktree(other, "wt/shop-x2")])
        self.assert_started_guarded(self.lead("OrcBoard"))

    def test_two_required_repositories_carry_one_guard(self):
        """两个窗格分属两个仓库，都写 required：只带一份（一个 LEAD_PRIVACY、一个 PATH）。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        self.box.dispatch(other, privacy="required")
        self.workspace("OrcBoard", [self.box.worktree(self.main, "wt/orc-x7"), self.box.worktree(other, "wt/shop-x2")])
        self.assert_started_guarded(self.lead("OrcBoard"))

    def test_required_first_is_kept_when_later_repositories_have_none(self):
        """三个窗格分属三个仓库，第一个写 required，后面的一个写 off、一个没有设置文件：照样带上，后面的不盖掉前面的。"""
        self.box.dispatch(self.main, privacy="required")
        off = self.box.repo("src/shop-demo")
        self.box.dispatch(off, privacy="off")
        without_file = self.box.repo("src/blog-demo")
        self.workspace("OrcBoard", [self.box.worktree(self.main, "wt/orc-x7"), off,
                                    self.box.worktree(without_file, "wt/blog-x1")])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_unreadable_setting_in_second_repository_refuses(self):
        """两个窗格分属两个仓库，第一个写 required，第二个的设置不是合法 JSON：不启动。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        self.box.dispatch_text(other, TRUNCATED_JSON)
        self.workspace("OrcBoard", [self.main, self.box.worktree(other, "wt/shop-x2")])
        self.assert_refused(self.lead("OrcBoard"))

    def test_unreadable_setting_in_first_repository_refuses(self):
        """两个窗格分属两个仓库，第一个（停在工作树里）的设置不是合法 JSON，第二个写 required：不启动。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        self.box.dispatch_text(other, TRUNCATED_JSON)
        self.workspace("OrcBoard", [self.box.worktree(other, "wt/shop-x2"), self.main])
        self.assert_refused(self.lead("OrcBoard"))

    def test_first_pane_in_bare_layout_and_another_in_project_worktree(self):
        """第一个窗格在算不出主检出的布局里（裸仓库加工作树），另一个在本项目的工作树里：跳过算不出的，带上。"""
        self.box.dispatch(self.main, privacy="required")
        _bare, tree = self.box.bare_layout("bare")
        self.workspace("OrcBoard", [tree, self.box.worktree(self.main, "wt/orc-x7")])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_home_project_directory_is_read_when_panes_are_outside_git(self):
        """窗格都不在 Git 仓库里，~/project/<workspace 名> 是主检出并写 required：带上，新窗口开在那里。"""
        project = self.box.repo(self.home_project("OrcBoard"))
        self.box.dispatch(project, privacy="required")
        self.workspace("OrcBoard", [self.box.plain("downloads/logs"), None])
        # 用 workspace id 起，目录仍按 workspace 的名字找
        self.assert_started_guarded(self.lead("wA7"), cwd=project)

    def test_home_project_directory_is_read_beside_the_panes(self):
        """窗格在一个仓库里（写 off），~/project/<workspace 名> 是另一个仓库并写 required：带上，工作目录用窗格的。"""
        self.box.dispatch(self.main, privacy="off")
        project = self.box.repo(self.home_project("OrcBoard"))
        self.box.dispatch(project, privacy="required")
        self.workspace("OrcBoard", [self.main])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_home_project_directory_with_invalid_setting_refuses(self):
        """窗格的仓库写 required，~/project/<workspace 名> 是另一个仓库、privacy 是别的值：不启动。"""
        self.box.dispatch(self.main, privacy="required")
        project = self.box.repo(self.home_project("OrcBoard"))
        self.box.dispatch(project, privacy="on")
        self.workspace("OrcBoard", [self.main])
        self.assert_refused(self.lead("OrcBoard"))

    def test_home_project_directory_outside_git_is_not_read(self):
        """~/project/<workspace 名> 不是 Git 仓库：不算进来，里面的设置不读。"""
        self.box.dispatch(self.main, privacy="required")
        project = self.box.plain(self.home_project("OrcBoard"))
        self.box.dispatch_text(project, "{不是设置文件")
        self.workspace("OrcBoard", [self.box.worktree(self.main, "wt/orc-x7")])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_other_workspaces_panes_are_not_read(self):
        """只看这个 workspace 的窗格：别的 workspace 的窗格所在仓库写 required，本项目没有设置文件，不带。"""
        foreign = self.box.repo("src/shop-demo")
        self.box.dispatch(foreign, privacy="required")
        self.herdr.add_workspace("shop-demo", [foreign], "wC4")
        self.herdr.add_agent("lead-shop-demo", "wC4:p1")
        self.workspace("OrcBoard", [self.box.worktree(self.main, "wt/orc-x7")])
        self.assert_started_unguarded(self.lead("OrcBoard"), cwd=self.main)

    def test_new_tab_starts_in_current_leads_main_checkout(self):
        """有现任领队：新窗口的工作目录用它那个窗格的主检出，不用排第一个的窗格的。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        worker = self.box.worktree(self.main, "wt/orc-x7")
        lead_tree = self.box.worktree(self.main, "wt/orc-r4")
        panes = self.workspace("OrcBoard", [other, worker, lead_tree / "docs"], worker=False)
        self.herdr.add_agent("lead-orcboard-old1", panes[0])  # 已交班的旧领队不算现任
        self.herdr.add_agent("orc-x7", panes[1], kind="codex")
        self.herdr.add_agent("lead-orcboard", panes[2])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_new_tab_starts_in_first_computable_main_checkout_without_lead(self):
        """没有现任领队：新窗口的工作目录用第一个算得出的主检出。"""
        self.box.dispatch(self.main, privacy="required")
        other = self.box.repo("src/shop-demo")
        other_worker = self.box.worktree(other, "wt/shop-x2")
        self.workspace("OrcBoard", [self.box.plain("downloads/logs"), other_worker, self.main])
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=other)

    def test_no_main_checkout_found_starts_with_one_notice_line(self):
        """所有窗格都不在 Git 仓库里，~/project/<名字> 也不是：照常启动，输出里有「没找到主检出、这次没有带拦截」。"""
        first = self.box.plain("downloads/logs")
        self.box.plain(self.home_project("OrcBoard"))
        self.workspace("OrcBoard", [first, self.box.plain("downloads/exports")])
        outcome = self.lead("OrcBoard")
        tab = self.assert_started(outcome)
        self.assert_unguarded(tab)
        self.assert_cwd(tab, first)  # 照现在的办法取目录
        self.assert_notice(outcome)

    def test_bare_repository_layout_counts_as_no_main_checkout(self):
        """公共目录的名字不是 .git（裸仓库加工作树）：按算不出主检出处理，不把裸仓库的上一级当主检出。"""
        bare, tree = self.box.bare_layout("bare")
        self.box.dispatch(bare.parent, privacy="required")  # 裸仓库的上一级不是检出，里面的设置不算数
        self.workspace("OrcBoard", [tree / "docs" / "design"])
        outcome = self.lead("OrcBoard")
        tab = self.assert_started(outcome)
        self.assert_unguarded(tab)
        self.assert_cwd(tab, tree)  # 照现在的办法取目录：窗格所在检出的顶层
        self.assert_notice(outcome)


class Rule:
    """一条设置规则：怎么摆（主检出下的协作目录、拦截目录），该有什么结果。

    names 是不启动时报错里必须点到的文件名，silent_about 是不该点到的那个：缺 gh 就说 gh，不把 git 也报出来，
    看的人才知道缺的是哪个。
    """

    def __init__(self, title, arrange, expect, names=None, silent_about=None):
        self.title = title
        self.arrange = arrange
        self.expect = expect
        self.names = names
        self.silent_about = silent_about


GUARDED, UNGUARDED, REFUSED = "带上", "不带", "不启动"


def _required(box, main):
    box.dispatch(main, privacy="required")


def _scratch_required(box, main):
    box.dispatch(main, privacy="required", kind=SCRATCH)


def _claude_dir_without_file(box, main):
    box.coord(main, CLAUDE)


def _claude_dir_without_file_scratch_required(box, main):
    box.coord(main, CLAUDE)
    box.dispatch(main, privacy="required", kind=SCRATCH)


def _claude_off_scratch_required(box, main):
    box.dispatch(main, privacy="off")
    box.dispatch(main, privacy="required", kind=SCRATCH)


def _off(box, main):
    box.dispatch(main, privacy="off")


def _no_privacy_key(box, main):
    box.dispatch(main)


def _no_dispatch_file(box, main):
    pass


def _off_with_incomplete_shim(box, main):
    box.dispatch(main, privacy="off")
    (box.shim / "gh").unlink()


def _invalid_json(box, main):
    box.dispatch_text(main, TRUNCATED_JSON)


def _scratch_invalid_json(box, main):
    box.dispatch_text(main, TRUNCATED_JSON, kind=SCRATCH)


def _other_value(box, main):
    box.dispatch(main, privacy="on")


def _not_an_object(box, main):
    box.dispatch_text(main, '["required"]\n')


def _unreadable(box, main):
    (box.coord(main, CLAUDE) / "dispatch.json").mkdir()


def _shim_directory_missing(box, main):
    box.dispatch(main, privacy="required")
    shutil.rmtree(box.shim)


def _shim_without(name):
    def arrange(box, main):
        box.dispatch(main, privacy="required")
        (box.shim / name).unlink()
    return arrange


def _shim_not_executable(name):
    def arrange(box, main):
        box.dispatch(main, privacy="required")
        (box.shim / name).chmod(0o644)
    return arrange


def _shim_gh_is_a_directory(box, main):
    box.dispatch(main, privacy="required")
    (box.shim / "gh").unlink()
    (box.shim / "gh").mkdir()


RULES = {
    "claude_coord_required": Rule(
        "`.claude/coord/dispatch.json` 写 required：带上", _required, GUARDED),
    "scratch_coord_required": Rule(
        "没有 `.claude/coord` 目录，`.scratch/coord/dispatch.json` 写 required：带上", _scratch_required, GUARDED),
    "claude_coord_without_file": Rule(
        "`.claude/coord` 目录在、里面没有 dispatch.json：不带，照常启动", _claude_dir_without_file, UNGUARDED),
    "claude_coord_without_file_beats_scratch_required": Rule(
        "`.claude/coord` 目录在、里面没有 dispatch.json，`.scratch/coord` 写 required：只认前者，不带",
        _claude_dir_without_file_scratch_required, UNGUARDED),
    "claude_coord_off_beats_scratch_required": Rule(
        "`.claude/coord` 写 off、`.scratch/coord` 写 required：只认前者，不带", _claude_off_scratch_required, UNGUARDED),
    "privacy_off": Rule(
        "privacy 为 off：不多带任何 --env 参数，照常启动", _off, UNGUARDED),
    "no_privacy_key": Rule(
        "dispatch.json 里没有 privacy 这个键：不多带任何 --env 参数，照常启动", _no_privacy_key, UNGUARDED),
    "no_dispatch_file": Rule(
        "没有 dispatch.json：不多带任何 --env 参数，照常启动", _no_dispatch_file, UNGUARDED),
    "off_with_incomplete_shim": Rule(
        "privacy 为 off 时拦截目录缺文件也不管：照常启动", _off_with_incomplete_shim, UNGUARDED),
    "invalid_json": Rule(
        "dispatch.json 不是合法 JSON：不启动，返回 1", _invalid_json, REFUSED),
    "scratch_coord_invalid_json": Rule(
        "没有 `.claude/coord` 目录，`.scratch/coord/dispatch.json` 不是合法 JSON：不启动", _scratch_invalid_json,
        REFUSED),
    "privacy_other_value": Rule(
        "privacy 是 off、required 以外的值：不启动，返回 1", _other_value, REFUSED),
    "not_a_json_object": Rule(
        "dispatch.json 不是 JSON 对象：不启动", _not_an_object, REFUSED),
    "dispatch_unreadable": Rule(
        "dispatch.json 读不了（是个目录）：不启动", _unreadable, REFUSED),
    "shim_directory_missing": Rule(
        "privacy 为 required，拦截目录不存在：不启动", _shim_directory_missing, REFUSED),
    "shim_without_gh": Rule(
        "拦截目录存在但缺 gh：不启动，返回 1，报错里有 gh", _shim_without("gh"), REFUSED, "gh", "git"),
    "shim_without_git": Rule(
        "拦截目录存在但缺 git：不启动，返回 1，报错里有 git", _shim_without("git"), REFUSED, "git", "gh"),
    "shim_gh_not_executable": Rule(
        "拦截目录里 gh 在但不可执行：不启动，报错里有 gh", _shim_not_executable("gh"), REFUSED, "gh", "git"),
    "shim_git_not_executable": Rule(
        "拦截目录里 git 在但不可执行：不启动，报错里有 git", _shim_not_executable("git"), REFUSED, "git", "gh"),
    "shim_gh_is_a_directory": Rule(
        "拦截目录里 gh 是个目录、不是文件：不启动，报错里有 gh", _shim_gh_is_a_directory, REFUSED, "gh", "git"),
}

# 同一规则的三处，各自明写要过哪些规则。
#   tab：已有 workspace 的那条路径（`herdr tab create` 前的那处调用）。窗格都停在工人工作树里，设置只在主检出里。
#   workspace：新建 workspace 的那条路径（`herdr workspace create` 前的那处调用）。~/project/<项目> 就是主检出。
#   direct：`lead_guard_env_args(主检出)` 本身。
SITE_TITLES = {"tab": "已有 workspace、窗格都在工人工作树里", "workspace": "新建 workspace", "direct": "lead_guard_env_args"}
SITE_RULES = {
    "tab": tuple(RULES),
    "workspace": (
        "claude_coord_required", "scratch_coord_required", "privacy_off", "no_dispatch_file", "invalid_json",
        "scratch_coord_invalid_json", "shim_without_gh", "shim_without_git", "shim_gh_not_executable",
        "shim_git_not_executable", "shim_gh_is_a_directory",
    ),
    "direct": (
        "scratch_coord_required", "scratch_coord_invalid_json", "shim_without_gh", "shim_without_git",
        "shim_gh_not_executable", "shim_git_not_executable", "shim_gh_is_a_directory",
    ),
}


class SettingsRulesTest(LeadGuardCase):
    """协作目录的找法、设置合不合法、拦截目录完不完整：三处各过一遍（用例在类后面按 SITE_RULES 逐条生成）。"""

    def check_tab(self, rule):
        main = self.box.repo("src/orcboard-main")
        first = self.box.worktree(main, "wt/orc-x7")
        second = self.box.worktree(main, "wt/orc-t9")
        rule.arrange(self.box, main)
        self.workspace("OrcBoard", [first, second])
        self.check_launch(rule, self.lead("OrcBoard"), "tab", main)

    def check_workspace(self, rule):
        main = self.box.repo(self.home_project("orcboard"))
        rule.arrange(self.box, main)
        self.check_launch(rule, self.lead("orcboard"), "workspace", main)

    def check_launch(self, rule, outcome, kind, main):
        # 开没开拦截，新窗口都开在主检出。
        if rule.expect == REFUSED:
            self.assert_refused(outcome, rule.names, rule.silent_about)
        elif rule.expect == GUARDED:
            self.assert_started_guarded(outcome, kind, cwd=main)
        else:
            self.assert_started_unguarded(outcome, kind, cwd=main)

    def check_direct(self, rule):
        main = self.box.repo("src/orcboard-main")
        rule.arrange(self.box, main)
        args, reason, said = self.guard_args(main)
        if rule.expect == REFUSED:
            self.assertTrue(args is None, "应当拒绝：不给参数，只给原因")
            self.assertIsInstance(reason, str)
            self.assert_refusal_text(reason + "\n" + said, rule.names, rule.silent_about)
            return
        self.assertIsNone(reason, f"不该拒绝：{reason}")
        self.assertIsInstance(args, list)
        if rule.expect == GUARDED:
            self.assert_guarded(args)
        else:
            self.assertEqual(masked(args), [])
        self.assert_no_path_value(said)


def _rule_test(site, key):
    rule = RULES[key]

    def test(self):
        getattr(self, f"check_{site}")(rule)

    test.__name__ = f"test_{site}__{key}"
    test.__qualname__ = f"{SettingsRulesTest.__qualname__}.{test.__name__}"
    test.__doc__ = f"{SITE_TITLES[site]}：{rule.title}"
    return test


for _site, _keys in SITE_RULES.items():
    for _key in _keys:
        _test = _rule_test(_site, _key)
        setattr(SettingsRulesTest, _test.__name__, _test)


class FirstPaneInMainCheckoutTest(LeadGuardCase):
    """第一个窗格就在主检出顶层（最常见的摆法）：现有行为不变。"""

    def setUp(self):
        super().setUp()
        self.main = self.box.repo("src/orcboard-main")
        self.workspace("OrcBoard", [self.main, self.box.worktree(self.main, "wt/orc-x7")])

    def test_required_is_carried(self):
        """主检出写 required：带上，新窗口开在主检出。"""
        self.box.dispatch(self.main, privacy="required")
        self.assert_started_guarded(self.lead("OrcBoard"), cwd=self.main)

    def test_off_adds_no_env(self):
        """privacy 为 off：不多带任何 --env 参数，照常启动。"""
        self.box.dispatch(self.main, privacy="off")
        self.assert_started_unguarded(self.lead("OrcBoard"), cwd=self.main)

    def test_no_dispatch_file_adds_no_env(self):
        """没有 dispatch.json：不多带任何 --env 参数，照常启动。"""
        self.assert_started_unguarded(self.lead("OrcBoard"), cwd=self.main)

    def test_invalid_json_refuses(self):
        """dispatch.json 不是合法 JSON：不启动，返回 1，输出里没有 PATH 的值。"""
        self.box.dispatch_text(self.main, TRUNCATED_JSON)
        self.assert_refused(self.lead("OrcBoard"))

    def test_other_privacy_value_refuses(self):
        """privacy 是别的值：不启动，返回 1，输出里没有 PATH 的值。"""
        self.box.dispatch(self.main, privacy="on")
        self.assert_refused(self.lead("OrcBoard"))


class NewWorkspaceTest(LeadGuardCase):
    """Herdr 里还没有这个项目的 workspace：从 ~/project/<项目> 算主检出，设置从主检出读。"""

    def test_project_directory_is_a_worktree(self):
        """~/project/<项目> 是别处主检出的工作树，主检出写 required：带上。"""
        main = self.box.repo("src/orcboard-main")
        self.box.dispatch(main, privacy="required")
        self.box.worktree(main, self.home_project("orcboard"))
        self.assert_started_guarded(self.lead("orcboard"), "workspace")

    def test_project_directory_is_a_worktree_opens_in_main_checkout(self):
        """~/project/<项目> 是别处主检出的工作树，主检出写 required：带上，新 workspace 开在主检出，不开在工作树里。"""
        main = self.box.repo("src/orcboard-main")
        self.box.dispatch(main, privacy="required")
        self.box.worktree(main, self.home_project("orcboard"))
        self.assert_started_guarded(self.lead("orcboard"), "workspace", cwd=main)

    def test_project_directory_is_a_worktree_without_guard_opens_in_main_checkout(self):
        """~/project/<项目> 是别处主检出的工作树，主检出写 off：不带，新 workspace 一样开在主检出。"""
        main = self.box.repo("src/orcboard-main")
        self.box.dispatch(main, privacy="off")
        self.box.worktree(main, self.home_project("orcboard"))
        self.assert_started_unguarded(self.lead("orcboard"), "workspace", cwd=main)

    def test_incomplete_shim_with_setting_in_scratch_coord_refuses(self):
        """设置在 `.scratch/coord`、写 required，拦截目录缺 git：不启动，没有新建 workspace。"""
        main = self.box.repo(self.home_project("orcboard"))
        self.box.dispatch(main, privacy="required", kind=SCRATCH)
        (self.box.shim / "git").unlink()
        self.assert_refused(self.lead("orcboard"), "git", "gh")


class PathValueNeverPrintedTest(LeadGuardCase):
    """任何输出都不带 PATH 的值：herdr 报错回显参数、截短了回显、卡住到超时，都一样。"""

    def test_failed_tab_create_does_not_echo_path(self):
        """`herdr tab create` 失败并在报错里回显参数：输出里没有 PATH 的值。"""
        main = self.box.repo("src/orcboard-main")
        self.box.dispatch(main, privacy="required")
        self.workspace("OrcBoard", [main, self.box.worktree(main, "wt/orc-x7")])
        self.herdr.failing.add(("tab", "create"))
        outcome = self.lead("OrcBoard")
        attempts = outcome.herdr.calls_of("tab", "create")
        self.assertEqual(len(attempts), 1, "应当试过一次带拦截的 herdr tab create")
        self.assert_guarded(attempts[0])  # 回显出来的参数里确实有 PATH
        self.assertNotEqual(outcome.code, 0, "开 tab 失败不能算启动成功")
        self.assertEqual(outcome.herdr.calls_of("agent", "start"), [], "开 tab 失败后不该再起领队")
        self.assert_no_path_value(outcome.text)

    def test_failed_workspace_create_does_not_echo_path(self):
        """`herdr workspace create` 失败并在报错里回显参数：输出里没有 PATH 的值。"""
        main = self.box.repo(self.home_project("orcboard"))
        self.box.dispatch(main, privacy="required")
        self.herdr.failing.add(("workspace", "create"))
        outcome = self.lead("orcboard")
        attempts = outcome.herdr.calls_of("workspace", "create")
        self.assertEqual(len(attempts), 1, "应当试过一次带拦截的 herdr workspace create")
        self.assert_guarded(attempts[0])
        self.assertNotEqual(outcome.code, 0, "新建 workspace 失败不能算启动成功")
        self.assertEqual(outcome.herdr.calls_of("agent", "start"), [], "新建 workspace 失败后不该再起领队")
        self.assert_no_path_value(outcome.text)

    # ── 截短了回显、卡住到超时：两处各一条 ────────────────────────────
    def guarded_tab_site(self):
        """已有 workspace，主检出写 required：下一步是带拦截的 `herdr tab create`。返回项目名。"""
        main = self.box.repo("src/orcboard-main")
        self.box.dispatch(main, privacy="required")
        self.workspace("OrcBoard", [self.box.worktree(main, "wt/orc-x7"), main])
        return "OrcBoard"

    def guarded_workspace_site(self):
        """还没有 workspace，~/project/<项目> 写 required：下一步是带拦截的 `herdr workspace create`。返回项目名。"""
        main = self.box.repo(self.home_project("orcboard"))
        self.box.dispatch(main, privacy="required")
        return "orcboard"

    def spaced_caller_path(self):
        """调用方 PATH 的第二项换成带空格的目录。返回（报错该截到第几个字, 另外要查的那一段）。

        截在带空格那一项后面一点：空格后面的半截目录名、下一项的开头都还留在回显里。
        """
        tail = os.path.join("Support", "orc-tools", "bin")
        spaced = str(self.root / ("Application " + tail))
        self.set_caller_path([self.path_front, spaced, *self.host_path, self.path_back])
        shown = "PATH=" + os.pathsep.join([str(self.box.shim), self.path_front, spaced])
        return len(shown) + 7, ("带空格那一项空格后面的半截", tail)

    def assert_stopped_without_path(self, outcome, kind, *more):
        """开窗口这一步没成：试过一次带拦截的 `herdr <kind> create`，输出里没有 PATH 的值，退出码不是 0，没有接着起领队。"""
        attempts = outcome.herdr.calls_of(kind, "create")
        self.assertEqual(len(attempts), 1, f"应当试过一次带拦截的 herdr {kind} create")
        self.assert_guarded(attempts[0])  # 命令行里确实有 PATH
        self.assert_no_path_value(outcome.text, *more)
        self.assertIsNone(outcome.uncaught, f"herdr {kind} create 没成要报成一句话，不能让异常一路冒出去")
        self.assertNotEqual(outcome.code, 0, f"herdr {kind} create 没成，不能算启动成功")
        later = [masked(argv) for argv in outcome.herdr.launches() if argv is not attempts[0]]
        self.assertEqual(later, [], f"herdr {kind} create 没成，不该再开窗口、起领队或发提示词")
        self.assertTrue(outcome.text.strip(), "要说出是哪一步没成")

    def test_clipped_echo_from_tab_create_does_not_print_path(self):
        """`herdr tab create` 失败，报错把带 PATH 的参数截短了回显，PATH 里有带空格的目录：输出里没有 PATH 的值。"""
        project = self.guarded_tab_site()
        keep, piece = self.spaced_caller_path()
        self.herdr.clipped[("tab", "create")] = keep
        self.assert_stopped_without_path(self.lead(project), "tab", piece)

    def test_clipped_echo_from_workspace_create_does_not_print_path(self):
        """`herdr workspace create` 失败，报错把带 PATH 的参数截短了回显，PATH 里有带空格的目录：输出里没有 PATH 的值。"""
        project = self.guarded_workspace_site()
        keep, piece = self.spaced_caller_path()
        self.herdr.clipped[("workspace", "create")] = keep
        self.assert_stopped_without_path(self.lead(project), "workspace", piece)

    def test_stuck_tab_create_does_not_print_path(self):
        """`herdr tab create` 卡住到超时：不算启动成功，没有起领队，输出里没有 PATH 的值。"""
        project = self.guarded_tab_site()
        self.herdr.hanging.add(("tab", "create"))
        self.assert_stopped_without_path(self.lead(project, uncaught=True), "tab")

    def test_stuck_workspace_create_does_not_print_path(self):
        """`herdr workspace create` 卡住到超时：不算启动成功，没有起领队，输出里没有 PATH 的值。"""
        project = self.guarded_workspace_site()
        self.herdr.hanging.add(("workspace", "create"))
        self.assert_stopped_without_path(self.lead(project, uncaught=True), "workspace")


class ProjectFilesUntouchedTest(LeadGuardCase):
    """只读设置：不写 dispatch.json，不改任何项目的文件，不在工作树里建协作目录。"""

    def setUp(self):
        super().setUp()
        self.main = self.box.repo("src/orcboard-main")
        self.worker = self.box.worktree(self.main, "wt/orc-x7")
        self.other = self.box.repo("src/shop-demo")

    def trees(self):
        return self.box.snapshot(self.main, self.worker, self.other, self.box.scripts)

    def test_start_leaves_every_file_as_it_was(self):
        """照常启动（设置在 `.scratch/coord`）前后，主检出、工作树、别的仓库和领队工具目录一个文件都没变。"""
        self.box.dispatch(self.main, privacy="required", kind=SCRATCH)
        self.workspace("OrcBoard", [self.worker, self.other, self.main / "docs"])
        before = self.trees()
        outcome = self.lead("OrcBoard")
        self.assertEqual(outcome.code, 0, outcome.text)
        self.assertEqual(self.trees(), before)

    def test_refusal_leaves_every_file_as_it_was(self):
        """不启动（设置不是合法 JSON）前后，一个文件都没变。"""
        self.box.dispatch_text(self.main, TRUNCATED_JSON)
        self.workspace("OrcBoard", [self.main / "docs", self.worker, self.other])
        before = self.trees()
        outcome = self.lead("OrcBoard")
        self.assertEqual(outcome.code, 1, outcome.text)
        self.assertEqual(self.trees(), before)


class MainCheckoutUnchangedTest(LeadGuardCase):
    """`main_checkout()`（本脚本所在仓库的主检出）结果和改之前一样。"""

    def checkout_for(self, here):
        with mock.patch.object(self.cli, "HERE", here):
            found = self.cli.main_checkout()
        self.assertIsInstance(found, Path)
        return found

    def test_script_in_main_checkout(self):
        """脚本在主检出里：就是这个主检出。"""
        main = self.box.repo("src/orcboard-main")
        self.assertEqual(self.checkout_for(main), main)

    def test_script_in_subdirectory_of_main_checkout(self):
        """脚本在主检出的子目录里：还是这个主检出。"""
        main = self.box.repo("src/orcboard-main")
        self.assertEqual(self.checkout_for(main / "docs" / "design"), main)

    def test_script_in_worktree(self):
        """脚本在工作树里：是它的主检出。"""
        main = self.box.repo("src/orcboard-main")
        worker = self.box.worktree(main, "wt/orc-x7")
        self.assertEqual(self.checkout_for(worker), main)

    def test_script_outside_git(self):
        """脚本不在 Git 里：就是脚本所在的目录。"""
        here = self.box.plain("opt/orcboard")
        self.assertEqual(self.checkout_for(here), here)

    def test_script_in_bare_repository_layout(self):
        """公共目录的名字不是 .git：按算不出处理，就是脚本所在的目录。"""
        _bare, tree = self.box.bare_layout("bare")
        self.assertEqual(self.checkout_for(tree), tree)


class GuardDocstringTest(LeadGuardCase):
    def test_docstring_states_the_new_rules(self):
        """`lead_guard_env_args` 的说明文字同步成新规矩：两个协作目录、gh 和 git 两个文件都写到。"""
        doc = self.cli.lead_guard_env_args.__doc__ or ""
        self.assertIn(".claude/coord", doc)
        self.assertIn(".scratch/coord", doc)
        self.assertTrue(mentions(doc, "gh") and mentions(doc, "git"), "说明文字里要写到 gh 和 git 两个文件")


class FakeHerdrServesTheBaseTest(LeadGuardCase):
    """替身撑得起底座（#66、#67）：`subprocess.run` 换成替身，直接调底座的公开函数。

    下一张单把 `orcboard lead` 改调底座后，上面的用例要红只能是因为行为错了，不能是因为替身不认底座的命令。
    """

    def setUp(self):
        super().setUp()
        from orc.base import terminal
        self.terminal = terminal
        patched = mock.patch.object(subprocess, "run", new=self.herdr.run)
        patched.start()
        self.addCleanup(patched.stop)
        self.main = self.root / "src" / "orcboard-main"
        self.panes = self.workspace("OrcBoard", [self.main, None, self.main / "docs"])

    def test_list_terms_lists_the_workspaces_panes_in_order(self):
        """list_terms(project=名字)：终端编号和顺序就是替身里那个工作区的窗格，别的工作区的不算。"""
        terms = self.terminal.list_terms(project="OrcBoard")
        self.assertEqual([term.ref for term in terms], ["wA7:p1", "wA7:p2", "wA7:p3"])
        self.assertEqual([term.kind for term in terms], ["codex", None, None])

    def test_launch_returns_new_pane_and_passes_env_in_order(self):
        """launch：返回新开的窗格，替身记下的 `tab create` 里两个 --env 照原次序。"""
        path = os.pathsep.join(["/opt/demo/a", "/opt/demo/b"])
        info = self.terminal.launch(self.terminal.LaunchSpec(
            name="lead-x", place=self.terminal.Place(project="OrcBoard"), cwd=self.main, argv=None,
            env={"LEAD_PRIVACY": "required", "PATH": path}, title="lead"))
        self.assertEqual(info.ref, "wA7:p41")
        self.assertEqual(info.group_name, "lead")
        created = self.herdr.calls_of("tab", "create")
        self.assertEqual(len(created), 1)
        self.assertEqual(env_pairs(created[0]), [("LEAD_PRIVACY", "required"), ("PATH", path)])

    def test_start_agent_on_launched_pane_is_found_by_name(self):
        """接着 start_agent：返回的名字是新 AI 的，替身记下的 `agent start` 带 --timeout 90000。"""
        launched = self.terminal.launch(self.terminal.LaunchSpec(
            name="lead-x", place=self.terminal.Place(project="OrcBoard"), cwd=self.main, argv=None,
            env={"LEAD_PRIVACY": "required"}, title="lead"))
        info = self.terminal.start_agent(launched.ref, name="lead-x", kind="claude", argv=["--model", "m"],
                                         timeout=90)
        self.assertEqual(info.name, "lead-x")
        self.assertEqual(info.ref, launched.ref)
        self.assertEqual(info.kind, "claude")
        started = self.herdr.calls_of("agent", "start")
        self.assertEqual(len(started), 1)
        self.assertEqual(option_values(started[0], "--timeout"), ["90000"])


class LeadGuardCheckoutDefaultTest(unittest.TestCase):
    def test_lead_guard_env_args_uses_checkout_shim_without_env_override(self):
        repo_root = Path(__file__).resolve().parents[1]
        loader = importlib.machinery.SourceFileLoader("orcboard_guard_default_test", str(repo_root / "orcboard"))
        spec = importlib.util.spec_from_loader("orcboard_guard_default_test", loader)
        mod = importlib.util.module_from_spec(spec)
        loader.exec_module(mod)

        with tempfile.TemporaryDirectory(prefix="orc-guard-def-") as tmp:
            proj = Path(tmp)
            coord = proj / ".scratch" / "coord"
            coord.mkdir(parents=True)
            (coord / "dispatch.json").write_text('{"privacy": "required"}\n', encoding="utf-8")
            clean_env = {k: v for k, v in os.environ.items() if k != "ORCBOARD_ROLES_PY"}
            with mock.patch.dict(os.environ, clean_env, clear=True):
                args, err = mod.lead_guard_env_args(proj)

        self.assertIsNone(err)
        expected_shim = str(repo_root / "skills" / "lead" / "scripts" / "shim")
        self.assertIn("LEAD_PRIVACY=required", args)
        path_entry = next(v for v in args if v.startswith("PATH="))
        self.assertEqual(path_entry.split("=", 1)[1].split(os.pathsep)[0], expected_shim)


if __name__ == "__main__":
    unittest.main()
