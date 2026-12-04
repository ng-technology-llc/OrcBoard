"""orc/base/github.py：底座的 GitHub 口子，全产品唯一起 gh 的函数（#68）。

世界里的仓库名、作者名、正文都是现编的。「真 gh 的标准错误」那几段是单子「真实数据的样子」里抄下的原样。

三种 gh：
- 假 GitHub（tests/support/fake_github.py）：有单、合并请求、运行和额度的一个世界；
- 一次性 gh 小脚本：假 GitHub 做不出来的样子（记下自己被调用、存下看到的环境、打出指定的输出、睡过超时）；
- 外壳的拷贝：仓库里 skills/lead/scripts/shim/gh 拷到临时目录，多一行往文件里追加记号。
三种都放在系统临时目录下：测试守卫只放过临时目录里的 gh。
"""

import ast
import contextlib
import errno
import importlib
import inspect
import io
import json
import logging
import os
import re
import shlex
import shutil
import sys
import tempfile
import threading
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import readonly
from tests.support import fake_github as fg
from tests.support import run

REPO = Path(__file__).resolve().parent.parent
SHIM = REPO / "skills" / "lead" / "scripts" / "shim" / "gh"

HEAD = "1111111111111111111111111111111111111111"
OTHER = "2222222222222222222222222222222222222222"

# 测试自己的钟的起点：2026-12-01T08:00:00Z。
T0 = 1796112000.0

VIEW_7 = ["issue", "view", "7", "--json", "title"]
COMMENT_7 = ["issue", "comment", "7", "--body"]
MISSING_ISSUE = ["api", "repos/{owner}/{repo}/issues/999"]

# 解释器自己往环境里添的名字，不是底座加的：Linux 上 C 语言环境会被换成 UTF-8（LC_CTYPE），macOS 给每个进程
# 添 __CF_USER_TEXT_ENCODING。
INTERPRETER_ADDS = {"LC_CTYPE", "__CF_USER_TEXT_ENCODING"}

# 真 gh 的标准错误 → error_kind 该给的种类。
REAL_STDERR = [
    ("GraphQL: Could not resolve to an issue or pull request with the number of 999999. (repository.issue)",
     "not_found"),
    ("gh: Not Found (HTTP 404)", "not_found"),
    ("gh: Bad credentials (HTTP 401)", "auth"),
    ("gh: HTTP 304", "not_modified"),
    ("API rate limit exceeded for user ID 1.", "rate_limited"),
    ("something else", "failed"),
]


def load_github():
    """被测模块；还没有时给 None，由各条用例自己判失败，不让整个文件收不起来。"""
    try:
        return importlib.import_module("orc.base.github")
    except ModuleNotFoundError as error:
        if error.name not in ("orc", "orc.base", "orc.base.github"):
            raise
        return None


def lines(path):
    """文件里的各行；文件还没有就是空的。"""
    path = Path(path)
    if not path.exists():
        return []
    return path.read_text(encoding="utf-8").splitlines()


def rate_limit(edit=None):
    """`gh api rate_limit` 的输出。`edit` 拿到 `resources` 那一层，可以改键、删键。"""
    resources = {
        "core": {"limit": 5000, "used": 10, "remaining": 4990, "reset": int(T0) + 900, "resource": "core"},
        "graphql": {"limit": 5000, "used": 5000, "remaining": 0, "reset": int(T0) + 120, "resource": "graphql"},
        "search": {"limit": 30, "used": 0, "remaining": 30, "reset": int(T0) + 60, "resource": "search"},
    }
    if edit is not None:
        edit(resources)
    body = {"resources": resources}
    if "core" in resources:
        body["rate"] = resources["core"]
    return json.dumps(body, separators=(",", ":"))


class FakeClock:
    """测试自己的钟：`sleep(s)` 把它往前拨 s 并记下 s，`clock()` 给当前值。和假 GitHub 的钟无关。"""

    def __init__(self, start=T0):
        self.now = start
        self.slept = []

    def clock(self):
        return self.now

    def sleep(self, seconds):
        self.slept.append(seconds)
        self.now += seconds


class ModuleCase(unittest.TestCase):
    def setUp(self):
        self.github = load_github()
        if self.github is None:
            self.fail("orc/base/github.py 还没有：底座的 GitHub 口子没做")


