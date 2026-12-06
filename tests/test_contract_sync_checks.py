"""接口清单比对和接口说明拷贝比对接进提交前快检和整套检查（#39）。只写验收和「要做的事」里点名的行为。

两个比对早就写好了，只是没有任何检查调用：
- 接口清单比对 `docs/contract/schemas/endpoints/_collect.py --check`：`manifest.json` 登记的接口和动作，
  和 `endpoints/`、`actions/` 目录里的 schema 是否一致；
- 接口说明拷贝比对 `tools/lead_contract_copy.py --check`：`skills/lead/contract/` 里的拷贝和 `docs/contract/` 是否一致。

这份测试定下的名字（实现照这个来）：
- 快检里两项叫 `contract_manifest`、`lead_contract_copy`，在 `tools/check_fast_runner.py` 的 `ALWAYS_CHECKS` 里；
- 跑它们的函数和现有几项一样叫 `run_<名字>(python)`：`run_contract_manifest`、`run_lead_contract_copy`，返回过没过；
- 不过时打印 `check-fast: FAIL <名字>`；
- 拷贝比对不过时，`tools/lead_contract_copy.py --check` 的输出里带 `python3 tools/lead_contract_copy.py --write`。

怎么测的：
- `ThisCheckoutTest`、`AlwaysChecksTest`、`AgentsMdTest`、`CheckShOrderTest` 直接看这个检出里的文件。
- `FastRunnerMainTest` 照工单第 5 条第 4 点：换掉 `changed_files` 和各个 `run_*`，调真的 `main()`，看谁被调到、怎么结束。
- `LeadCopyToolTest` 在临时目录造拷贝、改坏一个字节，调真的 `check()` 和 `main(["--check"])`。
- `FastCheckInCheckoutCopyTest`、`CheckShInCheckoutCopyTest` 不打桩：在临时目录建一个小仓库，里面是检出里
  `docs/contract/`、`skills/lead/contract/` 和几份检查脚本的原样副本，再加几个虚构的文件；改一处、暂存或提交，
  然后真跑 `tools/check-fast.sh`、`tools/check.sh`，只看退出码和输出。`tools/check.sh` 问 `tools/ci-plan.mjs` 的那两句
  由一个 `node` 替身回答，所以不依赖本机装没装 node。

每条用例今天都不通过，等实现。有两条的前半段今天就成立（用例说明里各自写了）：两个比对在这个检出里直接跑退出 0、
`lead_contract_copy.check()` 认得出改坏的字节；小仓库的用例开头另有一步夹具自查（没改坏时两个比对直接跑都通过）。
它们守的是「接进去以后现有分支不会立刻变红」。

不碰真的 `skills/lead/contract/`，不联网。子进程的输出一律收起来：整套检查的日志里出现「manifest.json 检查通过」
「skills/lead/contract/ 与本仓库一致」这两行，只能是 `tools/check.sh` 自己跑比对打出来的，不能是这份测试漏出去的。
"""

import contextlib
import importlib.util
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

ROOT = Path(__file__).resolve().parent.parent
# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300

COLLECT = "docs/contract/schemas/endpoints/_collect.py"
COPY_TOOL = "tools/lead_contract_copy.py"
RUNNER = "tools/check_fast_runner.py"
CHECK_SH = "tools/check.sh"
CHECK_FAST = "tools/check-fast.sh"
AGENTS = "AGENTS.md"

# 拷贝名单里的一个文件：源头和它在领队技能里的拷贝。
SOURCE_DOC = "docs/contract/lead-board.md"
COPY_DIR = "skills/lead/contract"
COPIED_DOC = f"{COPY_DIR}/{SOURCE_DOC}"

# 快检里两项的名字，和跑它们的函数。
MANIFEST_CHECK = "contract_manifest"
COPY_CHECK = "lead_contract_copy"
RUN_MANIFEST = f"run_{MANIFEST_CHECK}"
RUN_COPY = f"run_{COPY_CHECK}"
# 快检里原有的几步；前四个是 ALWAYS_CHECKS 里原有的四项。
RUN_OTHER_ALWAYS = ("run_import_scan", "run_check_copy", "run_contract_self", "run_check_ruff")
RUN_REST = ("run_check_layers", "run_tests")

# 两个比对通过时各自打印的那一行（验收：PR 上 test 任务的日志里有这两行）。
MANIFEST_OK = "manifest.json 检查通过"
COPY_OK = "skills/lead/contract/ 与本仓库一致"
# 不通过时告诉人怎么修的命令。
MANIFEST_FIX = "python3 docs/contract/schemas/endpoints/_collect.py --write"
COPY_FIX = "python3 tools/lead_contract_copy.py --write"
COPY_DIFFERS = "内容不同"
FAIL_MANIFEST = f"check-fast: FAIL {MANIFEST_CHECK}"
FAIL_COPY = f"check-fast: FAIL {COPY_CHECK}"
# 契约自检（tools/contract_check.py --self-test）通过时打印的开头：用来认「契约自检跑没跑」。
CONTRACT_SELF_OK = "contract_check 自测通过"
DOC_ONLY_NOTE = "只改了文档"

# AGENTS.md「提交前检查」那一条里的两句：现在的说法，和工单给的新说法。
ALWAYS_PHRASE = "始终要跑的快检"
OLD_DOC_ONLY_RULE = "只改了文档时快检直接通过"
NEW_DOC_ONLY_RULE = "只改了文档时只跑这两项比对"
# 那一条里怎么算提到了这两项比对：下面每组里出现一个就算。
COMPARISON_NAMES = (
    ("接口清单比对", ("接口清单", "manifest", "_collect.py")),
    ("接口说明拷贝比对", ("拷贝", "lead_contract_copy")),
)

# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")
# 整套检查和 CI 给测试进程带的变量：都不带进小仓库，小仓库里的检查按自己的改动走。
CHECK_VARS = ("LEAD_GROUP_SKIP", "PYTHONPATH", "PY_RESULTS_FILE", "GITHUB_EVENT_NAME", "EVENT", "BASE_REF", "HEAD_REF",
              "REF_NAME", "FULL", "SKIP_PYTHON_UNITTEST", "SKIP_PYTHON_TESTS")

# 小仓库里照原样拷进去的文件和目录。
COPIED_TREES = ("docs/contract", COPY_DIR)
COPIED_FILES = (CHECK_FAST, "tools/check-env.sh", CHECK_SH, RUNNER, COPY_TOOL, "tools/contract_check.py")
LEFTOVERS = shutil.ignore_patterns("__pycache__", "*.pyc")

# 小仓库里虚构的文件。
README = "README.md"
ROSTER = "config/shift-roster.json"
SCENE = "ui/acceptance/scenes/night-shift.json"
SKILL_DOC = "skills/lead/SKILL.md"
NEW_ENDPOINT = "docs/contract/schemas/endpoints/shift-roster.schema.json"


def as_json(value):
    return json.dumps(value, ensure_ascii=False, indent=2) + "\n"


