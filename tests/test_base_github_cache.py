"""orc/base/github.py 的条件读和共享缓存（#69）：rest_get、changed、comments、cache_dir。

世界里的仓库名、作者名、正文都是现编的。

两种 gh：
- 假 GitHub（tests/support/fake_github.py）：按 ETag 答 304，记下每次调用的参数、HTTP 码和扣的额度；
- 一次性 gh 小脚本：假 GitHub 做不出来的回答（500、没有 ETag 的 200、认不出的输出），头部照真 gh 那样以
  \\r\\n 结尾。
两种都放在系统临时目录下：测试守卫只放过临时目录里的 gh。

每条用例有自己的 HOME（临时目录），缓存落在它下面的 .cache/orcboard/github，用例之间不共用。
"""

import contextlib
import importlib
import io
import json
import logging
import math
import os
import shlex
import shutil
import stat
import sys
import tempfile
import time
import unittest
from pathlib import Path
from unittest import mock

import readonly
from tests.support import fake_github as fg
from tests.support import run

REPO = "o/r"
OTHER_REPO = "o/s"
HEAD = "1111111111111111111111111111111111111111"

# 调用方给的路径（占位符照 gh 的写法），和给了 repo="o/r" 以后发给 gh 的路径。
ISSUE_7 = "repos/{owner}/{repo}/issues/7"
ISSUE_9 = "repos/{owner}/{repo}/issues/9"
SENT_ISSUE_7 = "repos/o/r/issues/7"

# 缓存的键，和它的 sha256（预先算好的：`printf %s '<键>' | sha256sum`）加 ".json" 的文件名。
KEY_ISSUE_7 = "repo:repos/o/r/issues/7"
FILE_ISSUE_7 = "dfebc9a53b3b9259af280867eac8095b75d1873560a1a762b2d9e4211024edd4.json"
KEY_OTHER_ISSUE_7 = "repo:repos/o/s/issues/7"
FILE_OTHER_ISSUE_7 = "c140e77460f8fa76ec146b29ad0309af3c1d30a49d291a72fa4d223462e624ac.json"
FILE_ISSUE_9 = "479782c2ea1e13d90ee66d3f18d3d5ca88091827714bdf2165a2f9104288ea3a.json"

# 世界里单 7 和合并请求 8 的 updated_at：各自最后一条留言的时间。
ISSUE_7_UPDATED = "2026-11-02T00:00:03Z"
PULL_8_UPDATED = "2026-11-04T00:00:02Z"

# 今天 `gh … --json comments` 的形状里，调用方读的六个键。
SIX = {"id", "author", "authorAssociation", "body", "createdAt", "url"}

OK = "HTTP/2.0 200 OK"
JSON_TYPE = "Content-Type: application/json; charset=utf-8"
ONE_OFF_BODY = '{"number":7,"title":"Seven","updated_at":"2026-11-02T00:00:03Z"}'

# REST 给的两条留言，键照单子「真实数据的样子」：第二条的账号已经注销，user 是 null。
REST_COMMENTS = [
    {
        "id": 3001,
        "node_id": "IC_kwDOFAKE3001",
        "url": "https://api.github.com/repos/o/r/issues/comments/3001",
        "html_url": "https://github.com/o/r/issues/7#issuecomment-3001",
        "issue_url": "https://api.github.com/repos/o/r/issues/7",
        "user": {"login": "bob-demo", "id": 41, "type": "User"},
        "author_association": "CONTRIBUTOR",
        "created_at": "2026-11-02T00:00:02Z",
        "updated_at": "2026-11-02T00:05:00Z",
        "body": "note 2",
        "minimized": False,
        "performed_via_github_app": None,
        "pin": None,
        "reactions": {"total_count": 0},
    },
    {
        "id": 3002,
        "node_id": "IC_kwDOFAKE3002",
        "url": "https://api.github.com/repos/o/r/issues/comments/3002",
        "html_url": "https://github.com/o/r/issues/7#issuecomment-3002",
        "issue_url": "https://api.github.com/repos/o/r/issues/7",
        "user": None,
        "author_association": "NONE",
        "created_at": "2026-11-02T00:00:03Z",
        "updated_at": "2026-11-02T00:06:00Z",
        "body": "from an account that is gone",
        "minimized": False,
        "performed_via_github_app": None,
        "pin": None,
        "reactions": {"total_count": 0},
    },
]

# 新进程里读一次，打出状态码和正文。
CHILD = (
    "import sys\n"
    "from orc.base import github\n"
    "reply = github.rest_get(sys.argv[1], repo=sys.argv[2])\n"
    "sys.stdout.write(f'{reply.status}\\n{reply.body}')\n"
)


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


def reply_text(status_line, headers=(), body=""):
    """真 gh 的 `api -i` 输出：状态行和每个头以 \\r\\n 结尾，空一行，再是正文。"""
    return "".join(f"{line}\r\n" for line in (status_line, *headers)) + "\r\n" + body


def request(argv):
    """假 GitHub 记下的一次 `api` 调用 → (路径, If-None-Match 的值)；没带这个头是 None。"""
    words = list(argv)
    path, if_none_match = None, None
    index = 1
    while index < len(words):
        word = words[index]
        index += 1
        if word in ("-H", "--header"):
            name, _, value = words[index].partition(":")
            index += 1
            if name.strip().lower() == "if-none-match":
                if_none_match = value.strip()
        elif not word.startswith("-"):
            path = word
    return path, if_none_match


def six(comments):
    """`gh … --json comments` 给的每条留言里，调用方读的那六个键。"""
    return [{key: comment[key] for key in sorted(SIX)} for comment in comments]