class GithubCase(ModuleCase):
    """假 GitHub 的世界：单 7（两条留言）、单 8、合并请求 5 和 6、运行 11（一个任务失败）和 12。"""

    def setUp(self):
        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-github-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.state = fg.new_world(self.tmp / "world" / "state.json")
        self.fake_dir = fg.install_fake_gh(self.state)
        fg.add_issue(self.state, 7, title="Seven", body="seven body", labels=("bug",),
                     created_at="2026-11-01T00:00:07Z")
        fg.add_comment(self.state, 7, author="alice-demo", body="note 1", created_at="2026-11-02T00:00:01Z")
        fg.add_comment(self.state, 7, author="bob-demo", body="note 2", created_at="2026-11-02T00:00:02Z")
        fg.add_issue(self.state, 8, title="Eight", body="eight body", created_at="2026-11-01T00:00:08Z")
        fg.add_pr(self.state, 5, title="Fix seven", head_ref="issue-7", head_sha=HEAD, body="Closes #7",
                  checks=[("test", "completed", "success")], closes=[7], files=["a.py", "docs/b.md"])
        fg.add_pr(self.state, 6, title="Tidy eight", head_ref="issue-8", head_sha=OTHER, body="Closes #8",
                  checks=[("test", "completed", "success")], closes=[8], files=["c.py"])
        fg.add_run(self.state, 11, name="CI", head_sha=HEAD, branch="issue-7", event="pull_request",
                   conclusion="failure", jobs=[("test", "success"), ("drive", "failure")],
                   log_failed="drive\tstep\tboom\n")
        fg.add_run(self.state, 12, name="CI", head_sha=OTHER, branch="issue-8", event="pull_request",
                   conclusion="success", jobs=[("test", "success")])

        # call 是在测试进程里调的，不经 run：让它按名字找到假 gh。
        environ = mock.patch.dict(os.environ, run.fake_env())
        environ.start()
        self.addCleanup(environ.stop)
        # 要删掉，不是不设：工人窗口里本来就有 LEAD_PRIVACY=required，测试隔离不清它；留着的话，拷到临时目录的
        # 外壳会去找旁边并不存在的 gh_guard.py。
        os.environ.pop("LEAD_PRIVACY", None)
        super().setUp()

    def path(self, *directories):
        """`with` 里进程的 PATH 只有这几个目录。"""
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(str(d) for d in directories)})

    def one_off_gh(self, text):
        """一次性的 gh 小脚本，放在新建的临时目录里；返回那个目录。"""
        directory = Path(tempfile.mkdtemp(prefix="base-github-gh-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "gh"
        if isinstance(text, bytes):
            program.write_bytes(text)
        else:
            program.write_text(text, encoding="utf-8")
        program.chmod(0o755)
        return directory

    def sleeping_gh(self):
        """睡过超时的 gh。不用 exec 的话超时只杀掉 sh，sleep 占着输出管道，用例要等满 2 秒。"""
        return self.one_off_gh("#!/bin/sh\nexec sleep 2\n")

    def path_with_sleep(self, directory):
        """`directory` 排第一，后面留着系统目录：sh 要按名字找到 sleep。"""
        return self.path(directory, *os.environ["PATH"].split(os.pathsep))

    def raises(self, kind):
        """`with` 里要抛 GitHubError；出来以后核对它的 kind，返回 assertRaises 的上下文。"""
        return _Raises(self, kind)

    def comment_bodies(self, n):
        return [comment["body"] for comment in fg.load(self.state)["issues"][str(n)]["comments"]]

    def asked(self):
        """假 GitHub 记下的每次调用的参数，照先后。"""
        return [call["argv"] for call in fg.calls(self.state)]


class _Raises:
    def __init__(self, case, kind):
        self.case, self.kind = case, kind
        self.context = case.assertRaises(case.github.GitHubError)
        self.exception = None

    def __enter__(self):
        self.context.__enter__()
        return self

    def __exit__(self, exc_type, exc_value, traceback):
        handled = self.context.__exit__(exc_type, exc_value, traceback)
        if handled:
            self.exception = self.context.exception
            self.case.assertEqual(self.exception.kind, self.kind, str(self.exception))
        return handled


# ---------------------------------------------------------------------------------------- 发文字前的拦截


class FindOnPathTest(GithubCase):
    """护着发文字前拦截的两条：gh 按名字、经子进程拿到的那份 PATH 找。"""

    def recording_gh(self, letter, log):
        return self.one_off_gh(f"#!/bin/sh\necho {letter} >> {shlex.quote(str(log))}\n")

    def test_call_finds_gh_by_name_on_path(self):
        log = self.tmp / "found.log"
        a = self.recording_gh("A", log)
        b = self.recording_gh("B", log)
        argv = ["issue", "view", "1", "--json", "title"]

        with self.path(a, b):
            self.github.call(argv)
        self.assertEqual(lines(log), ["A"], "第 1 步：进程的 PATH=A:B，起的该是 A 里的 gh")

        with self.path(b, a):
            self.github.call(argv)
        self.assertEqual(lines(log), ["A", "B"], "第 2 步：同一个进程里 PATH 改成 B:A，起的该是 B 里的（不许缓存路径）")

        with self.path(a, b):
            self.github.call(argv, env={**os.environ, "PATH": os.pathsep.join([str(b), str(a)])})
        self.assertEqual(lines(log), ["A", "B", "B"],
                         "第 3 步：进程的 PATH=A:B、传的 env 里 PATH=B:A，起的该是 B 里的（按子进程拿到的 PATH 找）")

    def shim_copy(self, marker):
        """仓库的外壳拷到临时目录 S/shim/gh，第二行插一句往 `marker` 里追加记号；返回 S/shim。"""
        shim_dir = Path(tempfile.mkdtemp(prefix="base-github-shim-")) / "shim"
        self.addCleanup(shutil.rmtree, shim_dir.parent, ignore_errors=True)
        shim_dir.mkdir()
        first, rest = SHIM.read_text(encoding="utf-8").split("\n", 1)
        program = shim_dir / "gh"
        program.write_text(f"{first}\necho shim >> {shlex.quote(str(marker))}\n{rest}", encoding="utf-8")
        program.chmod(0o755)
        return shim_dir

    def test_write_goes_through_shim_first_on_path(self):
        marker = self.tmp / "through-shim.log"
        shim = self.shim_copy(marker)

        with self.subTest("(a) 外壳在进程的 PATH 第一项"), self.path(shim, self.fake_dir):
            self.github.call([*COMMENT_7, "x"])
            self.assertEqual(self.comment_bodies(7), ["note 1", "note 2", "x"])
            self.assertEqual(lines(marker), ["shim"], "发评论没经过外壳")

            self.github.call(["pr", "merge", "5", "--squash", "--match-head-commit", HEAD])
            self.assertEqual(fg.load(self.state)["prs"]["5"]["state"], "MERGED")
            self.assertEqual(lines(marker), ["shim"] * 2, "合并没经过外壳")

            self.github.call(["run", "rerun", "11", "--failed"])
            self.assertEqual(fg.load(self.state)["runs"]["11"]["attempt"], 2)
            self.assertEqual(lines(marker), ["shim"] * 3, "重跑没经过外壳")

        with self.subTest("(b) 外壳只在传给子进程的 env 的 PATH 里（接力的走法）"), self.path(self.fake_dir):
            before = len(lines(marker))
            guarded = {**os.environ, "PATH": os.pathsep.join([str(shim), str(self.fake_dir)])}
            self.github.call([*COMMENT_7, "y"], env=guarded)
            self.assertEqual(self.comment_bodies(7)[-1], "y")
            self.assertEqual(len(lines(marker)), before + 1, "发评论绕过了外壳：没按 env 里的 PATH 找 gh")


# ---------------------------------------------------------------------------------------- 起的是什么


class ChildProcessTest(GithubCase):
    def env_dumping_gh(self, seen):
        """把自己看到的环境存成 JSON 的 gh。首行是当前 Python 的绝对路径：子进程的 PATH 里只有它所在的临时目录，
        `#!/bin/sh` 加 `env`、`#!/usr/bin/env python3` 在这个 PATH 下都找不到程序。"""
        return self.one_off_gh(
            f"#!{sys.executable}\n"
            "import json, os\n"
            f"with open({str(seen)!r}, 'w', encoding='utf-8') as handle:\n"
            "    json.dump(dict(os.environ), handle)\n")

    def seen_by_the_child(self, seen):
        self.assertTrue(seen.exists(), "起的不是给的那份 PATH 上的 gh")
        return json.loads(seen.read_text(encoding="utf-8"))

    def test_env_is_the_whole_child_environment_untouched(self):
        seen = self.tmp / "seen.json"
        dumper = self.env_dumping_gh(seen)
        with mock.patch.dict(os.environ, {"ORC_PARENT_ONLY": "1"}):
            self.github.call(["issue", "view", "1"],
                             env={"PATH": str(dumper), "LEAD_PRIVACY": "required", "X_ONLY": "1"})
        child = self.seen_by_the_child(seen)
        self.assertEqual((child.get("PATH"), child.get("LEAD_PRIVACY"), child.get("X_ONLY")),
                         (str(dumper), "required", "1"))
        self.assertNotIn("ORC_PARENT_ONLY", child, "进程自己的变量漏进了给定的 env")
        self.assertEqual(sorted(set(child) - INTERPRETER_ADDS), ["LEAD_PRIVACY", "PATH", "X_ONLY"],
                         "底座往 env 里加了键或删了键")

    def test_without_env_the_child_inherits_the_process_environment(self):
        seen = self.tmp / "seen.json"
        dumper = self.env_dumping_gh(seen)
        with self.path(dumper), mock.patch.dict(os.environ, {"ORC_PARENT_ONLY": "1"}):
            self.github.call(["issue", "view", "1"])
        child = self.seen_by_the_child(seen)
        self.assertEqual((child.get("ORC_PARENT_ONLY"), child.get(fg.STATE_ENV)), ("1", str(self.state)))

    def test_each_argument_reaches_gh_as_one_word(self):
        log = self.tmp / "argv.log"
        lister = self.one_off_gh(
            f"#!/bin/sh\nfor word in \"$@\"; do printf '%s\\n' \"$word\" >> {shlex.quote(str(log))}; done\n")
        argv = [*COMMENT_7, "two words; $HOME *"]
        with self.path(lister):
            result = self.github.call(argv)
        self.assertEqual(lines(log), ["issue", "comment", "7", "--body", "two words; $HOME *"])
        self.assertEqual(result.argv, ("issue", "comment", "7", "--body", "two words; $HOME *"))

    def test_cwd_is_where_gh_runs(self):
        where = self.tmp / "where.txt"
        teller = self.one_off_gh(f"#!/bin/sh\npwd -P > {shlex.quote(str(where))}\n")
        checkout = self.tmp / "some checkout"
        checkout.mkdir()
        with self.path(teller):
            self.github.call(["issue", "list"], cwd=checkout)
        self.assertEqual(lines(where), [os.path.realpath(checkout)])

    def test_default_timeout_is_sixty_seconds(self):
        self.assertEqual(self.github.GH_TIMEOUT, 60.0)
        for function in (self.github.call, self.github.quota, self.github.wait_for_quota):
            with self.subTest(function=function.__name__):
                self.assertEqual(inspect.signature(function).parameters["timeout"].default, 60.0)

    def test_call_prints_nothing_and_logs_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        with self.assertNoLogs(level=logging.DEBUG), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.github.call(VIEW_7)
            self.github.call(MISSING_ISSUE)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""))