FICTION_FILES = {
    README: "# demo checkout\n\nA small checkout used by the contract sync check tests.\n",
    ROSTER: as_json({"shifts": [{"name": "early", "desk": "north-gate"}, {"name": "late", "desk": "south-gate"}]}),
    SCENE: as_json({"scene": "night-shift", "steps": ["open the board", "read the first card"]}),
    SKILL_DOC: "# lead\n\n- shift notes: who holds which ticket at handover\n- badge ledger: entries per gate\n",
    "tests/__init__.py": "",
}

# 一份虚构的接口 schema：放进 endpoints/ 而不重新生成 manifest.json，接口清单比对就对不上。
NEW_ENDPOINT_SCHEMA = as_json({
    "$schema": "https://json-schema.org/draft/2020-12/schema",
    "$id": "orcboard/contract/endpoints/shift-roster.schema.json",
    "title": "/api/shift-roster",
    "description": "虚构的接口：各班次在哪个门值守。",
    "x-contract-version": 1,
    "type": "object",
    "required": ["shifts"],
    "properties": {
        "shifts": {
            "type": "array",
            "items": {
                "type": "object",
                "required": ["name", "desk"],
                "properties": {"name": {"type": "string"}, "desk": {"type": "string"}},
            },
        },
    },
})

# tools/ci-plan.mjs 的替身：tools/check.sh 只问它两句（这次改动要不要跑 Python、跑哪一组），按环境变量回答。
NODE_STUB = """#!/bin/sh
# node 的替身：读完标准输入，回答 tools/check.sh 问 tools/ci-plan.mjs 的两句。
cat >/dev/null
case "$*" in
  *"--get python.run"*) printf '%s\\n' "$PLAN_PYTHON_RUN" ;;
  *"--get python.scope"*) printf '%s\\n' "$PLAN_PYTHON_SCOPE" ;;
  *) exit 1 ;;
esac
"""

# 在子进程里载入快检脚本、调其中一个 run_*：0 是返回了 True，1 是返回了别的，3 是还没有这个函数。
CALL_RUN = """
import importlib.util
import sys

spec = importlib.util.spec_from_file_location("check_fast_runner", sys.argv[1])
runner = importlib.util.module_from_spec(spec)
spec.loader.exec_module(runner)
function = getattr(runner, sys.argv[2], None)
if not callable(function):
    sys.exit(3)
sys.exit(0 if function(sys.executable) is True else 1)
"""


def shown(res):
    return f"\n退出码 {res.returncode}\n标准输出：\n{res.stdout}标准错误：\n{res.stderr}"


def run(argv, cwd, env):
    return subprocess.run([str(part) for part in argv], cwd=str(cwd), env=env, stdin=subprocess.DEVNULL,
                          capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=TIMEOUT)


def load(path, name):
    """按路径载入一份脚本当模块用；脚本里的 ROOT 跟着它所在的目录走。"""
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def change_one_byte(path):
    """把文件里第一个小写英文字母换成另一个：只差一个字节，仍是合法的文本。"""
    data = Path(path).read_bytes()
    at = next(index for index, byte in enumerate(data) if ord("a") <= byte <= ord("z"))
    other = ord("x") if data[at] != ord("x") else ord("y")
    Path(path).write_bytes(data[:at] + bytes([other]) + data[at + 1:])
    return at


def code_lines(text):
    """(行号, 行)，整行是注释的不算。"""
    return [(number, line) for number, line in enumerate(text.splitlines(), 1) if not line.lstrip().startswith("#")]


def child_env(tmp):
    """子进程的环境：自己的 HOME 和临时文件目录，不读全局和系统的 git 设置，不带钩子、整套检查和 CI 的那几个变量。"""
    env = dict(os.environ)
    for name in GIT_HOOK_VARS + CHECK_VARS:
        env.pop(name, None)
    for name in [n for n in env if n.startswith("GIT_CONFIG")]:
        env.pop(name)
    for sub in ("home", "scratch", "bin"):
        (tmp / sub).mkdir(exist_ok=True)
    env.update({
        "HOME": str(tmp / "home"),
        "XDG_CONFIG_HOME": str(tmp / "xdg-config"),
        "TMPDIR": str(tmp / "scratch"),
        "GIT_CONFIG_NOSYSTEM": "1",
        "GIT_CONFIG_GLOBAL": os.devnull,
        "GIT_TERMINAL_PROMPT": "0",
        "PYTHON": sys.executable,
        "PYTHONDONTWRITEBYTECODE": "1",
    })
    return env