class CacheCase(unittest.TestCase):
    """假 GitHub 的世界（仓库 o/r）：单 7（三条留言）、合并请求 8（两条留言）、单 9（没有留言）。"""

    # 这一组用例要用到的名字；还没有就判失败，说清缺哪个。
    NEEDS = ("Response", "rest_get", "cache_dir")

    def setUp(self):
        self.github = load_github()
        if self.github is None:
            self.fail("orc/base/github.py 还没有：底座的 GitHub 口子没做")
        missing = [name for name in self.NEEDS if not hasattr(self.github, name)]
        if missing:
            self.fail(f"orc/base/github.py 还没有 {'、'.join(missing)}：条件读和共享缓存没做（#69）")

        self.addCleanup(run.clear_fakes)
        self.tmp = Path(tempfile.mkdtemp(prefix="base-github-cache-"))
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.home = self.tmp / "home"
        self.home.mkdir()
        self.cache = self.home / ".cache" / "orcboard" / "github"
        self.asked_log = self.tmp / "one-off-argv.log"

        self.state = fg.new_world(self.tmp / "world" / "state.json", repo=REPO)
        self.fake_dir = fg.install_fake_gh(self.state)
        fg.add_issue(self.state, 7, title="Seven", body="seven body", labels=("bug",),
                     created_at="2026-11-01T00:00:07Z")
        # 作者 o 是仓库的主人（authorAssociation 是 OWNER），另外两位不是（NONE）。
        fg.add_comment(self.state, 7, author="o", body="note 1", created_at="2026-11-02T00:00:01Z")
        fg.add_comment(self.state, 7, author="bob-demo", body="note 2", created_at="2026-11-02T00:00:02Z")
        fg.add_comment(self.state, 7, author="carol-demo", body="note 3\nsecond line",
                       created_at="2026-11-02T00:00:03Z")
        fg.add_pr(self.state, 8, title="Fix seven", head_ref="issue-7", head_sha=HEAD, body="Closes #7",
                  checks=[("test", "completed", "success")], closes=[7], files=["a.py", "docs/b.md"],
                  created_at="2026-11-03T00:00:08Z")
        fg.add_comment(self.state, 8, kind="pr", author="bob-demo", body="pr note 1",
                       created_at="2026-11-04T00:00:01Z")
        fg.add_comment(self.state, 8, kind="pr", author="o", body="pr note 2", created_at="2026-11-04T00:00:02Z")
        fg.add_issue(self.state, 9, title="Nine", body="nine body", created_at="2026-11-01T00:00:09Z")

        # 被测函数是在测试进程里调的，不经 run：让它按名字找到假 gh，家指到这条用例自己的临时目录。
        environ = mock.patch.dict(os.environ, {**run.fake_env(), "HOME": str(self.home)})
        environ.start()
        self.addCleanup(environ.stop)

    # ------------------------------------------------------------------ 换一个 gh

    def path(self, *directories):
        """`with` 里进程的 PATH 只有这几个目录。"""
        return mock.patch.dict(os.environ, {"PATH": os.pathsep.join(str(d) for d in directories)})

    def one_off_gh(self, text):
        """一次性的 gh 小脚本，放在新建的临时目录里；返回那个目录。"""
        directory = Path(tempfile.mkdtemp(prefix="base-github-cache-gh-"))
        self.addCleanup(shutil.rmtree, directory, ignore_errors=True)
        program = directory / "gh"
        program.write_text(text, encoding="utf-8")
        program.chmod(0o755)
        return directory

    def answering_gh(self, stdout, *, stderr="", code=0):
        """不管问什么都打出同一份回答的 gh：标准输出、标准错误、退出码照给，收到的参数记一行到 asked_log。"""
        return self.one_off_gh(
            "#!/bin/sh\n"
            f"printf '%s\\n' \"$*\" >> {shlex.quote(str(self.asked_log))}\n"
            f"printf '%s' {shlex.quote(stdout)}\n"
            f"printf '%s' {shlex.quote(stderr)} >&2\n"
            f"exit {code}\n")

    def failing_500_gh(self):
        """验收里那个答 500 的小脚本：标准输出第一行 HTTP/2.0 500 Internal Server Error，退出 1。"""
        return self.answering_gh(
            reply_text("HTTP/2.0 500 Internal Server Error", (JSON_TYPE,), '{"message":"Server Error"}'),
            stderr="gh: Server Error (HTTP 500)\n", code=1)

    def elsewhere(self):
        """另一个假 GitHub 的世界，仓库是 o/s，也有一张单 7；返回 `with` 里把假 gh 指过去的上下文。"""
        state = fg.new_world(self.tmp / "elsewhere" / "state.json", repo=OTHER_REPO)
        fg.add_issue(state, 7, title="Seven elsewhere", body="another seven", created_at="2026-10-01T00:00:07Z")
        return mock.patch.dict(os.environ, {fg.STATE_ENV: str(state)})

    # ------------------------------------------------------------------ 看假 GitHub 和缓存

    def requests(self):
        """假 GitHub 记下的每次调用 → (路径, If-None-Match)，照先后。"""
        return [request(call["argv"]) for call in fg.calls(self.state)]

    def http(self):
        """假 GitHub 每次调用答的 HTTP 码，照先后。"""
        return [call["http"] for call in fg.calls(self.state)]

    def fake_json(self, *args):
        """测试自己直接问假 GitHub（不经被测函数），输出当 JSON 读。"""
        done = run.run(["gh", *args], cwd=self.tmp)
        self.assertEqual(done.code, 0, done.err)
        return json.loads(done.out)

    def cache_snapshot(self):
        """缓存目录里每个文件的名字和内容；目录还没有就是空的。"""
        if not self.cache.is_dir():
            return {}
        return {entry.name: entry.read_bytes() for entry in self.cache.iterdir()}

    def saved(self, name):
        """一个缓存文件里存的东西。"""
        return json.loads((self.cache / name).read_text(encoding="utf-8"))

    def saved_keys(self):
        """缓存目录里各个文件存的键，排好序。"""
        return sorted(json.loads(content)["key"] for content in self.cache_snapshot().values())

    def raises(self, kind):
        """`with` 里要抛 GitHubError；出来以后核对它的 kind，返回 assertRaises 的上下文。"""
        return _Raises(self, kind)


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


# ---------------------------------------------------------------------------------------- 条件读