# ---------------------------------------------------------------------------------------- 判错


class ErrorKindTest(ModuleCase):
    def test_error_kind_names_real_gh_failures(self):
        for stderr, kind in REAL_STDERR:
            with self.subTest(stderr=stderr):
                self.assertEqual(self.github.error_kind(stderr, 1), kind)

    def test_error_kind_is_none_when_gh_exits_zero(self):
        for stderr, _ in REAL_STDERR:
            with self.subTest(stderr=stderr):
                self.assertIsNone(self.github.error_kind(stderr, 0))

    def test_error_kind_takes_the_first_match_in_the_documented_order(self):
        # 拼出来的两段话，次序靠后的那一种写在前面。
        cases = [
            ("gh: Not Found (HTTP 404)\nAPI rate limit exceeded for user ID 1.", "rate_limited"),
            ("gh: Not Found (HTTP 404)\ngh: Bad credentials (HTTP 401)", "auth"),
            ("gh: HTTP 304\ngh: Not Found (HTTP 404)", "not_found"),
        ]
        for stderr, kind in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(self.github.error_kind(stderr, 1), kind)

    def test_error_kind_recognises_only_the_documented_wording(self):
        cases = [
            # 没登录时真 gh 打的话。
            ("To get started with GitHub CLI, please run:  gh auth login", "auth"),
            # 限额那一句不分大小写。
            ("api RATE LIMIT exceeded for user ID 1.", "rate_limited"),
            # 只认 API rate limit 这一句，不放宽到 secondary rate limit。
            ("gh: You have exceeded a secondary rate limit. Please wait a few minutes before you try again. "
             "(HTTP 403)", "failed"),
            # 什么都没打、退出码也不是 1。
            ("", "failed"),
        ]
        for stderr, kind in cases:
            with self.subTest(stderr=stderr):
                self.assertEqual(self.github.error_kind(stderr, 2), kind)