class TempDirCase(unittest.TestCase):
    """每个测试一个临时目录，跑完删掉。"""

    def setUp(self):
        self.tmp = Path(tempfile.mkdtemp(prefix="contract-sync-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.env = child_env(self.tmp)

    def copy_checkout_files(self, target):
        """把检出里的契约文件、领队技能里的拷贝和几份检查脚本原样拷到 target 下。"""
        for rel in COPIED_TREES:
            shutil.copytree(ROOT / rel, target / rel, ignore=LEFTOVERS)
        for rel in COPIED_FILES:
            (target / rel).parent.mkdir(parents=True, exist_ok=True)
            shutil.copyfile(ROOT / rel, target / rel)
        for rel in (CHECK_FAST, CHECK_SH):
            (target / rel).chmod(0o755)

    def write(self, root, rel, text):
        path = Path(root) / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


class CheckoutCopyCase(TempDirCase):
    """小仓库：检出里的契约文件、拷贝和检查脚本的原样副本，加几个虚构的文件，一个基线提交。"""

    def git(self, repo, *args):
        res = run(["git", *args], cwd=repo, env=self.env)
        if res.returncode != 0:
            raise AssertionError(f"git {' '.join(map(str, args))} 失败{shown(res)}")
        return res

    def make_repo(self, before_baseline=None):
        """before_baseline(repo) 在基线提交之前改文件：用来造一个提交进去时就已经对不上的仓库。"""
        repo = self.tmp / "repo"
        repo.mkdir()
        self.git(repo, "init", "-q", "-b", "main")
        for key, value in (("user.name", "Contract Sync Tester"),
                           ("user.email", "contract-sync-tester@example.invalid"), ("commit.gpgsign", "false")):
            self.git(repo, "config", key, value)
        self.copy_checkout_files(repo)
        for rel, text in FICTION_FILES.items():
            self.write(repo, rel, text)
        if before_baseline:
            before_baseline(repo)
        self.commit(repo, "baseline")
        return repo

    def commit(self, repo, message):
        self.git(repo, "add", "-A")
        self.git(repo, "commit", "-q", "-m", message)

    def stage(self, repo, *rels):
        self.git(repo, "add", "--", *rels)

    def restore(self, repo, *rels):
        """把这几个文件在暂存区和工作区都改回基线提交的样子。"""
        self.git(repo, "reset", "-q", "HEAD", "--", *rels)
        self.git(repo, "checkout", "--", *rels)

    def names(self, repo, *args):
        """git diff --name-only <args> 列出的文件。"""
        return self.git(repo, "diff", "--name-only", *args).stdout.split()

    def add_line(self, repo, rel, line):
        path = repo / rel
        path.write_text(path.read_text(encoding="utf-8") + line + "\n", encoding="utf-8")

    def python(self, repo, *args):
        """在小仓库里用同一个解释器跑一条命令（照提示修的时候用）。"""
        res = run([sys.executable, "-I", *args], cwd=repo, env=self.env)
        if res.returncode != 0:
            raise AssertionError(f"python3 {' '.join(map(str, args))} 失败{shown(res)}")
        return res

    def assert_in_sync(self, repo):
        """夹具自查：小仓库里两个比对直接跑都通过。"""
        for tool, ok_line in ((COLLECT, MANIFEST_OK), (COPY_TOOL, COPY_OK)):
            res = run([sys.executable, "-I", tool, "--check"], cwd=repo, env=self.env)
            self.assertEqual(res.returncode, 0, f"夹具不对：小仓库里 {tool} --check 应当通过{shown(res)}")
            self.assertIn(ok_line, res.stdout, f"夹具不对：{tool} --check 通过时应当打印「{ok_line}」{shown(res)}")


class ThisCheckoutTest(TempDirCase):
    """工单第 5 条第 1 点：在仓库里跑两个比对，退出码都是 0。"""

    def test_both_comparisons_pass_here_directly_and_through_the_fast_check(self):
        """前半段今天就通过：两个比对在这个检出里直接跑，退出 0，各打印自己通过的那一行。
        后半段等实现：快检里跑这两项的 `run_contract_manifest`、`run_lead_contract_copy` 在这个检出上返回 True，
        接进去以后这个分支不会立刻变红。"""
        for tool, ok_line in ((COLLECT, MANIFEST_OK), (COPY_TOOL, COPY_OK)):
            with self.subTest(tool=tool):
                res = run([sys.executable, "-I", ROOT / tool, "--check"], cwd=ROOT, env=self.env)
                self.assertEqual(res.returncode, 0, f"{tool} --check 在这个检出里应当通过{shown(res)}")
                self.assertIn(ok_line, res.stdout, f"{tool} --check 通过时应当打印「{ok_line}」{shown(res)}")
        for name in (RUN_MANIFEST, RUN_COPY):
            with self.subTest(run=name):
                res = run([sys.executable, "-I", "-c", CALL_RUN, ROOT / RUNNER, name], cwd=ROOT, env=self.env)
                self.assertNotEqual(res.returncode, 3, f"{RUNNER} 里还没有 {name}(python)")
                self.assertEqual(res.returncode, 0, f"{name}(python) 在这个检出上应当返回 True{shown(res)}")


class AlwaysChecksTest(unittest.TestCase):
    """工单第 5 条第 2 点：`tools/check_fast_runner.py` 的 `ALWAYS_CHECKS` 含这两项。"""

    def test_always_checks_lists_both_comparisons(self):
        runner = load(ROOT / RUNNER, "check_fast_runner_always_checks")
        for name in (MANIFEST_CHECK, COPY_CHECK):
            with self.subTest(check=name):
                self.assertIn(name, runner.ALWAYS_CHECKS, f"ALWAYS_CHECKS 里还没有 {name}")


class FastRunnerMainTest(unittest.TestCase):
    """工单第 5 条第 4 点：换掉 `changed_files` 和各个 `run_*`，调真的 `main()`。

    两个比对的桩用 create=True 装上：今天还没有这两个函数，`main()` 不会调到它们，用例因此不通过。"""

    def run_main(self, files, manifest_ok=True, copy_ok=True):
        """返回 (退出码, 被调到的 run_*, 输出)。退出码是 None 表示 main() 正常返回。"""
        runner = load(ROOT / RUNNER, "check_fast_runner_main")
        calls = []

        def stub(name, answer):
            def called(*_args, **_kwargs):
                calls.append(name)
                return answer
            return called

        output = io.StringIO()
        code = None
        with contextlib.ExitStack() as stack:
            stack.enter_context(mock.patch.object(sys, "argv", ["check_fast_runner.py"]))
            stack.enter_context(mock.patch.object(runner, "changed_files", lambda _range=None: list(files)))
            stack.enter_context(mock.patch.object(runner, RUN_MANIFEST, stub(RUN_MANIFEST, manifest_ok), create=True))
            stack.enter_context(mock.patch.object(runner, RUN_COPY, stub(RUN_COPY, copy_ok), create=True))
            for name in RUN_OTHER_ALWAYS + RUN_REST:
                stack.enter_context(mock.patch.object(runner, name, stub(name, True)))
            stack.enter_context(contextlib.redirect_stdout(output))
            stack.enter_context(contextlib.redirect_stderr(output))
            try:
                runner.main()
            except SystemExit as stop:
                code = 0 if stop.code is None else stop.code
        return code, calls, output.getvalue()

    def assert_fail_lines(self, output, manifest_ok, copy_ok):
        """不过的那一项打印 `check-fast: FAIL <名字>`，过了的那一项不打印。"""
        for ok, line in ((manifest_ok, FAIL_MANIFEST), (copy_ok, FAIL_COPY)):
            if ok:
                self.assertNotIn(line, output, f"这一项通过了，不应当打印「{line}」；输出：\n{output}")
            else:
                self.assertIn(line, output, f"这一项没通过，应当打印「{line}」；输出：\n{output}")

    def test_doc_only_change_runs_both_and_either_failure_fails_the_check(self):
        """只改了 `docs/contract/lead-board.md`：两个比对都被调到（前一项不过也不跳过后一项），有一项不过
        `main()` 就以退出码 1 结束，并打印 `check-fast: FAIL <名字>`；别的始终检查和测试照旧不跑。"""
        cases = (("两项都不过", False, False), ("只有接口清单比对不过", False, True), ("只有拷贝比对不过", True, False))
        for label, manifest_ok, copy_ok in cases:
            with self.subTest(label):
                code, calls, output = self.run_main([SOURCE_DOC], manifest_ok, copy_ok)
                self.assertEqual(sorted(calls), sorted((RUN_MANIFEST, RUN_COPY)),
                                 f"只改文档时应当只调到两个比对、各一次，实际调到 {calls}；输出：\n{output}")
                self.assertEqual(code, 1, f"比对不过，main() 应当以退出码 1 结束（None 表示正常返回）；输出：\n{output}")
                self.assert_fail_lines(output, manifest_ok, copy_ok)

    def test_doc_only_change_passes_when_both_pass_and_runs_nothing_else(self):
        """只改了文档、两个比对都通过：`main()` 正常返回；导入扫描、`check_copy`、契约自检、ruff 和测试都没跑。
        改的是不是拷贝名单里的文档都一样。"""
        cases = (("拷贝名单里的文档", [SOURCE_DOC]), ("别的两份文档", ["README.md", "docs/testing.md"]))
        for label, files in cases:
            with self.subTest(label):
                code, calls, output = self.run_main(files)
                self.assertEqual(sorted(calls), sorted((RUN_MANIFEST, RUN_COPY)),
                                 f"只改文档时应当只调到两个比对、各一次，实际调到 {calls}；输出：\n{output}")
                self.assertIsNone(code, f"两个比对都通过，main() 应当正常返回，却以退出码 {code} 结束；输出：\n{output}")
                self.assertNotIn("FAIL", output, f"两个比对都通过，输出里不应当有 FAIL：\n{output}")

    def test_other_changes_run_both_alongside_the_existing_always_checks(self):
        """改的不只是文档（加了一份接口 schema）：两个比对和原有的四项始终检查都被调到；比对不过时
        `main()` 以退出码 1 结束并打印 `check-fast: FAIL <名字>`，都通过时正常返回。"""
        cases = (("两项都不过", False, False), ("只有接口清单比对不过", False, True),
                 ("只有拷贝比对不过", True, False), ("两项都通过", True, True))
        for label, manifest_ok, copy_ok in cases:
            with self.subTest(label):
                code, calls, output = self.run_main([NEW_ENDPOINT], manifest_ok, copy_ok)
                for name in (RUN_MANIFEST, RUN_COPY) + RUN_OTHER_ALWAYS:
                    self.assertIn(name, calls, f"main() 没有调 {name}，实际调到 {calls}；输出：\n{output}")
                wanted = None if manifest_ok and copy_ok else 1
                self.assertEqual(code, wanted,
                                 f"main() 的退出码应当是 {wanted}（None 表示正常返回），实际是 {code}；输出：\n{output}")
                self.assert_fail_lines(output, manifest_ok, copy_ok)


class LeadCopyToolTest(TempDirCase):
    """工单第 5 条第 5 点和要做的事 3：拷贝对不上时，`tools/lead_contract_copy.py --check` 告诉人怎么修。"""

    def call_main(self, tool, argv):
        output = io.StringIO()
        with contextlib.redirect_stdout(output), contextlib.redirect_stderr(output):
            code = tool.main(argv)
        return code, output.getvalue()

    def test_changed_byte_is_reported_and_check_prints_how_to_sync(self):
        """前半段今天就通过：临时目录里的一份拷贝改坏一个字节，`check(root, copy_dir)` 报「内容不同」和文件名。
        后半段等实现：改了源头却没同步拷贝，`main(["--check"])` 退出 1，输出里除了「内容不同」还有一行
        `python3 tools/lead_contract_copy.py --write`；一致的时候不打印这一行。"""
        tool = load(ROOT / COPY_TOOL, "lead_contract_copy_here")
        copy_dir = self.tmp / "copy"
        shutil.copytree(ROOT / COPY_DIR, copy_dir, ignore=LEFTOVERS)
        self.assertEqual(tool.check(ROOT, copy_dir), [], "夹具不对：刚拷出来的一份应当和本仓库一致")
        for name in (SOURCE_DOC, "docs/contract/examples/questions.json"):
            with self.subTest(damaged=name):
                original = (copy_dir / name).read_bytes()
                change_one_byte(copy_dir / name)
                problems = tool.check(ROOT, copy_dir)
                self.assertTrue(any(COPY_DIFFERS in line and name in line for line in problems),
                                f"拷贝里的 {name} 改坏了一个字节，check() 应当报「{COPY_DIFFERS}」和文件名，实际：{problems}")
                (copy_dir / name).write_bytes(original)
        self.assertEqual(tool.check(ROOT, copy_dir), [], "夹具不对：改回去以后应当重新一致")

        # main() 不收参数、只看脚本自己所在的检出：把脚本连同契约文件和拷贝一起放进临时目录，在那里跑真的 main()。
        root = self.tmp / "root"
        self.copy_checkout_files(root)
        tool = load(root / COPY_TOOL, "lead_contract_copy_in_temp_root")
        code, output = self.call_main(tool, ["--check"])
        self.assertEqual(code, 0, f"夹具不对：临时目录里的拷贝还没改，--check 应当通过；输出：\n{output}")
        self.assertIn(COPY_OK, output, f"一致时应当打印「{COPY_OK}」；输出：\n{output}")
        self.assertNotIn("--write", output, f"一致时不应当提示 --write；输出：\n{output}")

        change_one_byte(root / SOURCE_DOC)  # 改了源头，没同步拷贝
        code, output = self.call_main(tool, ["--check"])
        self.assertEqual(code, 1, f"源头改了一个字节、拷贝没同步，--check 应当退出 1；输出：\n{output}")
        self.assertTrue(any(COPY_DIFFERS in line and SOURCE_DOC in line for line in output.splitlines()),
                        f"应当报「{COPY_DIFFERS}」和 {SOURCE_DOC}；输出：\n{output}")
        self.assertTrue(any(COPY_FIX in line for line in output.splitlines()),
                        f"--check 不通过时应当多打印一行，告诉人运行 `{COPY_FIX}` 同步；输出：\n{output}")


class FastCheckInCheckoutCopyTest(CheckoutCopyCase):
    """验收第 2、3、4 条：在小仓库里真跑 `tools/check-fast.sh`（真的 `check_fast_runner.py`、真的两个比对）。"""

    def check_fast(self, repo):
        """按钩子的方式直接执行 tools/check-fast.sh，返回结果和合在一起的输出。"""
        res = run([repo / CHECK_FAST], cwd=repo, env=self.env)
        return res, res.stdout + res.stderr

    def test_code_change_shows_both_comparisons_ran_and_passes(self):
        """验收第 2 条：暂存一处不是文档的改动，快检通过，输出里能看到两项比对跑过，没有 FAIL。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        self.write(repo, ROSTER, as_json({"shifts": [{"name": "early", "desk": "north-gate"},
                                                     {"name": "late", "desk": "south-gate"},
                                                     {"name": "night", "desk": "east-gate"}]}))
        self.stage(repo, ROSTER)
        self.assertEqual(self.names(repo, "--cached"), [ROSTER])
        res, output = self.check_fast(repo)
        self.assertEqual(res.returncode, 0, f"两处都一致，快检应当通过{shown(res)}")
        self.assertIn(CONTRACT_SELF_OK, output, f"夹具不对：不是只改文档时，契约自检应当照常跑{shown(res)}")
        self.assertIn(MANIFEST_OK, output, f"输出里看不到接口清单比对跑过（「{MANIFEST_OK}」）{shown(res)}")
        self.assertIn(COPY_OK, output, f"输出里看不到接口说明拷贝比对跑过（「{COPY_OK}」）{shown(res)}")
        self.assertNotIn("FAIL", output, f"快检通过时输出里不应当有 FAIL{shown(res)}")

    def test_edited_copy_fails_naming_the_check_and_how_to_sync(self):
        """验收第 3 条：把领队技能里那份 `lead-board.md` 改掉一个字（不暂存），快检失败，打印
        `FAIL lead_contract_copy` 和 `--write` 提示；改回后通过。改的只有一个 `.md`，走的也是「只改了文档」那条路。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        change_one_byte(repo / COPIED_DOC)
        self.assertEqual(self.names(repo, "HEAD"), [COPIED_DOC])
        res, output = self.check_fast(repo)
        self.assertNotEqual(res.returncode, 0, f"拷贝被改了一个字，快检应当失败{shown(res)}")
        self.assertIn(FAIL_COPY, output, f"应当打印「{FAIL_COPY}」{shown(res)}")
        self.assertIn(COPY_FIX, output, f"应当提示运行 `{COPY_FIX}`{shown(res)}")
        self.assertNotIn(FAIL_MANIFEST, output, f"接口清单没动，不应当打印「{FAIL_MANIFEST}」{shown(res)}")

        self.restore(repo, COPIED_DOC)
        res, output = self.check_fast(repo)
        self.assertEqual(res.returncode, 0, f"改回以后快检应当通过{shown(res)}")
        self.assertNotIn("FAIL", output, f"改回以后输出里不应当有 FAIL{shown(res)}")

    def test_doc_only_source_change_without_syncing_the_copy_fails(self):
        """验收第 4 条：只改 `docs/contract/lead-board.md` 一个字、不同步拷贝，暂存后快检失败，打印
        `FAIL lead_contract_copy` 和 `--write` 提示，不再因为「只改了文档」直接通过；改回后通过。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        change_one_byte(repo / SOURCE_DOC)
        self.stage(repo, SOURCE_DOC)
        self.assertEqual(self.names(repo, "--cached"), [SOURCE_DOC], "夹具不对：暂存的应当只有这一个 .md")
        res, output = self.check_fast(repo)
        self.assertNotEqual(res.returncode, 0,
                            f"只改了 {SOURCE_DOC}、没同步拷贝，快检应当失败，不能因为「{DOC_ONLY_NOTE}」直接通过{shown(res)}")
        self.assertIn(FAIL_COPY, output, f"应当打印「{FAIL_COPY}」{shown(res)}")
        self.assertIn(COPY_FIX, output, f"应当提示运行 `{COPY_FIX}`{shown(res)}")

        self.restore(repo, SOURCE_DOC)
        res, output = self.check_fast(repo)
        self.assertEqual(res.returncode, 0, f"改回以后快检应当通过{shown(res)}")
        self.assertNotIn("FAIL", output, f"改回以后输出里不应当有 FAIL{shown(res)}")

    def test_doc_only_change_elsewhere_runs_just_the_two_comparisons(self):
        """要做的事 1：只改了一份和契约无关的文档，快检通过；两项比对照样跑过，契约自检和测试仍然跳过。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        self.add_line(repo, README, "<!-- 复核过 -->")
        self.stage(repo, README)
        self.assertEqual(self.names(repo, "--cached"), [README])
        res, output = self.check_fast(repo)
        self.assertEqual(res.returncode, 0, f"两处都一致，只改文档的快检应当通过{shown(res)}")
        self.assertIn(MANIFEST_OK, output, f"只改文档时也要跑接口清单比对（「{MANIFEST_OK}」）{shown(res)}")
        self.assertIn(COPY_OK, output, f"只改文档时也要跑接口说明拷贝比对（「{COPY_OK}」）{shown(res)}")
        self.assertNotIn(CONTRACT_SELF_OK, output, f"只改文档时契约自检仍然跳过{shown(res)}")
        self.assertNotIn("FAIL", output, f"快检通过时输出里不应当有 FAIL{shown(res)}")

    def test_new_endpoint_schema_fails_until_manifest_and_copy_are_regenerated(self):
        """要解决的问题里的第一种情况：加了一份接口 schema 却没重新生成 manifest，快检失败，打印
        `FAIL contract_manifest` 和 `_collect.py --write` 提示。照提示重新生成以后，拷贝里的 manifest 跟着对不上，
        快检改报 `FAIL lead_contract_copy` 和它的 `--write` 提示；再照提示同步，快检通过。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        self.write(repo, NEW_ENDPOINT, NEW_ENDPOINT_SCHEMA)
        self.stage(repo, NEW_ENDPOINT)
        res, output = self.check_fast(repo)
        self.assertNotEqual(res.returncode, 0, f"加了接口 schema、没重新生成 manifest，快检应当失败{shown(res)}")
        self.assertIn(FAIL_MANIFEST, output, f"应当打印「{FAIL_MANIFEST}」{shown(res)}")
        self.assertIn(MANIFEST_FIX, output, f"应当提示运行 `{MANIFEST_FIX}`{shown(res)}")
        self.assertNotIn(FAIL_COPY, output, f"manifest 还没重新生成，拷贝仍然一致，不应当打印「{FAIL_COPY}」{shown(res)}")

        self.python(repo, COLLECT, "--write")
        self.git(repo, "add", "-A")
        res, output = self.check_fast(repo)
        self.assertNotEqual(res.returncode, 0, f"manifest 重新生成了、拷贝没同步，快检应当失败{shown(res)}")
        self.assertIn(FAIL_COPY, output, f"应当打印「{FAIL_COPY}」{shown(res)}")
        self.assertIn(COPY_FIX, output, f"应当提示运行 `{COPY_FIX}`{shown(res)}")
        self.assertNotIn(FAIL_MANIFEST, output, f"manifest 已经重新生成，不应当再打印「{FAIL_MANIFEST}」{shown(res)}")

        self.python(repo, COPY_TOOL, "--write")
        self.git(repo, "add", "-A")
        res, output = self.check_fast(repo)
        self.assertEqual(res.returncode, 0, f"照两条提示修完以后快检应当通过{shown(res)}")
        self.assertNotIn("FAIL", output, f"修完以后输出里不应当有 FAIL{shown(res)}")


class CheckShOrderTest(unittest.TestCase):
    """工单第 5 条第 3 点：`tools/check.sh` 里，两个比对的调用都出现在第一个 `exit 0` 之前。"""

    def test_both_comparisons_are_called_before_the_first_exit_0(self):
        lines = code_lines((ROOT / CHECK_SH).read_text(encoding="utf-8"))
        first_exit = next((number for number, line in lines if re.search(r"\bexit 0\b", line)), None)
        self.assertIsNotNone(first_exit, f"夹具不对：{CHECK_SH} 里没找到 exit 0")
        for label, tool in (("接口清单比对", "_collect.py"), ("接口说明拷贝比对", "lead_contract_copy.py")):
            with self.subTest(label):
                calls = [number for number, line in lines if tool in line and "--check" in line]
                self.assertTrue(calls, f"{CHECK_SH} 里还没有调用 {tool} --check 的一行（{label}）")
                self.assertLess(calls[0], first_exit,
                                f"{label}（第 {calls[0]} 行）要在第一个 exit 0（第 {first_exit} 行）之前，"
                                "这样只改验收场景、只改领队技能的合并请求也跑得到")


class CheckShInCheckoutCopyTest(CheckoutCopyCase):
    """要做的事 2 和验收第 5 条：在小仓库里按合并请求的方式真跑 `tools/check.sh`，走它的两个提前结束的出口。

    只改 `ui/acceptance/` 的合并请求在第一个出口结束，只改领队技能的在第二个出口结束；两个比对都要在这之前跑过。"""

    ACCEPTANCE_EXIT = "check.sh: PR only modified ui/acceptance/, path checks passed."
    LEAD_EXIT = "check.sh: 只改了领队技能，只跑领队测试和 check_copy。"

    def setUp(self):
        super().setUp()
        node = self.tmp / "bin" / "node"
        node.write_text(NODE_STUB, encoding="utf-8")
        node.chmod(0o755)
        self.env["PATH"] = f"{self.tmp / 'bin'}{os.pathsep}{self.env.get('PATH', '')}"

    def check_sh(self, repo, python_run, scope):
        """按合并请求的方式执行 tools/check.sh；python_run、scope 是计划（node 替身）对这次改动的回答。"""
        env = dict(self.env, EVENT="pull_request", GITHUB_EVENT_NAME="pull_request",
                   PLAN_PYTHON_RUN=python_run, PLAN_PYTHON_SCOPE=scope)
        res = run([repo / CHECK_SH], cwd=repo, env=env)
        return res, res.stdout + res.stderr

    def acceptance_only_pr(self, repo):
        self.write(repo, SCENE, as_json({"scene": "night-shift",
                                         "steps": ["open the board", "read the first card", "close the card"]}))
        self.commit(repo, "acceptance scene")
        self.assertEqual(self.names(repo, "HEAD~1", "HEAD"), [SCENE])

    def test_acceptance_only_pr_runs_both_comparisons(self):
        """只改验收场景的合并请求：两个比对都跑过、都通过，然后才在第一个出口结束。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        self.acceptance_only_pr(repo)
        res, output = self.check_sh(repo, python_run="false", scope="all")
        self.assertEqual(res.returncode, 0, f"两处都一致，整套检查应当通过{shown(res)}")
        self.assertIn(self.ACCEPTANCE_EXIT, output, f"夹具不对：应当走「只改 ui/acceptance/」的出口{shown(res)}")
        self.assertIn(MANIFEST_OK, output, f"日志里应当有「{MANIFEST_OK}」{shown(res)}")
        self.assertIn(COPY_OK, output, f"日志里应当有「{COPY_OK}」{shown(res)}")

    def test_acceptance_only_pr_fails_when_the_manifest_is_stale(self):
        """仓库里已经有一份没登记进 manifest 的接口 schema：只改验收场景的合并请求也要变红，并带着怎么修的提示。"""
        repo = self.make_repo(before_baseline=lambda root: self.write(root, NEW_ENDPOINT, NEW_ENDPOINT_SCHEMA))
        self.acceptance_only_pr(repo)
        res, output = self.check_sh(repo, python_run="false", scope="all")
        self.assertNotEqual(res.returncode, 0, f"manifest 和目录对不上，整套检查应当失败{shown(res)}")
        self.assertIn(MANIFEST_FIX, output, f"应当提示运行 `{MANIFEST_FIX}`{shown(res)}")

    def test_lead_only_pr_runs_both_comparisons(self):
        """只改领队技能的合并请求：两个比对都跑过、都通过，然后才在第二个出口结束。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        self.add_line(repo, SKILL_DOC, "- gate log: who opened which gate")
        self.commit(repo, "lead skill note")
        self.assertEqual(self.names(repo, "HEAD~1", "HEAD"), [SKILL_DOC])
        res, output = self.check_sh(repo, python_run="true", scope="lead")
        self.assertEqual(res.returncode, 0, f"两处都一致，整套检查应当通过{shown(res)}")
        self.assertIn(self.LEAD_EXIT, output, f"夹具不对：应当走「只改了领队技能」的出口{shown(res)}")
        self.assertIn(MANIFEST_OK, output, f"日志里应当有「{MANIFEST_OK}」{shown(res)}")
        self.assertIn(COPY_OK, output, f"日志里应当有「{COPY_OK}」{shown(res)}")

    def test_lead_only_pr_that_edits_the_copy_fails_with_how_to_sync(self):
        """合并请求只把领队技能里那份 `lead-board.md` 改了一个字：整套检查变红，报「内容不同」和 `--write` 提示。"""
        repo = self.make_repo()
        self.assert_in_sync(repo)
        change_one_byte(repo / COPIED_DOC)
        self.commit(repo, "edit the copied doc")
        self.assertEqual(self.names(repo, "HEAD~1", "HEAD"), [COPIED_DOC])
        res, output = self.check_sh(repo, python_run="true", scope="lead")
        self.assertNotEqual(res.returncode, 0, f"拷贝和源头对不上，整套检查应当失败{shown(res)}")
        self.assertIn(COPY_DIFFERS, output, f"应当报「{COPY_DIFFERS}」{shown(res)}")
        self.assertIn(COPY_FIX, output, f"应当提示运行 `{COPY_FIX}`{shown(res)}")

    # 虚构的一份「扫全仓 .md」的测试：跑到了就打印这一行。
    RULES_RAN = "fictional lead rules test ran"
    RULES_TEST = ("import unittest\n\n\nclass RulesTest(unittest.TestCase):\n"
                  f"    def test_rules(self):\n        print({RULES_RAN!r}, flush=True)\n")

    def lead_doc_pr(self, node_script):
        """带 tests/lead/test_lead_test_rules.py 的小仓库，改一份领队文档，按 CI test 任务的方式（整组不收）跑 check.sh。"""
        def add_lead_tests(root):
            self.write(root, "tests/lead/__init__.py", "")
            self.write(root, "tests/lead/test_lead_test_rules.py", self.RULES_TEST)

        repo = self.make_repo(before_baseline=add_lead_tests)
        self.add_line(repo, SKILL_DOC, "- gate log: who opened which gate")
        self.commit(repo, "lead skill note")
        (self.tmp / "bin" / "node").write_text(node_script, encoding="utf-8")
        self.env["LEAD_GROUP_SKIP"] = "1"
        res, output = self.check_sh(repo, python_run="true", scope="lead")
        self.assertEqual(res.returncode, 0, f"整套检查应当通过{shown(res)}")
        self.assertIn(self.LEAD_EXIT, output, f"夹具不对：应当走「只改了领队技能」的出口{shown(res)}")
        return res, output

    def lead_slow_stub(self, answer):
        """在 NODE_STUB 之上多回答一句 `--get python.leadSlow`。"""
        asked = '  *"--get python.run"*)'
        return NODE_STUB.replace(asked, f"""  *"--get python.leadSlow"*) printf '%s\\n' {answer} ;;\n{asked}""")

    def test_rules_test_runs_when_the_plan_skips_the_lead_group(self):
        """计划说 leadSlow 为 false：整组不收时，test 任务仍跑 test_lead_test_rules。"""
        res, output = self.lead_doc_pr(self.lead_slow_stub("false"))
        self.assertIn(self.RULES_RAN, output, f"应当跑了 test_lead_test_rules{shown(res)}")

    def test_rules_test_is_left_to_lead_slow_when_the_plan_runs_it(self):
        """计划说 leadSlow 为 true：整组由 lead-slow 跑，这里不重复。"""
        res, output = self.lead_doc_pr(self.lead_slow_stub("true"))
        self.assertNotIn(self.RULES_RAN, output, f"不应当在这里跑 test_lead_test_rules{shown(res)}")

    def test_a_plan_without_lead_slow_falls_back_to_true(self):
        """计划脚本不认 `--get python.leadSlow`（退出 1）：按 true 处理，检查照常通过。"""
        res, output = self.lead_doc_pr(NODE_STUB)
        self.assertNotIn(self.RULES_RAN, output, f"回退为 true 时不应当在这里跑{shown(res)}")


class AgentsMdTest(unittest.TestCase):
    """要做的事 4：`AGENTS.md`「提交前检查」那一条跟着改。"""

    def test_pre_commit_rule_names_both_comparisons_and_the_doc_only_case(self):
        """始终要跑的快检里补上这两项比对；「只改了文档时快检直接通过」改成「只改了文档时只跑这两项比对」。"""
        text = (ROOT / AGENTS).read_text(encoding="utf-8")
        rules = [line for line in text.splitlines() if ALWAYS_PHRASE in line]
        self.assertEqual(len(rules), 1, f"夹具不对：{AGENTS} 里说「{ALWAYS_PHRASE}」的应当恰好一条")
        rule = rules[0]
        self.assertFalse(OLD_DOC_ONLY_RULE in text, f"{AGENTS} 里还写着「{OLD_DOC_ONLY_RULE}」：只改文档时现在要跑两项比对")
        self.assertIn(NEW_DOC_ONLY_RULE, rule, f"那一条里应当写「{NEW_DOC_ONLY_RULE}」")
        before = rule.split(NEW_DOC_ONLY_RULE, 1)[0]
        for label, words in COMPARISON_NAMES:
            with self.subTest(label):
                self.assertTrue(any(word in before for word in words),
                                f"「{NEW_DOC_ONLY_RULE}」之前要先说清是哪两项：没提到{label}（{'、'.join(words)} 之一）")


# ═══ 领队监控的两个动作和 lead.health.monitor 的约定（#250） ═══════════════════

LEAD_MONITOR_ACTIONS = {
    "/api/lead-inspect": "actions/lead-inspect.schema.json",
    "/api/lead-monitor": "actions/lead-monitor.schema.json",
}
SCHEMAS = ROOT / "docs" / "contract" / "schemas"
COPIED_MANIFEST = ROOT / COPY_DIR / "docs" / "contract" / "schemas" / "manifest.json"


def body_validator(schema_file):
    from tools import contract_check

    return contract_check.Validator({"$ref": f"{schema_file}#/$defs/body"}, base_dir=SCHEMAS / "actions")


def errors_of(validator, value):
    return [p for p in validator.validate(value) if p[0] == "error"]


class LeadMonitorContractTest(unittest.TestCase):
    """`/api/lead-inspect`、`/api/lead-monitor` 登进 manifest（连同领队技能里的拷贝），schema 标着 `x-ui: pending`
    （#251 页面动作就位前 `ui/scripts/check-registry.mjs` 放行）、拦跨站；入参按 `$defs.body` 校验。
    `board/lead.json` 的 `lead.health` 多一块可有可无的 `monitor`。"""

    def test_both_actions_are_registered_pending_and_cross_site_guarded(self):
        for where, path in (("docs/contract", SCHEMAS / "manifest.json"), (COPY_DIR, COPIED_MANIFEST)):
            actions = json.loads(path.read_text(encoding="utf-8")).get("actions") or {}
            for api, schema in LEAD_MONITOR_ACTIONS.items():
                with self.subTest(manifest=where, api=api):
                    self.assertEqual(actions.get(api), schema, f"{where} 的 manifest.json 里没登记 {api}")
        for api, schema in LEAD_MONITOR_ACTIONS.items():
            with self.subTest(schema=schema):
                path = SCHEMAS / schema
                self.assertTrue(path.is_file(), f"{schema} 还没有")
                doc = json.loads(path.read_text(encoding="utf-8"))
                self.assertEqual(doc.get("title"), api)
                self.assertEqual(doc.get("x-ui"), "pending", "页面动作（#251）就位前要标 x-ui: pending")
                self.assertIs(doc.get("x-cross-site-guarded"), True, "这两个动作要拦跨站")
                self.assertIn("body", doc.get("$defs") or {}, "入参要写在 $defs.body")

    def test_request_bodies_follow_the_schema(self):
        for schema_file in ("lead-inspect.schema.json", "lead-monitor.schema.json"):
            self.assertTrue((SCHEMAS / "actions" / schema_file).is_file(), f"{schema_file} 还没有")
        cases = (
            ("lead-inspect.schema.json", {"project": "w1"}, True),
            ("lead-inspect.schema.json", {}, False),
            ("lead-inspect.schema.json", {"project": 5}, False),
            ("lead-monitor.schema.json", {"project": "w1", "action": "pause", "pause_merge": True}, True),
            ("lead-monitor.schema.json", {"project": "w1", "action": "pause"}, True),
            ("lead-monitor.schema.json", {"project": "w1", "action": "resume"}, True),
            ("lead-monitor.schema.json", {"project": "w1", "action": "ignore", "reason_key": "stale_pr"}, True),
            ("lead-monitor.schema.json", {"project": "w1", "action": "handover"}, True),
            ("lead-monitor.schema.json", {"project": "w1", "action": "explode"}, False),
            ("lead-monitor.schema.json", {"project": "w1"}, False),
            ("lead-monitor.schema.json", {"action": "pause"}, False),
            ("lead-monitor.schema.json", {"project": "w1", "action": "pause", "pause_merge": "yes"}, False),
            ("lead-monitor.schema.json", {"project": "w1", "action": "ignore", "reason_key": 5}, False),
        )
        for schema_file, body, valid in cases:
            with self.subTest(schema=schema_file, body=body):
                problems = errors_of(body_validator(schema_file), body)
                if valid:
                    self.assertEqual(problems, [], f"合法的入参被拒了：{body}")
                else:
                    self.assertTrue(problems, f"不合法的入参放过去了：{body}")

    def test_lead_health_monitor_is_optional_and_strict(self):
        from tools import contract_check

        validator = contract_check.Validator(
            {"$ref": "lead.json#/$defs/lead/properties/health"}, base_dir=SCHEMAS / "board", strict=True)
        old = {
            "seat": {"state": "ok"}, "handoff": {"age_seconds": 120, "behind": None, "error": None},
            "relays": {"stopped": 0, "issues": [], "woken": []}, "relay_stops": {"stopped": [], "held": []},
            "watchdog": {"state": "running"}, "questions": {"state": "current", "older_than_chat": False},
            "requests": None, "context_used": None, "problems": [], "notice": None,
        }
        monitor = {
            "level": "amber",
            "reasons": [{"key": "issue_expansion", "level": "amber", "message": "工单数量超过计划 2 个的 50% 以上（当前 4 个）"},
                        {"key": "stale_pr", "level": "amber", "message": "有 1 个开放 PR 超过 90 分钟无进度推进"}],
            "dispatch_paused": True, "merge_paused": False, "inspect_status": "idle",
            "checked_at": "2025-06-15T15:06:40Z",
        }
        self.assertEqual(errors_of(validator, old), [], "没有 monitor 的旧健康块要照样合约定")
        self.assertEqual(errors_of(validator, dict(old, monitor=monitor)), [], "带 monitor 的健康块不合约定")
        for label, bad in (
            ("等级不认得", dict(monitor, level="purple")),
            ("巡检状态不认得", dict(monitor, inspect_status="sleeping")),
            ("暂停不是布尔", dict(monitor, dispatch_paused="yes")),
            ("缺 checked_at", {k: v for k, v in monitor.items() if k != "checked_at"}),
        ):
            with self.subTest(label):
                self.assertTrue(errors_of(validator, dict(old, monitor=bad)), f"{label} 的 monitor 放过去了")


# #284 给 `lead.health.monitor` 锁定的四个巡检字段（可有可无，原来六个必填不变）。
INSPECT_FIELDS = {
    "last_inspect_at": {"type": ["string", "null"], "format": "date-time"},
    "inspect_summary": {"type": ["string", "null"]},
    "inspect_reasons": {"type": "array", "items": {"type": "string"}},
    "draft_nudge": {"type": ["string", "null"]},
}
MONITOR_REQUIRED = ["level", "reasons", "dispatch_paused", "merge_paused", "inspect_status", "checked_at"]
BOARD_LEAD_EXAMPLES = ROOT / "docs" / "contract" / "examples" / "board-lead.json"


def _type_set(value):
    return sorted(value) if isinstance(value, list) else [value]


class LeadMonitorInspectFieldsTest(unittest.TestCase):
    """#284：`board/lead.json` 的 `monitor` 多四个可选字段，类型照工单锁定；`examples/board-lead.json` 有带这四个字段的例子，
    每个合格例子都合约定。"""

    def monitor_schema(self):
        doc = json.loads((SCHEMAS / "board" / "lead.json").read_text(encoding="utf-8"))
        return doc["$defs"]["lead"]["properties"]["health"]["properties"]["monitor"]

    @staticmethod
    def monitor_validator():
        from tools import contract_check

        return contract_check.Validator(
            {"$ref": "lead.json#/$defs/lead/properties/health/properties/monitor"},
            base_dir=SCHEMAS / "board", strict=True)

    def test_the_four_fields_are_locked_and_optional(self):
        monitor = self.monitor_schema()
        props = monitor.get("properties") or {}
        for name, expected in INSPECT_FIELDS.items():
            with self.subTest(field=name):
                self.assertIn(name, props, f"monitor 里还没有 {name}")
                got = props[name]
                self.assertEqual(_type_set(got.get("type")), _type_set(expected["type"]), f"{name} 的类型不对")
                self.assertEqual(got.get("format"), expected.get("format"), f"{name} 的 format 不对")
                self.assertEqual(got.get("items"), expected.get("items"), f"{name} 的元素类型不对")
        self.assertEqual(sorted(monitor.get("required") or []), sorted(MONITOR_REQUIRED), "monitor 的必填字段变了")
        self.assertIs(monitor.get("additionalProperties"), False, "monitor 要保持不收没登记的字段")

    def test_monitor_values_with_and_without_inspection_fields(self):
        validator = self.monitor_validator()
        base = {
            "level": "red",
            "reasons": [{"key": "direction_drift", "level": "red", "message": "巡检判出方向偏离"}],
            "dispatch_paused": False, "merge_paused": False, "inspect_status": "done",
            "checked_at": "2025-06-15T15:08:00Z",
        }
        full = dict(base, last_inspect_at="2025-06-15T15:07:10Z",
                    inspect_summary="方向偏离：最近三张单都在改导出模板",
                    inspect_reasons=["第 41、42、43 号单都只改了导出模板", "借还登记那条需求两天没有新单"],
                    draft_nudge="先停下导出相关的单，回到借还登记需求")
        empty = dict(base, last_inspect_at=None, inspect_summary=None, inspect_reasons=[], draft_nudge=None)
        for label, value in (("不带四个字段", base), ("四个字段都有值", full), ("四个字段都空着", empty)):
            with self.subTest(label):
                self.assertEqual(errors_of(validator, value), [], f"{label} 的 monitor 不合约定")
        for label, bad in (
            ("依据不是列表", dict(full, inspect_reasons="第 41 号单只改了导出模板")),
            ("依据里有数字", dict(full, inspect_reasons=[41])),
            ("完成时刻不是时间", dict(full, last_inspect_at="昨天下午")),
            ("结论不是字符串", dict(full, inspect_summary=["方向偏离"])),
            ("草稿不是字符串", dict(full, draft_nudge=5)),
            ("没登记的字段", dict(full, inspect_verdict="red")),
        ):
            with self.subTest(label):
                self.assertTrue(errors_of(validator, bad), f"{label} 的 monitor 放过去了")

    def test_board_lead_examples_show_the_fields_and_stay_valid(self):
        from tools import contract_check

        examples = json.loads(BOARD_LEAD_EXAMPLES.read_text(encoding="utf-8"))
        validator = contract_check.Validator(
            json.loads((SCHEMAS / "board" / "lead.json").read_text(encoding="utf-8")),
            base_dir=SCHEMAS / "board", schema_path=SCHEMAS / "board" / "lead.json", strict=True)
        monitors = []
        for index, case in enumerate(examples.get("valid") or ()):
            with self.subTest(valid=index):
                self.assertEqual(errors_of_ref(validator, case["value"], case.get("ref")), [],
                                 f"examples/board-lead.json 的 valid[{index}] 不合约定")
            health = (case.get("value") or {}).get("health")
            if isinstance(health, dict) and isinstance(health.get("monitor"), dict):
                monitors.append(health["monitor"])
        shown = [m for m in monitors
                 if isinstance(m.get("last_inspect_at"), str) and isinstance(m.get("inspect_summary"), str)
                 and isinstance(m.get("draft_nudge"), str) and m.get("inspect_reasons")]
        self.assertTrue(shown, "examples/board-lead.json 里没有带 last_inspect_at、inspect_summary、inspect_reasons、"
                               "draft_nudge 的 monitor 例子")


def errors_of_ref(validator, value, ref):
    return [p for p in validator.validate(value, ref) if p[0] == "error"]


if __name__ == "__main__":
    unittest.main()