class ConditionalReadTest(CacheCase):
    def test_second_read_is_a_304_served_from_the_cache(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        second = self.github.rest_get(ISSUE_7, repo=REPO)

        self.assertIsInstance(first, self.github.Response)
        self.assertEqual((first.status, first.from_cache), (200, False))
        issue = json.loads(first.body)
        self.assertEqual((issue["number"], issue["title"], issue["updated_at"]), (7, "Seven", ISSUE_7_UPDATED))
        self.assertTrue(first.etag, "200 的回答要带上响应头里的 ETag")

        self.assertEqual((second.status, second.from_cache), (304, True))
        self.assertEqual(second.body, first.body, "304 的正文要和第一次逐字相等")
        self.assertEqual(self.requests(), [(SENT_ISSUE_7, None), (SENT_ISSUE_7, first.etag)],
                         "第一次没有缓存不带 If-None-Match，第二次带上次的 ETag")
        self.assertEqual(self.http(), [200, 304])

    def test_conditional_read_spends_once(self):
        before = fg.spent(self.state, "core")
        statuses = [self.github.rest_get(ISSUE_7, repo=REPO).status for _ in range(3)]
        self.assertEqual(statuses, [200, 304, 304])
        self.assertEqual(fg.spent(self.state, "core") - before, 1, "同一个路径读 3 次，只有第一次的 200 扣额度")

    def test_changed_resource_is_read_again(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        fg.add_comment(self.state, 7, author="dave-demo", body="note 4", created_at="2026-11-05T12:00:00Z")

        second = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((second.status, second.from_cache), (200, False))
        issue = json.loads(second.body)
        self.assertEqual((issue["comments"], issue["updated_at"]), (4, "2026-11-05T12:00:00Z"), "正文要是新的")
        self.assertNotEqual(second.etag, first.etag)
        saved = self.saved(FILE_ISSUE_7)
        self.assertEqual((saved["etag"], saved["body"]), (second.etag, second.body), "缓存文件要换成新的一份")

        third = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((third.status, third.from_cache, third.body), (304, True, second.body))
        self.assertEqual(self.requests(), [(SENT_ISSUE_7, None), (SENT_ISSUE_7, first.etag),
                                           (SENT_ISSUE_7, second.etag)])

    def test_a_304_leaves_the_cache_file_untouched(self):
        self.github.rest_get(ISSUE_7, repo=REPO)
        file = self.cache / FILE_ISSUE_7
        # 把文件的修改时间拨到一个定死的旧时刻：304 以后只要有人写过它（原地改或换一个新文件），这两样就对不上。
        os.utime(file, ns=(1_700_000_000_000_000_000, 1_700_000_000_000_000_000))
        before = os.stat(file)

        again = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual(again.status, 304)
        after = os.stat(file)
        self.assertEqual((after.st_ino, after.st_mtime_ns), (before.st_ino, 1_700_000_000_000_000_000),
                         "304 不写盘")

    def test_200_without_an_etag_removes_the_cache_file_of_that_key(self):
        self.github.rest_get(ISSUE_7, repo=REPO)
        self.github.rest_get(ISSUE_9, repo=REPO)
        self.assertEqual(sorted(self.cache_snapshot()), sorted([FILE_ISSUE_7, FILE_ISSUE_9]))

        bare = self.answering_gh(reply_text(OK, (JSON_TYPE,), ONE_OFF_BODY))
        with self.path(bare):
            reply = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((reply.status, reply.from_cache, reply.etag), (200, False, None))
        self.assertEqual(json.loads(reply.body), {"number": 7, "title": "Seven", "updated_at": ISSUE_7_UPDATED})
        self.assertEqual(sorted(self.cache_snapshot()), [FILE_ISSUE_9], "没有 ETag 的 200：删掉这个键的缓存，别的键不动")

        before = len(fg.calls(self.state))
        self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual(self.requests()[before:], [(SENT_ISSUE_7, None)], "缓存删了，下一次读不带 If-None-Match")

    def test_real_gh_output_with_crlf_and_any_etag_case_is_understood(self):
        for name in ("ETag", "Etag", "etag", "ETAG"):
            with self.subTest(header=name):
                etag = f'W/"tag-for-{name}"'
                answer = self.answering_gh(reply_text(OK, (JSON_TYPE, f"{name}: {etag}", "X-Ratelimit-Remaining: 4999"),
                                                      ONE_OFF_BODY))
                with self.path(answer):
                    reply = self.github.rest_get(ISSUE_7, repo=REPO)
                self.assertEqual((reply.status, reply.from_cache, reply.etag), (200, False, etag))
                self.assertEqual(json.loads(reply.body),
                                 {"number": 7, "title": "Seven", "updated_at": ISSUE_7_UPDATED},
                                 "头和正文以第一个空行分开，头部各行以 \\r\\n 结尾")
                self.assertEqual(self.saved(FILE_ISSUE_7)["etag"], etag)

    def test_status_is_read_from_stderr_when_stdout_has_no_status_line(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        asked_before = len(fg.calls(self.state))
        # 标准输出没有状态行，标准错误是真 gh 没变时打的那一句。
        quiet = self.answering_gh("", stderr="gh: HTTP 304\n", code=1)
        with self.path(quiet):
            again = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((again.status, again.from_cache, again.body), (304, True, first.body))
        self.assertEqual(len(fg.calls(self.state)), asked_before, "这一次问的是一次性 gh，不是假 GitHub")

    def test_reads_print_nothing_and_log_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        with self.assertNoLogs(level=logging.DEBUG), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.github.rest_get(ISSUE_7, repo=REPO)
            self.github.rest_get(ISSUE_7, repo=REPO)
            with self.assertRaises(self.github.GitHubError):
                self.github.rest_get("repos/{owner}/{repo}/issues/999", repo=REPO)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""), "缓存里可能有私有仓库的留言：不打印")


class EnvTest(CacheCase):
    NEEDS = ("rest_get", "changed", "quota")

    def test_env_is_forwarded_to_gh_for_rest_get_changed_and_quota(self):
        empty = self.tmp / "empty-path"
        empty.mkdir()
        given = {**os.environ, "PATH": str(self.fake_dir)}
        with self.path(empty):
            self.assertEqual(self.github.rest_get(ISSUE_7, repo=REPO, env=given).status, 200)
            self.assertIsNotNone(self.github.changed("issue", 9, repo=REPO, env=given))
            self.assertEqual(self.github.quota("core", env=given).limit, 5000)


# ---------------------------------------------------------------------------------------- 几个进程共用


class SharedBetweenProcessesTest(CacheCase):
    def child(self):
        """用 #74 的 run 起一个新进程读单 7；返回 (状态码那一行, 正文)。"""
        done = run.run([sys.executable, "-c", CHILD, ISSUE_7, REPO], cwd=run.CHECKOUT)
        self.assertEqual(done.code, 0, done.err)
        status, _, body = done.out.partition("\n")
        return status, body

    def test_another_process_gets_a_304_from_what_this_process_cached(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual(first.status, 200)

        self.assertEqual(self.child(), ("304", first.body), "新进程要用上这个进程存在盘上的 ETag 和正文")
        self.assertEqual(self.http(), [200, 304])
        self.assertEqual(fg.spent(self.state, "core"), 1)

    def test_this_process_gets_a_304_from_what_another_process_cached(self):
        mine = self.github.rest_get(ISSUE_7, repo=REPO)
        fg.add_comment(self.state, 7, author="dave-demo", body="note 4", created_at="2026-11-05T12:00:00Z")
        status, theirs = self.child()
        self.assertEqual(status, "200")
        self.assertNotEqual(theirs, mine.body)

        # 这个进程读过旧的一份；别的进程已经把新的一份存到盘上，这里要用盘上的，不用自己记着的。
        again = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((again.status, again.from_cache, again.body), (304, True, theirs))
        self.assertEqual(self.http(), [200, 200, 304])


# ---------------------------------------------------------------------------------------- 缓存目录和文件


class CacheFilesTest(CacheCase):
    def test_cache_dir_is_under_the_home_of_the_moment_and_gets_created(self):
        self.assertFalse(self.cache.exists())
        self.assertEqual(self.github.cache_dir(), self.cache)
        self.assertTrue(self.cache.is_dir(), "不存在就建")

        other_home = self.tmp / "other home"
        other_home.mkdir()
        with mock.patch.dict(os.environ, {"HOME": str(other_home)}):
            self.assertEqual(self.github.cache_dir(), other_home / ".cache" / "orcboard" / "github",
                             "每次调用时算，不在导入时定死")
            self.assertTrue((other_home / ".cache" / "orcboard" / "github").is_dir())

    def test_cache_directory_is_700_and_cache_file_is_600(self):
        # 权限不靠这台机器的 umask：放到最宽，目录和文件照样只有自己能进、能读。
        previous = os.umask(0)
        self.addCleanup(os.umask, previous)

        directory = self.github.cache_dir()
        self.assertEqual(stat.S_IMODE(os.stat(directory).st_mode), 0o700)

        self.github.rest_get(ISSUE_7, repo=REPO)
        file = self.cache / FILE_ISSUE_7
        self.assertEqual(stat.S_IMODE(os.stat(file).st_mode), 0o600)

        fg.add_comment(self.state, 7, author="dave-demo", body="note 4", created_at="2026-11-05T12:00:00Z")
        self.assertEqual(self.github.rest_get(ISSUE_7, repo=REPO).status, 200)
        self.assertEqual(stat.S_IMODE(os.stat(file).st_mode), 0o600, "重写以后还是 600")
        self.assertEqual(stat.S_IMODE(os.stat(self.cache).st_mode), 0o700)

    def test_cache_file_name_and_content(self):
        started = time.time()
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        finished = time.time()

        self.assertEqual(sorted(os.listdir(self.cache)), [FILE_ISSUE_7],
                         "文件名是键的 sha256 加 .json；写完不留临时文件")
        saved = self.saved(FILE_ISSUE_7)
        self.assertEqual(set(saved), {"key", "etag", "body", "saved_at"})
        self.assertEqual((saved["key"], saved["etag"], saved["body"]), (KEY_ISSUE_7, first.etag, first.body))
        self.assertIsInstance(saved["saved_at"], (int, float))
        self.assertNotIsInstance(saved["saved_at"], bool)
        self.assertTrue(math.floor(started) <= saved["saved_at"] <= math.ceil(finished),
                        f"saved_at 要是写下时的纪元秒：{saved['saved_at']!r}")

    def test_a_reader_holding_the_old_file_still_gets_the_whole_old_copy(self):
        self.github.rest_get(ISSUE_7, repo=REPO)
        file = self.cache / FILE_ISSUE_7
        old = file.read_text(encoding="utf-8")

        # 一个读者已经打开了旧文件；这时内容变了，别人把新的一份写下去。
        with open(file, encoding="utf-8") as reader:
            fg.add_comment(self.state, 7, author="dave-demo", body="note 4", created_at="2026-11-05T12:00:00Z")
            self.assertEqual(self.github.rest_get(ISSUE_7, repo=REPO).status, 200)
            self.assertEqual(reader.read(), old, "写要换一个新文件上去，不许原地改：读者手里的要么是旧的一整份")
        self.assertNotEqual(file.read_text(encoding="utf-8"), old)

    def test_broken_cache_file_counts_as_no_cache(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        file = self.cache / FILE_ISSUE_7
        good = self.saved(FILE_ISSUE_7)
        cases = [
            ("半截 JSON", b'{"key": "repo:repos/o/r/issues/7", "etag": "W/\\"0f3a'),
            ("读不出：不是 UTF-8", b"\xff\xfe\x00\x01"),
            ("是 JSON 但不是一个对象", b'["key", "etag", "body"]'),
            ("key 对不上", json.dumps({**good, "key": KEY_OTHER_ISSUE_7}).encode("utf-8")),
            ("缺 etag", json.dumps({name: value for name, value in good.items() if name != "etag"}).encode("utf-8")),
            ("缺 body", json.dumps({name: value for name, value in good.items() if name != "body"}).encode("utf-8")),
        ]
        for name, content in cases:
            with self.subTest(name):
                file.write_bytes(content)
                before = len(fg.calls(self.state))

                reply = self.github.rest_get(ISSUE_7, repo=REPO)
                self.assertEqual((reply.status, reply.from_cache, reply.body), (200, False, first.body))
                self.assertEqual(self.requests()[before:], [(SENT_ISSUE_7, None)], "坏缓存当没有：不带 If-None-Match")
                rewritten = self.saved(FILE_ISSUE_7)
                self.assertEqual((rewritten["key"], rewritten["etag"], rewritten["body"]),
                                 (KEY_ISSUE_7, first.etag, first.body), "缓存文件要重写成合法的")

    def test_lost_cache_directory_is_rebuilt(self):
        first = self.github.rest_get(ISSUE_7, repo=REPO)
        shutil.rmtree(self.home / ".cache" / "orcboard" / "github")

        again = self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual((again.status, again.from_cache, again.body), (200, False, first.body))
        self.assertEqual(fg.spent(self.state, "core"), 2, "缓存丢了多花一次额度")
        self.assertEqual(sorted(os.listdir(self.cache)), [FILE_ISSUE_7])
        self.assertEqual(self.github.rest_get(ISSUE_7, repo=REPO).status, 304)


# ---------------------------------------------------------------------------------------- 键


class CacheKeyTest(CacheCase):
    def directory(self, name):
        made = self.tmp / name
        made.mkdir()
        return made

    def test_two_repos_get_two_cache_files(self):
        elsewhere = self.elsewhere()
        here = self.github.rest_get(ISSUE_7, repo=REPO)
        with elsewhere:
            there = self.github.rest_get(ISSUE_7, repo=OTHER_REPO)

        self.assertEqual((here.status, there.status), (200, 200))
        self.assertEqual((json.loads(here.body)["title"], json.loads(there.body)["title"]),
                         ("Seven", "Seven elsewhere"))
        self.assertEqual(sorted(os.listdir(self.cache)), sorted([FILE_ISSUE_7, FILE_OTHER_ISSUE_7]))
        self.assertEqual(self.saved_keys(), [KEY_ISSUE_7, KEY_OTHER_ISSUE_7])

        # 各读各的：再读一次都是 304，正文各是各的。
        again_here = self.github.rest_get(ISSUE_7, repo=REPO)
        with elsewhere:
            again_there = self.github.rest_get(ISSUE_7, repo=OTHER_REPO)
        self.assertEqual((again_here.status, again_here.body), (304, here.body))
        self.assertEqual((again_there.status, again_there.body), (304, there.body))

    def test_given_repo_is_the_one_read_not_the_one_gh_would_pick(self):
        # 假 GitHub 这个世界的仓库是 o/r。点名读 o/s：发给 gh 的路径里要是 o/s（这里没有，答 404），
        # 不许把占位符原样交给 gh、让它按目录读成 o/r 再存到 o/s 的键下面。
        with self.raises("not_found"):
            self.github.rest_get(ISSUE_7, repo=OTHER_REPO)
        self.assertEqual(self.requests(), [("repos/o/s/issues/7", None)])
        self.assertEqual(self.cache_snapshot(), {})

    def test_two_directories_get_two_cache_files_when_no_repo_is_given(self):
        a, b = self.directory("checkout a"), self.directory("checkout b")
        first = self.github.rest_get(ISSUE_7, cwd=a)
        second = self.github.rest_get(ISSUE_7, cwd=b)

        self.assertEqual((first.status, second.status), (200, 200))
        self.assertEqual(self.requests(), [(ISSUE_7, None), (ISSUE_7, None)],
                         "没给 repo：占位符原样交给 gh，它按目录认仓库；两个目录不共用缓存")
        self.assertEqual(len(self.cache_snapshot()), 2)
        self.assertEqual(self.saved_keys(), sorted([f"cwd:{os.path.realpath(a)}|{ISSUE_7}",
                                                    f"cwd:{os.path.realpath(b)}|{ISSUE_7}"]))

        # 同一个检出才共用：路径写成字符串、经一个软链接过来，都是同一个真实路径。
        as_text = self.github.rest_get(ISSUE_7, cwd=str(a))
        link = self.tmp / "link to a"
        link.symlink_to(a, target_is_directory=True)
        via_link = self.github.rest_get(ISSUE_7, cwd=link)
        self.assertEqual((as_text.status, as_text.from_cache, as_text.body), (304, True, first.body))
        self.assertEqual((via_link.status, via_link.from_cache, via_link.body), (304, True, first.body))
        self.assertEqual(len(self.cache_snapshot()), 2)

    def test_without_cwd_the_key_is_the_current_directory(self):
        a, b = self.directory("checkout a"), self.directory("checkout b")
        with contextlib.chdir(a):
            first = self.github.rest_get(ISSUE_7)
        with contextlib.chdir(b):
            second = self.github.rest_get(ISSUE_7)

        self.assertEqual((first.status, second.status), (200, 200), "两个目录里不给 cwd 地读，不许落到同一个键上")
        self.assertEqual(self.saved_keys(), sorted([f"cwd:{os.path.realpath(a)}|{ISSUE_7}",
                                                    f"cwd:{os.path.realpath(b)}|{ISSUE_7}"]))
        named = self.github.rest_get(ISSUE_7, cwd=a)
        self.assertEqual((named.status, named.from_cache), (304, True), "不给 cwd 和明给当前目录是同一个键")


class DirectoryTest(CacheCase):
    NEEDS = ("rest_get", "changed", "comments")

    def test_gh_runs_in_the_given_directory(self):
        where = self.tmp / "where.log"
        checkout = self.tmp / "some checkout"
        checkout.mkdir()
        # 记下自己在哪个目录里跑的 gh；问留言答一个空列表，别的答一张单。
        teller = self.one_off_gh(
            "#!/bin/sh\n"
            f"pwd -P >> {shlex.quote(str(where))}\n"
            'case "$*" in\n'
            f"  *comments*) printf '%s' {shlex.quote(reply_text(OK, (JSON_TYPE,), '[]'))} ;;\n"
            f"  *) printf '%s' {shlex.quote(reply_text(OK, (JSON_TYPE,), ONE_OFF_BODY))} ;;\n"
            "esac\n")
        with self.path(teller):
            self.github.rest_get(ISSUE_7, cwd=checkout)
            self.assertEqual(self.github.changed("issue", 7, cwd=checkout), ISSUE_7_UPDATED)
            self.assertEqual(self.github.comments("issue", 7, cwd=checkout), [])
        self.assertEqual(lines(where), [os.path.realpath(checkout)] * 3, "gh 按目录认仓库：cwd 要原样交给它")

    def test_changed_and_comments_read_the_given_repo(self):
        # 同 test_given_repo_is_the_one_read_not_the_one_gh_would_pick：这个世界里没有 o/s。
        self.assertIsNone(self.github.changed("issue", 7, repo=OTHER_REPO))
        with self.raises("not_found"):
            self.github.comments("issue", 7, repo=OTHER_REPO)
        self.assertEqual([path for path, _ in self.requests()],
                         ["repos/o/s/issues/7", "repos/o/s/issues/7/comments?per_page=100&page=1"])


# ---------------------------------------------------------------------------------------- 失败


class FailureTest(CacheCase):
    def cached_issue_7(self):
        """先好好读一次单 7，留下它的缓存文件；返回这时缓存目录的样子。"""
        self.github.rest_get(ISSUE_7, repo=REPO)
        snapshot = self.cache_snapshot()
        self.assertEqual(sorted(snapshot), [FILE_ISSUE_7])
        return snapshot

    def test_missing_issue_is_not_found(self):
        snapshot = self.cached_issue_7()
        with self.raises("not_found") as caught:
            self.github.rest_get("repos/{owner}/{repo}/issues/999", repo=REPO)
        result = caught.exception.result
        self.assertIsInstance(result, self.github.Result, "要带上 call 的结果")
        self.assertEqual((result.returncode, result.stderr), (1, "gh: Not Found (HTTP 404)\n"))
        self.assertEqual(self.http()[-1], 404)
        self.assertEqual(self.cache_snapshot(), snapshot, "404 不动缓存：不给 999 建文件，单 7 的文件照旧")

    def test_cached_resource_that_is_gone_is_not_found_and_keeps_its_file(self):
        snapshot = self.cached_issue_7()
        # 假 gh 指到另一个世界：那里没有 o/r，同一个键这回答 404。
        with self.elsewhere(), self.raises("not_found"):
            self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual(self.cache_snapshot(), snapshot)

    def test_exhausted_quota_is_rate_limited(self):
        snapshot = self.cached_issue_7()
        fg.set_quota(self.state, "core", remaining=0)
        with self.raises("rate_limited") as caught:
            self.github.rest_get(ISSUE_7, repo=REPO)
        self.assertEqual(self.http()[-1], 403)
        self.assertIsInstance(caught.exception.result, self.github.Result)
        self.assertEqual(caught.exception.result.returncode, 1)
        with self.raises("rate_limited"):
            self.github.rest_get(ISSUE_9, repo=REPO)
        self.assertEqual(self.cache_snapshot(), snapshot, "撞限额不动缓存")

    def test_server_error_is_failed(self):
        snapshot = self.cached_issue_7()
        with self.path(self.failing_500_gh()), self.raises("failed") as caught:
            self.github.rest_get(ISSUE_7, repo=REPO)
        result = caught.exception.result
        self.assertIsInstance(result, self.github.Result)
        self.assertEqual((result.returncode, result.stderr), (1, "gh: Server Error (HTTP 500)\n"))
        self.assertEqual(self.cache_snapshot(), snapshot, "500 不动缓存")

    def test_kind_follows_the_documented_order(self):
        forbidden = "HTTP/2.0 403 Forbidden"
        cases = [
            # 第 1 条：call 已经认出来的种类照用。没登录时真 gh 不出响应，只在标准错误里叫去登录。
            ("没登录，没有状态行", "", "To get started with GitHub CLI, please run:  gh auth login\n", 4, "auth"),
            # 第 2 条：call 认不出来（标准错误里没有那几句话），看状态码和额度头。
            ("401", reply_text("HTTP/2.0 401 Unauthorized", (JSON_TYPE,), '{"message":"Bad credentials"}'), "", 1,
             "auth"),
            ("404", reply_text("HTTP/2.0 404 Not Found", (JSON_TYPE,), '{"message":"Not Found"}'), "", 1,
             "not_found"),
            ("403 且额度头是 0", reply_text(forbidden, (JSON_TYPE, "X-Ratelimit-Remaining: 0"),
                                      '{"message":"Forbidden"}'), "gh: Forbidden (HTTP 403)\n", 1, "rate_limited"),
            # 第 3 条：其余都是 failed。
            ("403 但额度还有", reply_text(forbidden, (JSON_TYPE, "X-Ratelimit-Remaining: 4999"),
                                    '{"message":"Resource not accessible"}'),
             "gh: Resource not accessible (HTTP 403)\n", 1, "failed"),
            ("304 却没有缓存", reply_text("HTTP/2.0 304 Not Modified", ('Etag: W/"0f3a"',)), "gh: HTTP 304\n", 1,
             "failed"),
            ("认不出状态", "<html>502 Bad Gateway</html>\n", "", 1, "failed"),
        ]
        for name, stdout, stderr, code, kind in cases:
            with self.subTest(name):
                with self.path(self.answering_gh(stdout, stderr=stderr, code=code)), self.raises(kind) as caught:
                    self.github.rest_get(ISSUE_7, repo=REPO)
                result = caught.exception.result
                self.assertIsInstance(result, self.github.Result, "要带上 call 的结果")
                self.assertEqual((result.returncode, result.stderr), (code, stderr))
                self.assertEqual(self.cache_snapshot(), {}, "失败不写缓存")


# ---------------------------------------------------------------------------------------- 看改没改


class ChangedTest(CacheCase):
    NEEDS = ("rest_get", "changed")

    def test_changed_returns_updated_at_and_the_second_look_is_a_304(self):
        self.assertEqual(self.github.changed("issue", 7, repo=REPO), ISSUE_7_UPDATED)
        self.assertEqual(self.github.changed("issue", 7, repo=REPO), ISSUE_7_UPDATED, "304 时给上次的值")
        self.assertEqual([path for path, _ in self.requests()], [SENT_ISSUE_7, SENT_ISSUE_7])
        self.assertEqual(self.http(), [200, 304])
        self.assertEqual(fg.spent(self.state, "core"), 1)

    def test_changed_returns_the_new_value_after_an_update(self):
        self.assertEqual(self.github.changed("issue", 7, repo=REPO), ISSUE_7_UPDATED)
        fg.add_comment(self.state, 7, author="dave-demo", body="note 4", created_at="2026-11-05T12:00:00Z")
        self.assertEqual(self.github.changed("issue", 7, repo=REPO), "2026-11-05T12:00:00Z")
        self.assertEqual(self.github.changed("issue", 7, repo=REPO), "2026-11-05T12:00:00Z")
        self.assertEqual(self.http(), [200, 200, 304])

    def test_changed_reads_pulls_for_a_pull_request(self):
        self.assertEqual(self.github.changed("pull", 8, repo=REPO), PULL_8_UPDATED)
        self.assertEqual(self.requests(), [("repos/o/r/pulls/8", None)])

    def test_unknown_kind_is_invalid_and_starts_nothing(self):
        for kind in ("x", "pr", ""):
            with self.subTest(kind=kind), self.raises("invalid"):
                self.github.changed(kind, 1, repo=REPO)
        with self.raises("invalid"):
            self.github.changed("x", 1)
        self.assertEqual(fg.calls(self.state), [], "kind 不认识：不起 gh")

    def test_changed_is_none_when_github_answers_500(self):
        with self.path(self.failing_500_gh()):
            self.assertIsNone(self.github.changed("issue", 7, repo=REPO))
        self.assertTrue(lines(self.asked_log), "要真的问过那个答 500 的 gh")

    def test_changed_is_none_when_the_body_has_no_update_time(self):
        etag = 'Etag: W/"0f3a"'
        cases = [
            ("正文不是 JSON", "<html>oops</html>"),
            ("是 JSON 但不是一个对象", '["updated_at"]'),
            ("没有 updated_at", '{"number":7,"title":"Seven"}'),
            ("updated_at 是 null", '{"number":7,"title":"Seven","updated_at":null}'),
        ]
        for name, body in cases:
            with self.subTest(name):
                with self.path(self.answering_gh(reply_text(OK, (JSON_TYPE, etag), body))):
                    self.assertIsNone(self.github.changed("issue", 7, repo=REPO))

    def test_changed_is_none_when_the_read_fails_at_github(self):
        self.assertIsNone(self.github.changed("issue", 999, repo=REPO), "404")
        fg.set_quota(self.state, "core", remaining=0)
        self.assertIsNone(self.github.changed("issue", 7, repo=REPO), "撞限额")
        self.assertEqual(self.http(), [404, 403])

    def test_changed_lets_missing_and_readonly_through(self):
        # PATH 里不能真的没有 gh：守卫找不到就当成在起真程序。坏解释器的 gh 起不来，call 抛 missing。
        broken = self.one_off_gh("#!/nonexistent/interpreter\n")
        with self.path(broken), self.raises("missing"):
            self.github.changed("issue", 7, repo=REPO)

        refusal = readonly.ReadOnlyRefused("readonly: refused gh api")
        with mock.patch.object(readonly, "check_exec", side_effect=refusal), self.raises("readonly"):
            self.github.changed("issue", 7, repo=REPO)
        self.assertEqual(fg.calls(self.state), [])


# ---------------------------------------------------------------------------------------- 读留言


class CommentsTest(CacheCase):
    NEEDS = ("rest_get", "comments", "_comment_from_rest")

    def test_comments_have_the_shape_gh_json_gives(self):
        got = self.github.comments("issue", 7, repo=REPO)
        asked = self.requests()

        self.assertEqual(len(got), 3)
        for comment in got:
            self.assertEqual(set(comment), SIX)
        self.assertEqual([c["body"] for c in got], ["note 1", "note 2", "note 3\nsecond line"], "次序照 GitHub 给的")
        self.assertEqual([c["author"] for c in got], [{"login": "o"}, {"login": "bob-demo"}, {"login": "carol-demo"}])
        self.assertEqual([c["authorAssociation"] for c in got], ["OWNER", "NONE", "NONE"])
        self.assertEqual([c["createdAt"] for c in got],
                         ["2026-11-02T00:00:01Z", "2026-11-02T00:00:02Z", "2026-11-02T00:00:03Z"])
        self.assertEqual(asked, [("repos/o/r/issues/7/comments?per_page=100&page=1", None)])

        # id 是那条留言的 node_id，不是 REST 的纯数字 id：接力拿它记「这条留言处理过没有」。
        rest = self.fake_json("api", "repos/o/r/issues/7/comments")
        self.assertEqual([c["id"] for c in got], [item["node_id"] for item in rest])
        for comment, item in zip(got, rest):
            self.assertIsInstance(comment["id"], str)
            self.assertNotEqual(comment["id"], str(item["id"]))

        # 同一张单再用今天的读法读一遍：两边每条的这六个键的值相等。
        viewed = self.fake_json("issue", "view", "7", "--json", "comments")["comments"]
        self.assertEqual(got, six(viewed))

    def test_pull_request_comments_come_from_the_issues_path(self):
        got = self.github.comments("pull", 8, repo=REPO)
        asked = self.requests()

        self.assertEqual([c["body"] for c in got], ["pr note 1", "pr note 2"])
        self.assertEqual(asked, [("repos/o/r/issues/8/comments?per_page=100&page=1", None)],
                         "合并请求的留言也在 issues/<编号>/comments 下")
        viewed = self.fake_json("pr", "view", "8", "--json", "comments")["comments"]
        self.assertEqual(got, six(viewed))

    def test_comment_from_rest_takes_the_six_fields(self):
        self.assertEqual([self.github._comment_from_rest(item) for item in REST_COMMENTS], [
            {
                "id": "IC_kwDOFAKE3001",
                "author": {"login": "bob-demo"},
                "authorAssociation": "CONTRIBUTOR",
                "body": "note 2",
                "createdAt": "2026-11-02T00:00:02Z",
                "url": "https://github.com/o/r/issues/7#issuecomment-3001",
            },
            {
                "id": "IC_kwDOFAKE3002",
                "author": {"login": ""},
                "authorAssociation": "NONE",
                "body": "from an account that is gone",
                "createdAt": "2026-11-02T00:00:03Z",
                "url": "https://github.com/o/r/issues/7#issuecomment-3002",
            },
        ])

    def test_issue_without_comments_is_an_empty_list_after_one_page(self):
        self.assertEqual(self.github.comments("issue", 9, repo=REPO), [])
        self.assertEqual(self.requests(), [("repos/o/r/issues/9/comments?per_page=100&page=1", None)])

    def test_second_read_of_comments_is_a_304_with_the_same_comments(self):
        first = self.github.comments("issue", 7, repo=REPO)
        second = self.github.comments("issue", 7, repo=REPO)
        self.assertEqual(second, first)
        self.assertEqual([c["body"] for c in second], ["note 1", "note 2", "note 3\nsecond line"])
        self.assertEqual(self.http(), [200, 304])
        self.assertEqual(fg.spent(self.state, "core"), 1)

    def test_comments_raise_when_a_read_fails(self):
        with self.raises("not_found"):
            self.github.comments("issue", 999, repo=REPO)
        fg.set_quota(self.state, "core", remaining=0)
        with self.raises("rate_limited"):
            self.github.comments("issue", 7, repo=REPO)

    def test_comments_print_nothing_and_log_nothing(self):
        out, err = io.StringIO(), io.StringIO()
        with self.assertNoLogs(level=logging.DEBUG), contextlib.redirect_stdout(out), contextlib.redirect_stderr(err):
            self.assertEqual(len(self.github.comments("issue", 7, repo=REPO)), 3)
            self.assertEqual(len(self.github.comments("issue", 7, repo=REPO)), 3)
        self.assertEqual((out.getvalue(), err.getvalue()), ("", ""), "留言正文不打印、不记日志")

    def test_unknown_kind_is_invalid_and_starts_nothing(self):
        for kind in ("x", "pr", ""):
            with self.subTest(kind=kind), self.raises("invalid"):
                self.github.comments(kind, 1, repo=REPO)
        self.assertEqual(fg.calls(self.state), [], "kind 不支持：不起 gh")

    def test_comments_raise_failed_when_body_is_not_a_json_list(self):
        for body in ("<html>oops</html>", '{"comments": []}'):
            with self.subTest(body=body):
                with self.path(self.answering_gh(reply_text(OK, (JSON_TYPE,), body))), self.raises("failed"):
                    self.github.comments("issue", 7, repo=REPO)

    def test_exact_100_comments_reads_empty_second_page_and_caches_both(self):
        for index in range(1, 101):
            fg.add_comment(self.state, 9, author="bob-demo", body=f"item {index}", created_at=1796200000 + index)
        got = self.github.comments("issue", 9, repo=REPO)
        self.assertEqual(len(got), 100)
        self.assertEqual([c["body"] for c in got], [f"item {index}" for index in range(1, 101)])
        self.assertEqual(
            self.requests(),
            [
                ("repos/o/r/issues/9/comments?per_page=100&page=1", None),
                ("repos/o/r/issues/9/comments?per_page=100&page=2", None),
            ],
        )
        self.assertEqual(self.http(), [200, 200])

        again = self.github.comments("issue", 9, repo=REPO)
        self.assertEqual(again, got)
        self.assertEqual(self.http()[2:], [304, 304])
        self.assertEqual(fg.spent(self.state, "core"), 2)


class CommentPagesTest(CacheCase):
    NEEDS = ("rest_get", "comments")

    PAGES = [f"repos/o/r/issues/9/comments?per_page=100&page={page}" for page in (1, 2, 3)]

    def setUp(self):
        super().setUp()
        # 单 9 上 230 条留言，一秒一条：note 1 到 note 230。
        for index in range(1, 231):
            fg.add_comment(self.state, 9, author="bob-demo" if index % 2 else "carol-demo", body=f"note {index}",
                           created_at=1796200000 + index)
        self.bodies = [f"note {index}" for index in range(1, 231)]

    def test_230_comments_are_read_in_three_pages_and_cost_nothing_the_second_time(self):
        got = self.github.comments("issue", 9, repo=REPO)
        self.assertEqual(len(got), 230)
        self.assertEqual([c["body"] for c in got], self.bodies, "次序不乱")
        self.assertEqual(len({c["id"] for c in got}), 230)
        self.assertEqual(self.requests(), [(page, None) for page in self.PAGES], "230 条读 3 页")
        self.assertEqual(self.http(), [200, 200, 200])
        self.assertEqual(fg.spent(self.state, "core"), 3)

        again = self.github.comments("issue", 9, repo=REPO)
        self.assertEqual(again, got)
        self.assertEqual([path for path, _ in self.requests()[3:]], self.PAGES)
        self.assertEqual(self.http()[3:], [304, 304, 304], "再读一次，3 页都是 304")
        self.assertEqual(fg.spent(self.state, "core"), 3, "额度没有增加")

    def test_only_the_page_that_changed_is_paid_for(self):
        self.github.comments("issue", 9, repo=REPO)
        fg.add_comment(self.state, 9, author="dave-demo", body="note 231", created_at=1796200000 + 231)

        got = self.github.comments("issue", 9, repo=REPO)
        self.assertEqual([c["body"] for c in got], [*self.bodies, "note 231"])
        self.assertEqual(self.http()[3:], [304, 304, 200], "每页各自缓存：前两页没变，只有第三页重读")
        self.assertEqual(fg.spent(self.state, "core"), 4)

    def test_a_page_that_fails_fails_the_whole_read(self):
        fg.set_quota(self.state, "core", remaining=2)
        with self.raises("rate_limited"):
            self.github.comments("issue", 9, repo=REPO)
        self.assertEqual(self.http(), [200, 200, 403], "第三页撞限额：照抛，不拿前两页的 200 条充数")


class ConditionalChangesTest(CacheCase):
    NEEDS = ("rest_get", "conditional_get", "recent_changes")

    def test_recent_changes_returns_issues_pulls_labels_and_uses_zero_quota_on_304(self):
        fg.add_issue(self.state, 21, title="bug report", state="OPEN", labels=("bug", "p1"))
        fg.add_pr(self.state, 22, title="feat pr", state="OPEN", head_ref="feat", head_sha=HEAD)

        first = self.github.recent_changes(repo=REPO, state="all")
        self.assertEqual((first.status, first.not_modified, first.from_cache), (200, False, False))
        self.assertTrue(first.etag)
        items_by_num = {item["number"]: item for item in first.items}
        self.assertEqual((items_by_num[21]["kind"], items_by_num[22]["kind"]), ("issue", "pull"))
        self.assertTrue({"bug", "p1"} <= set(first.labels))
        self.assertEqual(fg.spent(self.state, "core"), 1)

        second = self.github.recent_changes(repo=REPO, state="all")
        self.assertEqual((second.status, second.not_modified, second.from_cache), (304, True, True))
        self.assertEqual(second.etag, first.etag)
        self.assertEqual(second.body, first.body)
        self.assertEqual(second.items, first.items)
        self.assertEqual(fg.spent(self.state, "core"), 1, "HTTP 304 零 REST 配额消耗且保留全部缓存字段")

        only_pulls = self.github.recent_changes(repo=REPO, state="all", kind="pulls")
        self.assertEqual([item["number"] for item in only_pulls.items], [22, 8])
        self.assertTrue(only_pulls.not_modified)
        self.assertEqual(fg.spent(self.state, "core"), 1)


if __name__ == "__main__":
    unittest.main()