class ResultTest(GithubCase):
    """经假 GitHub 和一次性 gh 看 call 给回来的结果。"""

    def test_success_returns_the_output_as_text(self):
        result = self.github.call(VIEW_7, check=True)
        self.assertEqual((result.returncode, result.kind, result.ok), (0, None, True))
        self.assertEqual((result.stdout, result.stderr), ('{"title": "Seven"}\n', ""))
        self.assertEqual(result.argv, ("issue", "view", "7", "--json", "title"))

    def test_missing_issue_is_not_found_and_check_raises(self):
        result = self.github.call(MISSING_ISSUE)
        self.assertEqual((result.returncode, result.kind, result.ok), (1, "not_found", False))
        self.assertEqual(result.stderr, "gh: Not Found (HTTP 404)\n")

        with self.raises("not_found") as caught:
            self.github.call(MISSING_ISSUE, check=True)
        self.assertEqual(caught.exception.result.returncode, 1)
        self.assertEqual(caught.exception.result.kind, "not_found")
        self.assertIn("(HTTP 404)", str(caught.exception))

    def test_check_message_is_the_first_stderr_line_without_stdout(self):
        failing = self.one_off_gh(
            "#!/bin/sh\n"
            "echo 'draft text nobody else should read'\n"
            "echo 'first line of the failure' >&2\n"
            "echo 'second line of the failure' >&2\n"
            "exit 1\n")
        with self.path(failing), self.raises("failed") as caught:
            self.github.call(VIEW_7, check=True)
        self.assertEqual(str(caught.exception), "gh issue view: first line of the failure")
        self.assertEqual(caught.exception.result.stdout, "draft text nobody else should read\n")


# ---------------------------------------------------------------------------------------- 起不来


class CannotStartTest(GithubCase):
    def test_gh_with_a_missing_interpreter_is_missing(self):
        # PATH 里不能真的没有 gh：守卫找不到就当成在起真程序。坏解释器的 gh 起的时候 Python 抛 FileNotFoundError。
        broken = self.one_off_gh("#!/nonexistent/interpreter\n")
        with self.path(broken), self.raises("missing") as caught:
            self.github.call(VIEW_7)
        self.assertIsNone(caught.exception.result)

    def test_another_os_error_is_missing_with_the_system_reason(self):
        not_a_program = self.one_off_gh(b"\x00not a program\n")
        with self.path(not_a_program), self.raises("missing") as caught:
            self.github.call(VIEW_7)
        self.assertIn(os.strerror(errno.ENOEXEC), str(caught.exception))
        self.assertIsNone(caught.exception.result)

    def test_gh_that_outlives_the_timeout_is_timeout(self):
        with self.path_with_sleep(self.sleeping_gh()), self.raises("timeout") as caught:
            self.github.call(VIEW_7, timeout=0.5)
        self.assertIsNone(caught.exception.result)

    def test_empty_or_gh_prefixed_argv_is_invalid_and_starts_nothing(self):
        for argv in ([], ["gh", "issue", "view", "1"]):
            with self.subTest(argv=argv), self.raises("invalid"):
                self.github.call(argv)
        self.assertEqual(self.asked(), [])


# ---------------------------------------------------------------------------------------- 只读实例


class ReadonlyTest(GithubCase):
    def test_readonly_instance_refuses_a_write_and_lets_a_read_through(self):
        # 拒绝时 readonly.check_exec 自己会打一行，60 秒内同一种只打一次：收住这一行，也不把「打过了」留给别的用例。
        with mock.patch.object(readonly, "ENABLED", True), mock.patch.dict(readonly._last_refused, clear=True), \
                contextlib.redirect_stdout(io.StringIO()):
            with self.raises("readonly"):
                self.github.call([*COMMENT_7, "x"])
            read = self.github.call(VIEW_7)
        self.assertEqual(self.comment_bodies(7), ["note 1", "note 2"])
        self.assertEqual(self.asked(), [VIEW_7], "被拒的写操作不该起 gh")
        self.assertEqual((read.ok, read.stdout), (True, '{"title": "Seven"}\n'))


# ---------------------------------------------------------------------------------------- 限额重试


class RateLimitRetryTest(GithubCase):
    def setUp(self):
        super().setUp()
        fg.set_quota(self.state, "graphql", remaining=0)
        # 假 GitHub 的额度不会自己回来，闷头重试的写法会一直转下去。10 秒后把额度放回去：它停下来、被断言判失败，
        # 不卡死整轮。写对了的用例几毫秒就完，等不到这一下。
        rescue = threading.Timer(10, self.refill)
        rescue.daemon = True
        rescue.start()
        self.addCleanup(rescue.cancel)

    def refill(self):
        fg.set_quota(self.state, "graphql", remaining=5000)

    def test_without_a_callback_a_rate_limited_call_is_returned_as_is(self):
        result = self.github.call(VIEW_7)
        self.assertEqual((result.kind, result.ok), ("rate_limited", False))
        self.assertEqual(self.asked(), [VIEW_7])

    def test_callback_that_returns_true_gets_the_same_call_run_again(self):
        seen = []

        def on_rate_limit(result):
            seen.append(result.kind)
            self.refill()
            return True

        result = self.github.call(VIEW_7, on_rate_limit=on_rate_limit)
        self.assertEqual((result.ok, result.stdout), (True, '{"title": "Seven"}\n'))
        self.assertEqual(seen, ["rate_limited"])
        self.assertEqual(self.asked(), [VIEW_7, VIEW_7])

    def test_retry_goes_on_until_the_limit_is_gone(self):
        seen = []

        def on_rate_limit(result):
            seen.append(result.kind)
            if len(seen) == 2:
                self.refill()
            return True

        result = self.github.call(VIEW_7, on_rate_limit=on_rate_limit)
        self.assertTrue(result.ok)
        self.assertEqual(seen, ["rate_limited", "rate_limited"])
        self.assertEqual(self.asked(), [VIEW_7, VIEW_7, VIEW_7])

    def test_callback_that_returns_false_stops_the_retry(self):
        seen = []

        def on_rate_limit(result):
            seen.append(result.kind)
            if len(seen) == 3:
                self.refill()  # 不看返回值、一直重试的写法到这里停得下来：判失败，不卡死
            return False

        result = self.github.call(VIEW_7, on_rate_limit=on_rate_limit)
        self.assertEqual(result.kind, "rate_limited")
        self.assertEqual(seen, ["rate_limited"])
        self.assertEqual(self.asked(), [VIEW_7])

    def test_callback_is_not_asked_about_other_failures(self):
        seen = []

        def on_rate_limit(result):
            seen.append(result.kind)
            return len(seen) < 3  # 什么失败都来问的写法问到第三次就停：判失败，不卡死

        result = self.github.call(MISSING_ISSUE, on_rate_limit=on_rate_limit)
        self.assertEqual(result.kind, "not_found")
        self.assertEqual(seen, [])
        self.assertEqual(self.asked(), [MISSING_ISSUE])


# ---------------------------------------------------------------------------------------- 限额读取和等待


class QuotaTest(GithubCase):
    """读 rate_limit 都用一次性 gh 打出 JSON，不靠假 GitHub。"""

    def setUp(self):
        super().setUp()
        self.asked_log = self.tmp / "rate-limit-argv.log"

    def rate_limit_gh(self, output):
        """打出 `output` 的 gh，顺手记下自己收到的参数。"""
        return self.one_off_gh(
            f"#!/bin/sh\necho \"$*\" >> {shlex.quote(str(self.asked_log))}\n"
            f"printf '%s\\n' {shlex.quote(output)}\n")

    def test_quota_reads_the_four_numbers_of_a_resource(self):
        with self.path(self.rate_limit_gh(rate_limit())):
            graphql = self.github.quota()
            core = self.github.quota("core")
        self.assertEqual((graphql.remaining, graphql.limit, graphql.used, graphql.reset),
                         (0, 5000, 5000, T0 + 120))
        self.assertEqual((core.remaining, core.limit, core.used, core.reset), (4990, 5000, 10, T0 + 900))
        self.assertEqual(lines(self.asked_log), ["api rate_limit", "api rate_limit"])

    def test_wait_for_quota_sleeps_until_the_reset(self):
        clock = FakeClock()
        with self.path(self.rate_limit_gh(rate_limit())):
            waited = self.github.wait_for_quota(max_wait=300, sleep=clock.sleep, clock=clock.clock)
        self.assertIs(waited, True)
        self.assertEqual(clock.slept, [120])

    def test_wait_for_quota_gives_up_at_max_wait(self):
        clock = FakeClock()
        with self.path(self.rate_limit_gh(rate_limit())):
            waited = self.github.wait_for_quota(max_wait=60, sleep=clock.sleep, clock=clock.clock)
        self.assertIs(waited, False)
        self.assertEqual(clock.slept, [60])

    def test_wait_for_quota_returns_at_once_when_the_reset_is_not_later_than_now(self):
        for reset in (int(T0), int(T0) - 30):
            with self.subTest(reset=reset):
                clock = FakeClock()
                output = rate_limit(lambda resources: resources["graphql"].update(reset=reset))
                with self.path(self.rate_limit_gh(output)):
                    waited = self.github.wait_for_quota(max_wait=300, sleep=clock.sleep, clock=clock.clock)
                self.assertIs(waited, True)
                self.assertEqual(clock.slept, [])

    def test_wait_for_quota_looks_at_the_reset_only_not_at_what_remains(self):
        # core 还剩 4990，重置在 900 秒以后：照样等，等满 max_wait 没到重置。
        clock = FakeClock()
        with self.path(self.rate_limit_gh(rate_limit())):
            waited = self.github.wait_for_quota(resource="core", max_wait=300, sleep=clock.sleep, clock=clock.clock)
        self.assertIs(waited, False)
        self.assertEqual(clock.slept, [300])

    def test_quota_without_limit_fails_and_wait_for_quota_raises_without_sleeping(self):
        output = rate_limit(lambda resources: resources["graphql"].pop("limit"))
        clock = FakeClock()
        with self.path(self.rate_limit_gh(output)):
            with self.raises("failed") as caught:
                self.github.quota()
            with self.raises("failed") as waiting:
                self.github.wait_for_quota(max_wait=300, sleep=clock.sleep, clock=clock.clock)
        self.assertEqual(str(caught.exception), "rate_limit output has no usable graphql limit")
        self.assertIsNotNone(caught.exception.result, "读到了但不对的，要带上这次的结果")
        self.assertEqual(caught.exception.result.returncode, 0)
        self.assertEqual(str(waiting.exception), "rate_limit output has no usable graphql limit")
        self.assertEqual(clock.slept, [])

    def test_quota_says_what_is_wrong_with_the_output(self):
        cases = [
            ("不是 JSON", "<html>502 Bad Gateway</html>", "graphql",
             "rate_limit output is not the expected shape"),
            ("没有这种额度", rate_limit(lambda resources: resources.pop("graphql")), "graphql",
             "rate_limit output is not the expected shape"),
            ("remaining 不是数", rate_limit(lambda resources: resources["graphql"].update(remaining="many")),
             "graphql", "rate_limit output has no usable graphql remaining"),
            ("used 小于 0", rate_limit(lambda resources: resources["graphql"].update(used=-1)), "graphql",
             "rate_limit output has no usable graphql used"),
            ("limit 是 0", rate_limit(lambda resources: resources["graphql"].update(limit=0)), "graphql",
             "rate_limit graphql limit is zero"),
            ("core 缺 reset", rate_limit(lambda resources: resources["core"].pop("reset")), "core",
             "rate_limit output has no usable core reset"),
        ]
        for name, output, resource, message in cases:
            with self.subTest(name):
                with self.path(self.rate_limit_gh(output)), self.raises("failed") as caught:
                    self.github.quota(resource)
                self.assertEqual(str(caught.exception), message)

    def test_quota_names_the_exit_code_when_gh_fails(self):
        refused = self.one_off_gh("#!/bin/sh\necho 'gh: Bad credentials (HTTP 401)' >&2\nexit 1\n")
        with self.path(refused), self.raises("auth") as caught:
            self.github.quota()
        self.assertEqual(str(caught.exception), "gh exit 1")
        self.assertEqual(caught.exception.result.returncode, 1)

    def test_quota_and_wait_for_quota_pass_a_timeout_on(self):
        clock = FakeClock()
        with self.path_with_sleep(self.sleeping_gh()):
            with self.raises("timeout"):
                self.github.quota(timeout=0.5)
            with self.raises("timeout"):
                self.github.wait_for_quota(max_wait=60, timeout=0.5, sleep=clock.sleep, clock=clock.clock)
        self.assertEqual(clock.slept, [])

    def test_quota_lets_a_gh_that_cannot_start_through_as_missing(self):
        broken = self.one_off_gh("#!/nonexistent/interpreter\n")
        with self.path(broken), self.raises("missing"):
            self.github.quota()


# ---------------------------------------------------------------------------------------- 留言时间


class CommentTimeTest(ModuleCase):
    EIGHT_UTC = datetime(2026, 12, 1, 8, 0, 0, tzinfo=timezone.utc)

    def test_z_is_utc(self):
        parsed = self.github.comment_time("2026-12-01T08:00:00Z")
        self.assertEqual(parsed, self.EIGHT_UTC)
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_no_zone_is_read_as_utc(self):
        parsed = self.github.comment_time("2026-12-01T08:00:00")
        self.assertEqual(parsed, self.EIGHT_UTC)
        self.assertEqual(parsed.utcoffset(), timedelta(0))

    def test_another_zone_is_the_same_moment(self):
        self.assertEqual(self.github.comment_time("2026-12-01T16:00:00+08:00"),
                         self.github.comment_time("2026-12-01T08:00:00Z"))
        self.assertEqual(self.github.comment_time("2026-12-01T16:00:00+08:00"), self.EIGHT_UTC)

    def test_space_around_the_value_is_ignored(self):
        # `gh … --jq .createdAt` 打出来的值后面带换行。
        self.assertEqual(self.github.comment_time("2026-12-01T08:00:00Z\n"), self.EIGHT_UTC)

    def test_what_is_not_a_time_is_none(self):
        for value in ("", None, "not a time", 5):
            with self.subTest(value=value):
                self.assertIsNone(self.github.comment_time(value))


# ---------------------------------------------------------------------------------------- 源码上的三条


class SourceRulesTest(ModuleCase):
    """验收里三条 grep 的同一个意思，对着被测模块的源码查。"""

    def setUp(self):
        super().setUp()
        self.source = Path(self.github.__file__).read_text(encoding="utf-8")
        self.numbered = list(enumerate(self.source.splitlines(), start=1))

    def test_subprocess_is_named_only_inside_call(self):
        # grep -n 'subprocess' 只命中 call 的函数体：连 import 那一行也在里面。
        spans = [(node.lineno, node.end_lineno) for node in ast.parse(self.source).body
                 if isinstance(node, ast.FunctionDef) and node.name == "call"]
        self.assertEqual(len(spans), 1, "模块顶层要有、且只有一个 call")
        first, last = spans[0]
        outside = [f"{number}: {line.strip()}" for number, line in self.numbered
                   if "subprocess" in line and not first <= number <= last]
        self.assertEqual(outside, [])

    def test_source_never_resolves_gh_or_names_the_search_path(self):
        # grep -n 'shutil.which\|os.path.realpath\|PATH' 没有输出。
        pattern = re.compile(r"shutil.which|os.path.realpath|PATH")
        hits = [f"{number}: {line.strip()}" for number, line in self.numbered if pattern.search(line)]
        self.assertEqual(hits, [])

    def test_imports_are_the_standard_library_readonly_and_the_base_only(self):
        package = ["orc", "base"]
        imported = []
        for node in ast.walk(ast.parse(self.source)):
            if isinstance(node, ast.Import):
                imported += [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                above = package[: len(package) - (node.level - 1)] if node.level else []
                module = ".".join(above + ([node.module] if node.module else []))
                imported += [f"{module}.{alias.name}" for alias in node.names]
        outside = sorted(
            name for name in imported
            if name.split(".")[0] not in sys.stdlib_module_names
            and name != "readonly" and not name.startswith("readonly.")
            and name != "orc.base" and not name.startswith("orc.base."))
        self.assertEqual(outside, [])


if __name__ == "__main__":
    unittest.main()
