"""定期巡查公开仓库在 GitHub 网页这一面（#7）：tools/public_audit.py。只写验收和不变式。

工具怎么跑
- 每次跑都建一个临时检出：git 仓库，`origin` 是 https://github.com/example-org/example-repo.git；检出里的
  tools/public_audit.py、skills/lead/scripts/privacy_scan.py、config/public-repo-expect.json 拷到同样的位置。
  在它的根下跑 `python3 -I tools/public_audit.py`，不带参数；查哪个仓库由工具自己从检出得出。
- 期望文件用检出里真的那份，只把顶层的 `accounts`（账号名的列表）换成样例里的两个账号，其余原样。
  所以真的那份要写着单子第 5 项的全部期望：样例的设置照 2026-12-03 人手查的结果生成，逐项改坏时靠它报出来。
- 名单用环境变量 PRIVACY_TERMS 注入虚构的；HOME 是空的临时目录。
- `gh` 是替身：子进程的 PATH 最前面是一个临时目录，里面那个叫 `gh` 的文件读本地样例作答，不联网。
  工具按名字起 `gh` 即可（PATH 就是注入可执行文件位置的那个环境变量）。

输出只认这些，其余写法不限
- 逐项一行，带「通过」或「有问题」。全部正常时至少五行「通过」（强推、历史版本、附件、设置、账号），没有「有问题」；
  仓库公开还是私有打印「公开」或「私有」。
- 「在哪」要能定位到那一条：工单和合并请求是 `#<编号>` 或网页地址；评论、评审、代码行评论、提交上的评论是它的
  网页地址（url）、数字编号（databaseId）或节点编号（id）之一。
- 第几版写成「第 N 版」，最初那一版是第 1 版；类别用隐私扫描打印的类别名（project、account、machine……）。
- 已删掉的旧版本计在带「已删的版本」的那一行里。
- 设置不一致的那一项要点名：用单子里的叫法（密钥扫描、推送保护、默认权限、批准、发言限制、讨论区）或接口里的键名；
  变量和分支用它们自己的名字。
- 期望文件之外的账号打印账号名；强推打印引用名和被顶掉的提交号（至少前 7 位）；对不上账号的提交打印提交号。
- 查不全（退出 2）时，带「通过」的行要比全部正常时少：没查到的那一项不能照样报通过。

替身 gh 认什么（照真的 gh 和 GitHub 的行为做；用了它不认的调用，那条测试直接失败并打印是哪一次调用）
- `gh api <接口>`：-X/--method、-f、-F（true、false、null、整数会转类型，`@文件` 读文件）、-H、-i、--paginate、
  --slurp、--input、--hostname、--cache、--silent；--jq 只认 `.a.b` 这种取字段的写法，--template 不认。
  和真的一样：带了 -f 或 -F 又没写 `-X GET` 就是 POST（只读的工具不该发）；`--paginate` 把各页的数组并成一个，
  对象则一页接一页打印，`--slurp` 把各页包成一个数组。
- REST 只有单子「真实数据的样子」点名的接口：`repos/<仓库>`、`…/actions/permissions/workflow`、`…/actions/variables`
  （和 `…/actions/variables/<名字>`）、`…/branches`（和 `…/branches/<分支>`、`…/branches/<分支>/protection`）、
  `…/interaction-limits`、`…/activity`、`…/commits`。`activity` 用游标翻页（`after`），`page` 不起作用；其余按
  `per_page`、`page` 翻页。接口里的 `{owner}`、`{repo}` 会填上。
- 内容（工单、合并请求、评论、评审、代码行评论、提交上的评论、历史版本、时间线）只能从 `gh api graphql` 读：
  `repository(owner:, name:)` 下的 `issues`、`pullRequests`、`commitComments`、`issue(number:)`、`pullRequest(number:)`、
  `issueOrPullRequest(number:)`，以及 `node(id:)`、`nodes(ids:)`、`rateLimit`、`viewer`。工单和合并请求有 `comments`、
  `userContentEdits`、`timelineItems(itemTypes:)`；合并请求另有 `reviews`（评审下有 `comments`）和 `reviewThreads`
  （下有 `comments`）。认变量、别名、片段、`... on 类型`、`@include`、`@skip`。
  和 GitHub 一样：每个连接必须带 `first`（不超过 100），一次查询的节点总数不超过 500,000，变量类型不对、字段不存在
  都报错。只认 `first`、`after` 往后翻，不认 `last`、`before`。带 `--paginate` 时照 gh 的做法，只跟第一个 `pageInfo`。
  另照 GitHub 2025-09 起的资源限额（大的 `first` 叠着几层连接、一次取太多对象时报错）：一次查询实际取回的节点
  （各连接这一页 `nodes` 的条数之和）超过 RESOURCE_LIMIT 时，整次报 `Resource limits for this query exceeded.`，
  gh 退出 1。GitHub 没公布这个数，替身按样例的规模缩小；它数的是这一页真取回来的，不是 `first` 乘出来的上限。
- `gh repo view --json <字段>`：nameWithOwner、name、owner、url、visibility、isPrivate、hasDiscussionsEnabled、
  defaultBranchRef、id。
"""

import ast
import base64
import hashlib
import itertools
import json
import os
import re
import shlex
import shutil
import subprocess
import sys
import tempfile
import unittest
import urllib.parse
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
TOOL = ROOT / "tools" / "public_audit.py"
SCANNER = ROOT / "skills" / "lead" / "scripts" / "privacy_scan.py"
EXPECT = ROOT / "config" / "public-repo-expect.json"

# 上限放宽：结论不取决于机器快慢。
TIMEOUT = 300
# 钩子里 git 会设的变量；测试在钩子里跑时不能带给自己建的仓库（tools/check-fast.sh 第 11 行同一组）。
GIT_HOOK_VARS = ("GIT_DIR", "GIT_WORK_TREE", "GIT_INDEX_FILE", "GIT_PREFIX", "GIT_COMMON_DIR",
                 "GIT_OBJECT_DIRECTORY", "GIT_ALTERNATE_OBJECT_DIRECTORIES")

OWNER, REPO = "example-org", "example-repo"
SLUG = f"{OWNER}/{REPO}"
WEB = f"https://github.com/{SLUG}"
API = f"https://api.github.com/repos/{SLUG}"
# 期望文件里列的两个账号，和一个不在里面的。
ALICE, BOB = "sample-owner", "sample-dev"
OUTSIDER = "passerby-4417"

# 虚构名单：三类各有词，都是编出来的。
TERM_PROJECT = "Zephyrwick"
TERM_ACCOUNT = "quillfeather"
TERM_MACHINE = "brindlehost"
FAKE_TERMS = {
    "project": [{"term": TERM_PROJECT}, {"term": "Thornbury Ledger"}],
    "account": [{"term": TERM_ACCOUNT}],
    "machine": [{"term": TERM_MACHINE}],
}
ALL_TERMS = (TERM_PROJECT, "Thornbury Ledger", TERM_ACCOUNT, TERM_MACHINE)

# 已删掉的旧版本：记录还在，内容为空（GitHub 给 null；空串也算），带删除时间。
GONE_NULL = ("gone", None)
GONE_EMPTY = ("gone", "")


# ══════════════════════════════════════════════════════════════════════
# 样例：一个仓库在 GitHub 上的样子，全部在这里程序生成
# ══════════════════════════════════════════════════════════════════════

_seq = itertools.count(1)


def _n():
    return next(_seq)


def _ts(n):
    moment = datetime(2026, 9, 1, 8, 0, tzinfo=timezone.utc) + timedelta(minutes=7 * n)
    return moment.strftime("%Y-%m-%dT%H:%M:%SZ")


def iso_in(days):
    """从现在往后推这么多天的时间，GitHub 的写法。"""
    return (datetime.now(timezone.utc) + timedelta(days=days)).strftime("%Y-%m-%dT%H:%M:%SZ")


def sha_of(label):
    return hashlib.sha1(label.encode("utf-8")).hexdigest()


def actor(login):
    return {"__typename": "User", "login": login, "url": f"https://github.com/{login}"} if login else None


def rest_user(login):
    if not login:
        return None
    return {"login": login, "id": 4400000 + len(login), "node_id": f"U_ex{len(login):04d}", "type": "User",
            "site_admin": False, "html_url": f"https://github.com/{login}"}


def set_versions(node, versions, editor=None):
    """把一条内容换成这几版（从最初到现在）。记录是新的在前；没改过的内容没有记录，只有正文本身。"""
    editor = editor or (node.get("author") or {}).get("login") or ALICE
    records = []
    if len(versions) > 1:
        for version in versions:
            n = _n()
            gone = version in (GONE_NULL, GONE_EMPTY)
            records.append({
                "__typename": "UserContentEdit", "id": f"UCE_ex{n:06d}", "createdAt": _ts(n), "editedAt": _ts(n),
                "updatedAt": _ts(n), "deletedAt": _ts(_n()) if gone else None,
                "deletedBy": actor(editor) if gone else None, "editor": actor(editor),
                "diff": version[1] if gone else version,
            })
    node.update(body=versions[-1], userContentEdits=records[::-1], includesCreatedEdit=bool(records),
                lastEditedAt=records[-1]["editedAt"] if records else None, editor=actor(editor) if records else None)
    return node


def _content(typename, prefix, author, versions, **extra):
    n = _n()
    node = {"__typename": typename, "id": f"{prefix}_ex{n:06d}", "databaseId": 910000000 + n, "author": actor(author),
            "createdAt": _ts(n), "updatedAt": _ts(n), **extra}
    return set_versions(node, versions, author)


def issue(number, title, author, versions, state="OPEN", comments=(), timeline=()):
    return _content("Issue", "I", author, versions, number=number, title=title, state=state, closed=state != "OPEN",
                    url=f"{WEB}/issues/{number}", comments=list(comments), timelineItems=list(timeline))


def pull(number, title, author, versions, state="MERGED", comments=(), reviews=(), timeline=()):
    return _content("PullRequest", "PR", author, versions, number=number, title=title, state=state,
                    closed=state != "OPEN", merged=state == "MERGED", isDraft=False, baseRefName="dev",
                    headRefName="issue-12-poll-interval", url=f"{WEB}/pull/{number}", comments=list(comments),
                    reviews=list(reviews), timelineItems=list(timeline))


def comment(author, versions):
    return _content("IssueComment", "IC", author, versions, url="")


def review(author, versions, state="COMMENTED", comments=()):
    return _content("PullRequestReview", "PRR", author, versions, state=state, url="", comments=list(comments))


def review_comment(author, versions, path="jobs/poll.py"):
    return _content("PullRequestReviewComment", "PRRC", author, versions, path=path, outdated=False, url="")


def commit_comment(sha, author, versions):
    return _content("CommitComment", "CC", author, versions, path=None, position=None, url="",
                    commit={"__typename": "Commit", "id": f"C_{sha[:12]}", "oid": sha, "abbreviatedOid": sha[:7],
                            "url": f"{WEB}/commit/{sha}"})


def renamed(who, previous, current):
    n = _n()
    return {"__typename": "RenamedTitleEvent", "id": f"RTE_ex{n:06d}", "createdAt": _ts(n), "actor": actor(who),
            "previousTitle": previous, "currentTitle": current}


def closed_event(who):
    n = _n()
    return {"__typename": "ClosedEvent", "id": f"CE_ex{n:06d}", "createdAt": _ts(n), "actor": actor(who)}


def commit(label, message, author=ALICE, committer=ALICE):
    n = _n()
    sha = sha_of(label)

    def person(login):
        return {"name": login or "Unlinked Author", "email": f"{4400000 + n}+{login or 'unlinked'}@users.noreply.github.com",
                "date": _ts(n)}

    return {"sha": sha, "node_id": f"C_ex{n:06d}",
            "commit": {"author": person(author), "committer": person(committer), "message": message,
                       "tree": {"sha": sha_of("tree " + label)}, "comment_count": 0,
                       "verification": {"verified": False, "reason": "unsigned", "signature": None, "payload": None}},
            "url": f"{API}/commits/{sha}", "html_url": f"{WEB}/commit/{sha}", "author": rest_user(author),
            "committer": rest_user(committer), "parents": []}


def set_person(row, role, login):
    """把一个提交的作者（author）或提交人（committer）换成这个账号；None 是对不上任何账号。"""
    row[role] = rest_user(login)
    row["commit"][role]["name"] = login or "Unlinked Author"


def activity(kind, ref, who, before, after):
    n = _n()
    return {"id": 53000000000 + n, "node_id": f"PSH_ex{n:06d}", "before": before, "after": after, "ref": ref,
            "timestamp": _ts(n), "activity_type": kind, "actor": rest_user(who)}


def branch_of(world, name):
    return next(item for item in world["branches"] if item["name"] == name)


ISSUE_A_BODY = """看板每 5 秒轮询一次，窗口多的时候处理器一直是满的。

希望间隔可以在设置里改，默认保持 5 秒。

- [ ] 设置项和默认值
- [ ] 文档里补一段说明
"""
ISSUE_B_FIRST = """导出页面在 390 宽的屏幕上，表格最后一列被挤到下一行。

复现办法：打开导出页，把窗口缩到手机宽度。
"""
ISSUE_B_NOW = ISSUE_B_FIRST + f"""
补充：只有列数超过 6 列时才会这样，背景见 {WEB}/blob/main/docs/setup.md 里讲导出的那一节。
"""
PULL_BODY = """把轮询间隔挪进设置，默认 5 秒，范围 1 到 60 秒。

Closes #12

本机跑过和这次改动相关的测试，都是绿的。
"""


def base_world():
    """全部正常的样例。设置照 2026-12-03 人手查这个仓库的结果：强推 0 条，附件 0 个，密钥扫描和推送保护开着，
    默认权限只读，仓库变量为空，main、dev 有保护，发言限制「仅协作者」，离到期还有半年，讨论区关着。"""
    rows = [
        commit("base-1", "Initial commit"),
        commit("base-2", "导出页补上列宽设置", BOB, BOB),
        commit("base-3", "Merge pull request #9 from example-org/export-widths", BOB, ALICE),
        commit("base-4", "轮询改成读设置里的间隔", BOB, BOB),
        commit("base-5", "设置页加上间隔的输入框", ALICE, ALICE),
        commit("base-6", "间隔限制在 1 到 60 秒", BOB, BOB),
        commit("base-7", "补间隔上下限的测试", BOB, BOB),
    ]
    main, dev, feature = rows[:3], rows[:5], rows
    comment_plan = comment(BOB, ["这一条我来做，周四前给出合并请求。"])
    comment_bounds = comment(ALICE, ["默认值先不动，另外要有上限，避免有人填得太大。",
                                     "默认值先不动。另外要有下限 1 秒和上限 60 秒，避免有人填成 0。"])
    comment_width = comment(ALICE, ["列宽我查过了，是固定宽度写死的，改成按内容收缩就行。"])
    issue_a = issue(12, "看板轮询间隔可以配置", ALICE, [ISSUE_A_BODY], state="CLOSED",
                    comments=[comment_plan, comment_bounds],
                    timeline=[renamed(ALICE, "轮询太频繁", "看板轮询间隔可以配置"), closed_event(ALICE)])
    issue_b = issue(19, "导出页面在窄屏上换行不对", BOB, [ISSUE_B_FIRST, ISSUE_B_NOW], comments=[comment_width])
    approve = review(ALICE, ["整体可以。上限那里少了一条测试。", "整体可以。上限那里少了一条测试，补上以后再合并。"],
                     state="APPROVED",
                     comments=[review_comment(ALICE, ["这里的 60 建议提成常量，和设置页的校验共用一个值。"])])
    inline_only = review(ALICE, [""], comments=[review_comment(ALICE, ["这一行的日志级别用 debug 就够了。"],
                                                               path="web/views.py")])
    pull_a = pull(23, "轮询间隔改成可配置", BOB, [PULL_BODY],
                  comments=[comment(ALICE, ["合并之前把文档那一段也补上，其余我这边都看过了。"])],
                  reviews=[approve, inline_only],
                  timeline=[renamed(BOB, "轮询间隔可配置（草稿）", "轮询间隔改成可配置")])
    return {
        "repo": {"owner": OWNER, "name": REPO, "id": "R_ex000001", "databaseId": 480001, "default_branch": "main",
                 "visibility": "public", "has_discussions": False, "secret_scanning": "enabled",
                 "secret_scanning_push_protection": "enabled"},
        "viewer": ALICE,
        "workflow": {"default_workflow_permissions": "read", "can_approve_pull_request_reviews": False},
        "variables": [],
        "branches": [
            {"name": "dev", "protected": True, "commits": dev[::-1]},
            {"name": "issue-12-poll-interval", "protected": False, "commits": feature[::-1]},
            {"name": "main", "protected": True, "commits": main[::-1]},
        ],
        "interaction_limits": {"limit": "collaborators_only", "origin": "repository", "expires_at": iso_in(182)},
        # 新的在前，和接口默认的顺序一样。
        "activity": [
            activity("pr_merge", "refs/heads/dev", ALICE, rows[2]["sha"], rows[4]["sha"]),
            activity("push", "refs/heads/issue-12-poll-interval", BOB, rows[5]["sha"], rows[6]["sha"]),
            activity("branch_creation", "refs/heads/issue-12-poll-interval", BOB, "0" * 40, rows[5]["sha"]),
            activity("branch_creation", "refs/heads/dev", ALICE, "0" * 40, rows[2]["sha"]),
        ],
        "issues": [issue_a, issue_b],
        "pullRequests": [pull_a],
        "commitComments": [
            commit_comment(rows[1]["sha"], ALICE, ["这个提交之后导出的列顺序变了，发版说明里要提一句。"]),
            commit_comment(rows[3]["sha"], BOB, ["回退这一行会更稳妥。", "回退这一行会更稳妥，等下一版再一起改。"]),
        ],
        "faults": [],
    }


def finalize(world):
    """补上要靠上下文才知道的东西：评论和评审的网页地址、合并请求的 reviewThreads、提交的父提交。可以重复调。"""
    for item in world["issues"] + world["pullRequests"]:
        for row in item["comments"]:
            row["url"] = f"{item['url']}#issuecomment-{row['databaseId']}"
    for item in world["pullRequests"]:
        threads = []
        for row in item["reviews"]:
            row["url"] = f"{item['url']}#pullrequestreview-{row['databaseId']}"
            for inner in row["comments"]:
                inner["url"] = f"{item['url']}#discussion_r{inner['databaseId']}"
                threads.append({"__typename": "PullRequestReviewThread", "id": f"PRRT_{inner['id']}",
                                "isResolved": False, "isOutdated": False, "path": inner["path"], "comments": [inner]})
        item["reviewThreads"] = threads
    for row in world["commitComments"]:
        row["url"] = f"{WEB}/commit/{row['commit']['oid']}#commitcomment-{row['databaseId']}"
    for item in world["branches"]:
        for newer, older in zip(item["commits"], item["commits"][1:]):
            newer["parents"] = [{"sha": older["sha"], "url": older["url"], "html_url": older["html_url"]}]
    return world


def texts_of(world):
    """样例里所有内容的原文：现在的正文和每一版历史。"""
    found = []

    def walk(value):
        if isinstance(value, dict):
            for key, item in value.items():
                if key in ("body", "diff") and isinstance(item, str):
                    found.append(item)
                else:
                    walk(item)
        elif isinstance(value, list):
            for item in value:
                walk(item)

    walk([world["issues"], world["pullRequests"], world["commitComments"]])
    return found


def dirty(term=TERM_PROJECT):
    return f"上线之前先和 {term} 那边把接口对一遍，再定发布的时间。"


CLEAN_REPLACEMENT = "上线之前先把接口对一遍，再定发布的时间。"


# ══════════════════════════════════════════════════════════════════════
# 替身 gh：本文件带 --fake-gh 运行时就是它（临时目录里的 `gh` 是一行转到这里的外壳）
# ══════════════════════════════════════════════════════════════════════

class Unsupported(Exception):
    """工具用了替身不认的调用。"""


class Reply(Exception):
    """提前结束这一次调用：标准输出、标准错误和退出码。"""

    def __init__(self, code, stdout="", stderr=""):
        super().__init__(stderr)
        self.code, self.stdout, self.stderr = code, stdout, stderr


class GqlError(Exception):
    def __init__(self, message, kind=None):
        super().__init__(message)
        self.message, self.kind = message, kind


ABSENT = object()
NO_DEFAULT = object()
NODE_LIMIT = 500000
# 一次查询实际取回的节点上限（见文件开头）。全部正常的样例和 PagingTest 的样例每页都远低于它。
RESOURCE_LIMIT = 400
RESOURCE_LIMIT_MESSAGE = "Resource limits for this query exceeded."
# `... on 类型` 写的是接口或联合时，哪些类型算数。
ABSTRACT_TYPES = {
    "Comment": {"Issue", "PullRequest", "IssueComment", "PullRequestReview", "PullRequestReviewComment", "CommitComment"},
    "UpdatableComment": {"Issue", "PullRequest", "IssueComment", "PullRequestReview", "PullRequestReviewComment",
                         "CommitComment"},
    "Updatable": {"Issue", "PullRequest", "IssueComment", "PullRequestReview", "PullRequestReviewComment",
                  "CommitComment"},
    "Deletable": {"Issue", "IssueComment", "PullRequestReview", "PullRequestReviewComment", "CommitComment"},
    "Reactable": {"Issue", "PullRequest", "IssueComment", "PullRequestReview", "PullRequestReviewComment",
                  "CommitComment"},
    "RepositoryNode": {"Issue", "PullRequest", "IssueComment", "PullRequestReview", "PullRequestReviewComment",
                       "CommitComment"},
    "Minimizable": {"IssueComment", "PullRequestReviewComment", "CommitComment"},
    "Closable": {"Issue", "PullRequest"},
    "IssueOrPullRequest": {"Issue", "PullRequest"},
    "UniformResourceLocatable": {"Issue", "PullRequest", "Repository", "PullRequestReview", "User", "Commit",
                                 "ClosedEvent"},
    "Actor": {"User", "Bot", "Organization", "Mannequin"},
}
TIMELINE_TYPES = {"RENAMED_TITLE_EVENT": "RenamedTitleEvent", "CLOSED_EVENT": "ClosedEvent",
                  "ISSUE_COMMENT": "IssueComment", "PULL_REQUEST_REVIEW": "PullRequestReview"}
CONNECTION_ARGS = {"first", "after", "last", "before", "states", "orderBy", "itemTypes"}

_GQL_TOKEN = re.compile(r'''
    (?P<skip>[\s,﻿]+|\#[^\n]*)
  | (?P<spread>\.\.\.)
  | (?P<block>"""(?:[^"\\]|\\.|"(?!""))*""")
  | (?P<string>"(?:[^"\\\n]|\\.)*")
  | (?P<number>-?\d+(?:\.\d+)?(?:[eE][+-]?\d+)?)
  | (?P<name>[_A-Za-z][_0-9A-Za-z]*)
  | (?P<punct>[!$():=@\[\]{}|&])
''', re.VERBOSE)


def gql_tokens(text):
    tokens, position = [], 0
    while position < len(text):
        match = _GQL_TOKEN.match(text, position)
        if match is None:
            raise GqlError(f"Parse error near {text[position:position + 12]!r}")
        position = match.end()
        if match.lastgroup != "skip":
            tokens.append((match.lastgroup, match[0]))
    return tokens


class GqlParser:
    """GraphQL 查询的语法：操作、变量定义、字段、别名、参数、指令、片段。"""

    def __init__(self, text):
        self.tokens = gql_tokens(text)
        self.position = 0

    def peek(self):
        return self.tokens[self.position] if self.position < len(self.tokens) else ("eof", "")

    def take(self, kind=None, text=None):
        token = self.peek()
        if (kind is not None and token[0] != kind) or (text is not None and token[1] != text):
            raise GqlError(f"Parse error on {token[1]!r}")
        self.position += 1
        return token[1]

    def at(self, text):
        return self.peek() in (("punct", text), ("spread", text))

    def document(self):
        operations, fragments = [], {}
        while self.peek()[0] != "eof":
            if self.at("{"):
                operations.append({"type": "query", "name": None, "variables": [], "selections": self.selection_set()})
            elif self.peek() == ("name", "fragment"):
                self.take()
                name = self.take("name")
                self.take("name", "on")
                on = self.take("name")
                self.directives()
                fragments[name] = {"on": on, "selections": self.selection_set()}
            else:
                kind = self.take("name")
                if kind not in ("query", "mutation", "subscription"):
                    raise GqlError(f"Parse error on {kind!r}")
                name = self.take("name") if self.peek()[0] == "name" else None
                variables = self.variable_definitions() if self.at("(") else []
                self.directives()
                operations.append({"type": kind, "name": name, "variables": variables,
                                   "selections": self.selection_set()})
        if not operations:
            raise GqlError("A query attribute must be specified and must be a string.")
        return operations, fragments

    def variable_definitions(self):
        self.take("punct", "(")
        found = []
        while not self.at(")"):
            self.take("punct", "$")
            name = self.take("name")
            self.take("punct", ":")
            kind = self.type_ref()
            default = NO_DEFAULT
            if self.at("="):
                self.take()
                default = self.value()
            self.directives()
            found.append({"name": name, "type": kind, "default": default})
        self.take("punct", ")")
        return found

    def type_ref(self):
        if self.at("["):
            self.take()
            kind = ("list", self.type_ref())
            self.take("punct", "]")
        else:
            kind = ("named", self.take("name"))
        if self.at("!"):
            self.take()
            kind = ("nonnull", kind)
        return kind

    def selection_set(self):
        self.take("punct", "{")
        found = []
        while not self.at("}"):
            if self.at("..."):
                self.take()
                if self.peek()[0] == "name" and self.peek()[1] != "on":
                    found.append({"kind": "spread", "name": self.take("name"), "directives": self.directives()})
                    continue
                on = None
                if self.peek() == ("name", "on"):
                    self.take()
                    on = self.take("name")
                found.append({"kind": "inline", "on": on, "directives": self.directives(),
                              "selections": self.selection_set()})
                continue
            name, alias = self.take("name"), None
            if self.at(":"):
                self.take()
                alias, name = name, self.take("name")
            arguments = self.arguments() if self.at("(") else {}
            directives = self.directives()
            found.append({"kind": "field", "alias": alias, "name": name, "args": arguments, "directives": directives,
                          "selections": self.selection_set() if self.at("{") else None})
        self.take("punct", "}")
        return found

    def arguments(self):
        self.take("punct", "(")
        found = {}
        while not self.at(")"):
            name = self.take("name")
            self.take("punct", ":")
            found[name] = self.value()
        self.take("punct", ")")
        return found

    def directives(self):
        found = []
        while self.at("@"):
            self.take()
            name = self.take("name")
            found.append((name, self.arguments() if self.at("(") else {}))
        return found

    def value(self):
        kind, text = self.peek()
        if self.at("$"):
            self.take()
            return ("var", self.take("name"))
        if self.at("["):
            self.take()
            items = []
            while not self.at("]"):
                items.append(self.value())
            self.take()
            return ("list", items)
        if self.at("{"):
            self.take()
            fields = {}
            while not self.at("}"):
                name = self.take("name")
                self.take("punct", ":")
                fields[name] = self.value()
            self.take()
            return ("obj", fields)
        self.take()
        if kind == "number":
            return ("lit", float(text) if re.search(r"[.eE]", text) else int(text))
        if kind == "string":
            try:
                return ("lit", json.loads(text))
            except ValueError:
                raise GqlError(f"Parse error on {text!r}") from None
        if kind == "block":
            return ("lit", text[3:-3])
        if kind == "name":
            return ("lit", {"true": True, "false": False, "null": None}[text]) if text in ("true", "false", "null") \
                else ("enum", text)
        raise GqlError(f"Parse error on {text!r}")


def show_type(kind):
    if kind[0] == "nonnull":
        return show_type(kind[1]) + "!"
    return f"[{show_type(kind[1])}]" if kind[0] == "list" else kind[1]


def gql_fits(kind, value):
    """变量的值和声明的类型对不对得上（GitHub 不替你把字符串转成整数）。"""
    if kind[0] == "nonnull":
        return value is not None and gql_fits(kind[1], value)
    if value is None:
        return True
    if kind[0] == "list":
        return all(gql_fits(kind[1], item) for item in (value if isinstance(value, list) else [value]))
    is_bool = isinstance(value, bool)
    if kind[1] == "Int":
        return isinstance(value, int) and not is_bool
    if kind[1] == "Float":
        return isinstance(value, (int, float)) and not is_bool
    if kind[1] == "Boolean":
        return is_bool
    if kind[1] == "String":
        return isinstance(value, str)
    if kind[1] == "ID":
        return isinstance(value, (str, int)) and not is_bool
    return True


def type_matches(wanted, typename, obj):
    if wanted == typename or typename in ABSTRACT_TYPES.get(wanted, ()):
        return True
    return wanted == "Node" and "id" in obj


def cursor_of(index):
    return base64.b64encode(f"cursor:v2:{index}".encode("ascii")).decode("ascii")


def index_of(cursor):
    try:
        text = base64.b64decode(str(cursor).encode("ascii"), validate=True).decode("ascii")
        if not text.startswith("cursor:v2:"):
            raise ValueError(text)
        return int(text[len("cursor:v2:"):])
    except ValueError:
        raise GqlError(f"`{cursor}` does not appear to be a valid cursor.", "INVALID_CURSOR_ARGUMENTS") from None


def first_end_cursor(value):
    """照 gh 的做法：按文档顺序碰到的第一个 pageInfo 说了算。返回（游标或 None，找到没有）。"""
    if isinstance(value, dict):
        for key, item in value.items():
            if key == "pageInfo" and isinstance(item, dict) and "hasNextPage" in item and "endCursor" in item:
                return (item["endCursor"] if item["hasNextPage"] else None), True
            found = first_end_cursor(item)
            if found[1]:
                return found
    elif isinstance(value, list):
        for item in value:
            found = first_end_cursor(item)
            if found[1]:
                return found
    return None, False


class Gql:
    """对着样例执行一次查询。字段不存在、连接没带 first、节点数超限都和 GitHub 一样报错。"""

    def __init__(self, fake, operation, fragments, provided):
        self.fake, self.operation, self.fragments = fake, operation, fragments
        self.declared = {item["name"] for item in operation["variables"]}
        self.variables = {}
        self.fetched = 0  # 这一次查询实际取回的节点：各连接这一页 nodes 的条数之和
        values = {}
        for item in operation["variables"]:
            name, kind = item["name"], item["type"]
            if name in provided:
                value = provided[name]
            elif item["default"] is not NO_DEFAULT:
                value = self.const(item["default"])
            elif kind[0] == "nonnull":
                raise GqlError(f"Variable ${name} of type {show_type(kind)} was provided invalid value")
            else:
                continue
            if not gql_fits(kind, value):
                raise GqlError(f"Variable ${name} of type {show_type(kind)} was provided invalid value")
            values[name] = value
        self.variables = values

    def run(self):
        total = self.node_total(self.operation["selections"], 1, ())
        if total > NODE_LIMIT:
            raise GqlError(f"This query requests up to {total:,} possible nodes which exceeds the maximum limit of "
                           f"{NODE_LIMIT:,}.", "MAX_NODE_LIMIT_EXCEEDED")
        data = self.select(self.operation["selections"], "Query", {})
        if self.fetched > RESOURCE_LIMIT:
            raise GqlError(RESOURCE_LIMIT_MESSAGE)
        return data

    def const(self, value):
        kind, payload = value
        if kind == "var":
            if payload not in self.declared:
                raise GqlError(f"Variable ${payload} is used by anonymous query but not declared")
            return self.variables.get(payload, ABSENT)
        if kind == "list":
            return [item for item in map(self.const, payload) if item is not ABSENT]
        if kind == "obj":
            pairs = ((key, self.const(item)) for key, item in payload.items())
            return {key: item for key, item in pairs if item is not ABSENT}
        return payload

    def arguments(self, raw):
        pairs = ((key, self.const(item)) for key, item in raw.items())
        return {key: item for key, item in pairs if item is not ABSENT}

    def node_total(self, selections, factor, stack):
        total = 0
        for item in selections:
            if item["kind"] == "spread":
                fragment = self.fragments.get(item["name"])
                if fragment and item["name"] not in stack:
                    total += self.node_total(fragment["selections"], factor, stack + (item["name"],))
            elif item["kind"] == "inline":
                total += self.node_total(item["selections"], factor, stack)
            else:
                inner = factor
                first = self.const(item["args"]["first"]) if "first" in item["args"] else None
                if isinstance(first, int) and not isinstance(first, bool) and first > 0:
                    inner = factor * first
                    total += inner
                if item["selections"]:
                    total += self.node_total(item["selections"], inner, stack)
        return total

    def included(self, directives):
        for name, raw in directives:
            flag = self.arguments(raw).get("if", True)
            if (name == "skip" and flag is True) or (name == "include" and flag is not True):
                return False
        return True

    def collect(self, selections, typename, obj, into, stack=()):
        for item in selections:
            if not self.included(item["directives"]):
                continue
            if item["kind"] == "field":
                into.setdefault(item["alias"] or item["name"], []).append(item)
            elif item["kind"] == "spread":
                fragment = self.fragments.get(item["name"])
                if fragment is None:
                    raise GqlError(f"Fragment {item['name']} was used, but not defined")
                if item["name"] not in stack and type_matches(fragment["on"], typename, obj):
                    self.collect(fragment["selections"], typename, obj, into, stack + (item["name"],))
            elif item["on"] is None or type_matches(item["on"], typename, obj):
                self.collect(item["selections"], typename, obj, into, stack)
        return into

    def select(self, selections, typename, obj):
        out = {}
        for key, nodes in self.collect(selections, typename, obj, {}).items():
            value = self.resolve(typename, obj, nodes[0])
            parts = [node["selections"] for node in nodes if node["selections"] is not None]
            inner = [item for part in parts for item in part] if parts else None
            out[key] = self.complete(value, inner, nodes[0]["name"])
        return out

    def complete(self, value, selections, name):
        if value is None:
            return None
        if isinstance(value, list):
            return [self.complete(item, selections, name) for item in value]
        if isinstance(value, dict):
            if selections is None:
                raise GqlError(f"Field must have selections (field '{name}' returns {value['__typename']} but has no "
                               f"selections. Did you mean '{name} {{ ... }}'?)")
            return self.select(selections, value["__typename"], value)
        if selections is not None:
            raise GqlError(f"Selections can't be made on scalars (field '{name}' returns a scalar but has selections)")
        return value

    def resolve(self, typename, obj, node):
        name, arguments = node["name"], self.arguments(node["args"])
        if name == "__typename":
            return typename
        if typename == "Query":
            return self.root(name, arguments)
        if typename == "Repository" and name in ("issue", "pullRequest", "issueOrPullRequest"):
            return self.by_number(obj, name, arguments)
        if name not in obj:
            raise GqlError(f"Field '{name}' doesn't exist on type '{typename}'")
        value = obj[name]
        if isinstance(value, list) and not typename.endswith(("Connection", "Edge")):
            return self.connection(typename, name, value, arguments)
        if arguments:
            raise GqlError(f"Field '{name}' doesn't accept argument '{next(iter(arguments))}'")
        return value

    def root(self, name, arguments):
        fake = self.fake
        if name == "repository":
            wanted = f"{arguments.get('owner')}/{arguments.get('name')}"
            if wanted.lower() != fake.slug.lower():
                raise GqlError(f"Could not resolve to a Repository with the name '{wanted}'.", "NOT_FOUND")
            return fake.repo_node
        if name == "node":
            found = fake.nodes.get(arguments.get("id"))
            if found is None:
                raise GqlError(f"Could not resolve to a node with the global id of '{arguments.get('id')}'", "NOT_FOUND")
            return found
        if name == "nodes":
            wanted = arguments.get("ids")
            wanted = wanted if isinstance(wanted, list) else [wanted]
            missing = [item for item in wanted if item not in fake.nodes]
            if missing:
                raise GqlError(f"Could not resolve to a node with the global id of '{missing[0]}'", "NOT_FOUND")
            return [fake.nodes[item] for item in wanted]
        if name == "rateLimit":
            return {"__typename": "RateLimit", "limit": 5000, "cost": 1, "remaining": 4980, "used": 20, "nodeCount": 0,
                    "resetAt": iso_in(0)}
        if name == "viewer":
            return actor(fake.world["viewer"])
        raise GqlError(f"Field '{name}' doesn't exist on type 'Query'")

    def by_number(self, repo, name, arguments):
        number = arguments.get("number")
        pools = {"issue": ("issues",), "pullRequest": ("pullRequests",), "issueOrPullRequest": ("issues", "pullRequests")}
        for pool in pools[name]:
            for item in repo[pool]:
                if item["number"] == number:
                    return item
        label = {"issue": "an Issue", "pullRequest": "a PullRequest", "issueOrPullRequest": "an IssueOrPullRequest"}[name]
        raise GqlError(f"Could not resolve to {label} with the number of {number}.", "NOT_FOUND")

    def connection(self, typename, name, items, arguments):
        for key in arguments:
            if key not in CONNECTION_ARGS:
                raise GqlError(f"Field '{name}' doesn't accept argument '{key}'")
        if arguments.get("last") is not None or arguments.get("before") is not None:
            raise Unsupported(" GraphQL 的 last、before 翻页（只认 first、after）")
        first = arguments.get("first")
        if first is None:
            raise GqlError(f"You must provide a `first` or `last` value to properly paginate the `{name}` connection.",
                           "MISSING_PAGINATION_BOUNDARIES")
        if not isinstance(first, int) or isinstance(first, bool) or first < 0:
            raise GqlError(f"Argument 'first' on Field '{name}' has an invalid value ({first!r}). Expected type 'Int'.")
        if first > 100:
            raise GqlError(f"Requesting {first} records on the `{name}` connection exceeds the `first` limit of 100 "
                           "records.", "EXCESSIVE_PAGINATION")
        rows = list(items)
        states = arguments.get("states")
        if states is not None:
            states = states if isinstance(states, list) else [states]
            rows = [row for row in rows if row.get("state") in states]
        kinds = arguments.get("itemTypes")
        if kinds is not None:
            kinds = kinds if isinstance(kinds, list) else [kinds]
            wanted = {TIMELINE_TYPES.get(kind) for kind in kinds}
            rows = [row for row in rows if row["__typename"] in wanted]
        order = arguments.get("orderBy")
        if isinstance(order, dict) and order.get("direction") == "DESC":
            rows.reverse()
        unfinished = self.fake.connection_fault(typename, name)
        start, after = 0, arguments.get("after")
        if after is not None:
            if unfinished:
                raise Reply(1, '{"message":"Bad Gateway"}', "gh: HTTP 502\n")
            start = index_of(after) + 1
        page = rows[start:start + first]
        self.fetched += len(page)
        end = start + len(page)
        info = {"__typename": "PageInfo", "hasNextPage": end < len(rows), "hasPreviousPage": start > 0,
                "startCursor": cursor_of(start) if page else None, "endCursor": cursor_of(end - 1) if page else None}
        total = len(rows)
        if unfinished:
            # 说后面还有，但下一页取不到：工具只能退出 2，不能当成查全了。
            info.update(hasNextPage=True, endCursor=cursor_of(end - 1))
            total += 1
        kind = name[0].upper() + name[1:]
        return {"__typename": f"{typename}{kind}Connection", "totalCount": total, "pageInfo": info, "nodes": page,
                "edges": [{"__typename": f"{typename}{kind}Edge", "cursor": cursor_of(start + offset), "node": row}
                          for offset, row in enumerate(page)]}


API_VALUE_FLAGS = {"-X": "method", "--method": "method", "-f": "raw-field", "--raw-field": "raw-field", "-F": "field",
                   "--field": "field", "-H": "header", "--header": "header", "-q": "jq", "--jq": "jq",
                   "-t": "template", "--template": "template", "--input": "input", "--hostname": "hostname",
                   "--cache": "cache", "-p": "preview", "--preview": "preview"}
API_BOOL_FLAGS = {"-i": "include", "--include": "include", "--paginate": "paginate", "--slurp": "slurp",
                  "--silent": "silent"}
VIEW_VALUE_FLAGS = {"--json": "json", "-q": "jq", "--jq": "jq", "-t": "template", "--template": "template"}


def parse_flags(args, value_flags, bool_flags):
    """gh 的参数：带值的（可以写成 --a=b、-Xb）、开关、其余是位置参数。"""
    found = {"args": [], "values": [], "on": set()}
    index = 0
    while index < len(args):
        arg = args[index]
        index += 1
        if arg == "--":
            found["args"] += args[index:]
            break
        if not arg.startswith("-") or arg == "-":
            found["args"].append(arg)
            continue
        if arg.startswith("--"):
            name, joined, inline = arg.partition("=")
        else:
            name, inline = arg[:2], arg[2:]
            joined = bool(inline)
            inline = inline[1:] if inline.startswith("=") else inline
        if name in value_flags:
            if joined:
                value = inline
            elif index < len(args):
                value = args[index]
                index += 1
            else:
                raise Unsupported(f"参数 {name} 后面没有值")
            found["values"].append((value_flags[name], value))
        elif name in bool_flags and (not joined or (arg.startswith("--") and inline in ("true", "false"))):
            if inline != "false":
                found["on"].add(bool_flags[name])
        else:
            raise Unsupported(f"参数 {arg}")
    return found


def last_value(flags, name):
    values = [value for kind, value in flags["values"] if kind == name]
    return values[-1] if values else None


def dump(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def mini_jq(expression, document):
    expression = expression.strip()
    if not re.fullmatch(r"\.|(?:\.[A-Za-z_][A-Za-z0-9_]*)+", expression):
        raise Unsupported(f" --jq 表达式 {expression}（只认 .a.b 这种取字段的写法）")
    value = document
    for key in filter(None, expression.split(".")):
        value = value.get(key) if isinstance(value, dict) else None
    return (value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)) + "\n"


class FakeGh:
    def __init__(self, world):
        self.world = world
        self.repo = world["repo"]
        self.slug = f"{self.repo['owner']}/{self.repo['name']}"
        self.record = {}
        self.repo_node = {
            "__typename": "Repository", "id": self.repo["id"], "databaseId": self.repo["databaseId"],
            "name": self.repo["name"], "nameWithOwner": self.slug, "url": f"https://github.com/{self.slug}",
            "owner": {"__typename": "Organization", "id": "O_ex000001", "login": self.repo["owner"],
                      "url": f"https://github.com/{self.repo['owner']}"},
            "visibility": self.repo["visibility"].upper(), "isPrivate": self.repo["visibility"] != "public",
            "hasDiscussionsEnabled": self.repo["has_discussions"], "hasIssuesEnabled": True, "isArchived": False,
            "isFork": False, "issues": world["issues"], "pullRequests": world["pullRequests"],
            "commitComments": world["commitComments"],
        }
        self.nodes = {}
        self.index(self.repo_node)

    def index(self, value):
        if isinstance(value, dict):
            if "id" in value and "__typename" in value:
                self.nodes.setdefault(value["id"], value)
            for item in value.values():
                self.index(item)
        elif isinstance(value, list):
            for item in value:
                self.index(item)

    # ── 出错的样例 ──────────────────────────────────────────────

    def fault(self, rest=None, ordinal=1, graphql=False):
        """样例里要求这一次调用出错的话，返回那次回答。"""
        for item in self.world.get("faults", ()):
            if "connection" in item:
                continue
            if item.get("any"):
                hit = True
            elif "rest" in item:
                hit = rest is not None and re.search(item["rest"], rest) and ordinal >= item.get("page_from", 1)
            else:
                hit = graphql and item.get("graphql")
            if hit:
                return self.fault_reply(item["do"])
        return None

    @staticmethod
    def fault_reply(kind):
        if isinstance(kind, dict):
            return Reply(0, dump(kind["body"]))
        return {
            "fail": Reply(1, '{"message":"Server Error"}', "gh: Server Error (HTTP 500)\n"),
            "auth": Reply(4, "", "gh: To get started with GitHub CLI, please run:  gh auth login\n"),
            "garbage": Reply(0, '{"total_count": 2, "variables": [{"name": "DEPLOY_'),
            "html": Reply(0, "<html><body><h1>502 Bad Gateway</h1></body></html>\n"),
        }[kind]

    def connection_fault(self, typename, name):
        return any(item.get("connection") in (f"{typename}.{name}", f"*.{name}") for item in self.world.get("faults", ()))

    # ── 入口 ──────────────────────────────────────────────

    def run(self, args):
        if args[:1] == ["api"]:
            return self.api(args[1:])
        if args[:2] == ["repo", "view"]:
            return self.repo_view(args[2:])
        raise Unsupported("子命令 " + " ".join(args[:2]))

    def typed(self, value):
        """-F 的值：@文件 读文件，true、false、null、整数转类型，{owner}、{repo} 填上。"""
        if value.startswith("@"):
            return sys.stdin.read() if value == "@-" else Path(value[1:]).read_text(encoding="utf-8")
        if value in ("true", "false", "null"):
            return {"true": True, "false": False, "null": None}[value]
        if re.fullmatch(r"-?\d+", value):
            return int(value)
        return value.replace("{owner}", self.repo["owner"]).replace("{repo}", self.repo["name"])

    def fields(self, flags):
        found = []
        for kind, pair in flags["values"]:
            if kind in ("field", "raw-field"):
                key, joined, value = pair.partition("=")
                if not joined:
                    raise Unsupported(f"字段写法 {pair}")
                found.append((key, self.typed(value) if kind == "field" else value))
        return found

    def api(self, args):
        flags = parse_flags(args, API_VALUE_FLAGS, API_BOOL_FLAGS)
        if len(flags["args"]) != 1:
            raise Unsupported("gh api 后面不是正好一个接口")
        if last_value(flags, "template") is not None:
            raise Unsupported(" --template")
        if "slurp" in flags["on"] and "paginate" not in flags["on"]:
            raise Reply(1, "", "`--paginate` required when passing `--slurp`\n")
        endpoint = flags["args"][0]
        if endpoint.strip("/") == "graphql":
            return self.graphql(flags)
        return self.rest(endpoint, flags)

    def render(self, bodies, flags, unterminated=False):
        if "silent" in flags["on"]:
            return ""
        merged = False
        if "paginate" in flags["on"] and "slurp" in flags["on"]:
            documents = [bodies]
        elif "paginate" in flags["on"] and bodies and all(isinstance(body, list) for body in bodies):
            documents, merged = [[row for body in bodies for row in body]], True
        else:
            documents = bodies
        expression = last_value(flags, "jq")
        if expression is not None:
            return "".join(mini_jq(expression, document) for document in documents)
        text = "".join(dump(document) for document in documents)
        # 翻到一半出错时，gh 已经把前几页打出去了，并起来的数组还没有收尾。
        return text[:-1] if unterminated and merged else text

    # ── REST ──────────────────────────────────────────────

    def http_error(self, status, message):
        body = {"message": message, "documentation_url": "https://docs.github.com/rest", "status": str(status)}
        raise Reply(1, dump(body), f"gh: {message} (HTTP {status})\n")

    def rest(self, endpoint, flags):
        fields = self.fields(flags)
        method = (last_value(flags, "method") or ("POST" if fields or last_value(flags, "input") else "GET")).upper()
        endpoint = endpoint.replace("{owner}", self.repo["owner"]).replace("{repo}", self.repo["name"])
        if endpoint.startswith("https://api.github.com/"):
            endpoint = endpoint[len("https://api.github.com/"):]
        if "{" in endpoint:
            raise Unsupported(f"接口里的占位 {endpoint}")
        parts = urllib.parse.urlsplit(endpoint)
        path = parts.path.strip("/")
        query = dict(urllib.parse.parse_qsl(parts.query, keep_blank_values=True))
        if method == "GET":
            for key, value in fields:
                query[key] = value if isinstance(value, str) else json.dumps(value)
        self.record.update(kind="rest", method=method, path=path, query=query)
        tail = None
        for prefix in (f"repos/{self.slug}".lower(), f"repositories/{self.repo['databaseId']}"):
            if path.lower() == prefix or path.lower().startswith(prefix + "/"):
                tail = path[len(prefix):].strip("/")
        if tail is None:
            if path.lower().startswith(("repos/", "repositories/")):
                self.http_error(404, "Not Found")  # 别的仓库
            raise Unsupported(f" REST 接口 {path}")
        if method != "GET":
            self.http_error(404, "Not Found")
        fetch, link = self.route(tail, query)
        bodies, token = [], None
        while True:
            body, token, ordinal = fetch(token)
            broken = self.fault(rest=path, ordinal=ordinal)
            if broken is not None:
                raise Reply(broken.code, self.render(bodies, flags, unterminated=True) + broken.stdout, broken.stderr)
            bodies.append(body)
            if "paginate" not in flags["on"] or token is None:
                break
        text = self.render(bodies, flags)
        if "include" in flags["on"]:
            if "paginate" in flags["on"]:
                raise Unsupported(" --include 和 --paginate 一起用")
            head = "HTTP/2.0 200 OK\nContent-Type: application/json; charset=utf-8\n"
            if token is not None:
                following = urllib.parse.urlencode({**query, **link(token)})
                head += f'Link: <https://api.github.com/repositories/{self.repo["databaseId"]}/{tail}?{following}>; ' \
                        'rel="next"\n'
            text = head + "X-Github-Api-Version-Selected: 2022-11-28\n\n" + text
        self.out = text
        return 0

    @staticmethod
    def whole(body):
        return (lambda token: (body, None, 1)), (lambda token: {})

    @staticmethod
    def number(query, name, default, top):
        try:
            return max(1, min(int(query.get(name, default)), top))
        except ValueError:
            return default

    def numbered(self, rows, query, default, top, wrap=None):
        """按 per_page、page 翻页的列表；wrap 是外面包着的对象里放列表的键。"""
        size = self.number(query, "per_page", default, top)
        opening = self.number(query, "page", 1, 10 ** 6)

        def fetch(token):
            page = opening if token is None else token
            chunk = rows[(page - 1) * size:page * size]
            body = {wrap: chunk, "total_count": len(rows)} if wrap else chunk
            return body, (page + 1 if page * size < len(rows) else None), page

        return fetch, (lambda token: {"page": token})

    def route(self, tail, query):
        world = self.world
        if tail == "":
            return self.whole(self.rest_repo())
        if tail == "actions/permissions/workflow":
            return self.whole(world["workflow"])
        if tail == "actions/variables":
            return self.numbered(world["variables"], query, 10, 30, wrap="variables")
        if tail.startswith("actions/variables/"):
            wanted = tail.rsplit("/", 1)[1].upper()
            for row in world["variables"]:
                if row["name"].upper() == wanted:
                    return self.whole(row)
            self.http_error(404, "Not Found")
        if tail == "interaction-limits":
            return self.whole(world["interaction_limits"])
        if tail == "branches":
            rows = [self.rest_branch(row) for row in world["branches"]]
            if "protected" in query:
                rows = [row for row in rows if row["protected"] == (query["protected"] == "true")]
            return self.numbered(rows, query, 30, 100)
        if tail.startswith("branches/"):
            name = tail[len("branches/"):]
            protection = name.endswith("/protection")
            name = name[:-len("/protection")] if protection else name
            row = next((item for item in world["branches"] if item["name"] == name), None)
            if row is None:
                self.http_error(404, "Branch not found")
            if not protection:
                return self.whole({**self.rest_branch(row), "commit": row["commits"][0]})
            if not row["protected"]:
                self.http_error(404, "Branch not protected")
            return self.whole({"url": f"{API}/branches/{name}/protection",
                               "required_status_checks": {"strict": True, "contexts": ["test"],
                                                          "checks": [{"context": "test", "app_id": 15368}]},
                               "enforce_admins": {"enabled": True}, "required_linear_history": {"enabled": False},
                               "allow_force_pushes": {"enabled": False}, "allow_deletions": {"enabled": False}})
        if tail == "activity":
            return self.activity(query)
        if tail == "commits":
            return self.commits(query)
        raise Unsupported(f" REST 接口 repos/<仓库>/{tail}")

    def rest_repo(self):
        repo = self.repo
        return {
            "id": repo["databaseId"], "node_id": repo["id"], "name": repo["name"], "full_name": self.slug,
            "private": repo["visibility"] != "public",
            "owner": {"login": repo["owner"], "id": 4400001, "type": "Organization", "site_admin": False},
            "html_url": f"https://github.com/{self.slug}", "description": "示例仓库", "fork": False, "url": API,
            "default_branch": repo["default_branch"], "visibility": repo["visibility"], "archived": False,
            "disabled": False, "has_issues": True, "has_projects": True, "has_wiki": False, "has_pages": False,
            "has_discussions": repo["has_discussions"],
            "open_issues_count": sum(1 for row in self.world["issues"] if row["state"] == "OPEN"),
            "permissions": {"admin": True, "maintain": True, "push": True, "triage": True, "pull": True},
            "security_and_analysis": {
                "secret_scanning": {"status": repo["secret_scanning"]},
                "secret_scanning_push_protection": {"status": repo["secret_scanning_push_protection"]},
                "dependabot_security_updates": {"status": "disabled"},
                "secret_scanning_non_provider_patterns": {"status": "disabled"},
                "secret_scanning_validity_checks": {"status": "disabled"},
            },
        }

    @staticmethod
    def rest_branch(row):
        head = row["commits"][0]
        guarded = row["protected"]
        checks = {"enforcement_level": "everyone" if guarded else "off", "contexts": ["test"] if guarded else [],
                  "checks": [{"context": "test", "app_id": 15368}] if guarded else []}
        return {"name": row["name"], "commit": {"sha": head["sha"], "url": head["url"]}, "protected": guarded,
                "protection": {"enabled": guarded, "required_status_checks": checks},
                "protection_url": f"{API}/branches/{row['name']}/protection"}

    def activity(self, query):
        for name in ("time_period", "before"):
            if name in query:
                raise Unsupported(f" activity 的 {name} 参数")
        rows = list(self.world["activity"])
        if query.get("direction") == "asc":
            rows.reverse()
        if query.get("activity_type"):
            rows = [row for row in rows if row["activity_type"] == query["activity_type"]]
        if query.get("ref"):
            ref = query["ref"] if query["ref"].startswith("refs/") else f"refs/heads/{query['ref']}"
            rows = [row for row in rows if row["ref"] == ref]
        if query.get("actor"):
            rows = [row for row in rows if row["actor"] and row["actor"]["login"].lower() == query["actor"].lower()]
        size = self.number(query, "per_page", 30, 100)
        try:
            opening = index_of(query["after"]) + 1 if "after" in query else 0
        except GqlError:
            self.http_error(422, "Validation Failed")

        def fetch(token):
            start = opening if token is None else token
            chunk = rows[start:start + size]
            end = start + len(chunk)
            return chunk, (end if end < len(rows) else None), (1 if start == 0 else 2)

        return fetch, (lambda token: {"after": cursor_of(token - 1)})

    def commits(self, query):
        for name in ("author", "committer", "since", "until", "path"):
            if name in query:
                raise Unsupported(f" commits 的 {name} 参数")
        ref = query.get("sha") or self.repo["default_branch"]
        ref = ref[len("refs/heads/"):] if ref.startswith("refs/heads/") else ref
        rows = next((row["commits"] for row in self.world["branches"] if row["name"] == ref), None)
        if rows is None:
            for row in self.world["branches"]:
                for offset, item in enumerate(row["commits"]):
                    if item["sha"] == ref:
                        rows = row["commits"][offset:]
                        break
                if rows is not None:
                    break
        if rows is None:
            self.http_error(404, "Not Found")
        return self.numbered(rows, query, 30, 100)

    # ── GraphQL ──────────────────────────────────────────────

    def graphql(self, flags):
        payload = {}
        source = last_value(flags, "input")
        if source is not None:
            raw = sys.stdin.read() if source == "-" else Path(source).read_text(encoding="utf-8")
            try:
                payload = json.loads(raw)
            except ValueError:
                payload = None
            if not isinstance(payload, dict):
                raise Reply(1, '{"message":"Problems parsing JSON"}', "gh: Problems parsing JSON (HTTP 400)\n")
        query, name = payload.get("query"), payload.get("operationName")
        variables = dict(payload.get("variables") or {})
        for key, value in self.fields(flags):
            if key == "query":
                query = value
            elif key == "operationName":
                name = value
            elif key.endswith("[]") and "[" not in key[:-2]:
                variables.setdefault(key[:-2], []).append(value)
            elif "[" in key:
                raise Unsupported(f"字段写法 {key}")
            else:
                variables[key] = value
        self.record.update(kind="graphql", query=query, variables=variables, operation=None)
        if (last_value(flags, "method") or "POST").upper() != "POST":
            self.http_error(404, "Not Found")
        if "include" in flags["on"]:
            raise Unsupported(" graphql 配 --include")
        broken = self.fault(graphql=True)
        if broken is not None:
            raise broken
        documents = []

        def refuse(problem):
            if problem.message == RESOURCE_LIMIT_MESSAGE:
                self.record["limited"] = True
            error = {"message": problem.message}
            if problem.kind:
                error["type"] = problem.kind
            body = dump({"data": None, "errors": [error]})
            raise Reply(1, self.render(documents, flags) + body, f"gh: {problem.message}\n") from None

        if not isinstance(query, str):
            refuse(GqlError("A query attribute must be specified and must be a string."))
        try:
            operations, fragments = GqlParser(query).document()
            picked = [item for item in operations if name is None or item["name"] == name]
            if len(picked) != 1:
                raise GqlError("An operation name is required")
        except GqlError as problem:
            refuse(problem)
        operation = picked[0]
        self.record["operation"] = operation["type"]
        if operation["type"] != "query":
            refuse(GqlError("gh 替身只读，不执行 " + operation["type"], "FORBIDDEN"))
        while True:
            executor = None
            try:
                executor = Gql(self, operation, fragments, variables)
                data = executor.run()
            except GqlError as problem:
                if executor is not None:
                    self.record.setdefault("fetched", []).append(executor.fetched)
                refuse(problem)
            self.record.setdefault("fetched", []).append(executor.fetched)
            documents.append({"data": data})
            cursor = first_end_cursor(data)[0] if "paginate" in flags["on"] else None
            if cursor is None:
                break
            if "$endCursor" not in query or len(documents) > 2000:
                raise Unsupported(" --paginate 的查询里没有用 $endCursor，翻页不会往前走")
            variables = {**variables, "endCursor": cursor}
        self.record["pages"] = len(documents)
        self.out = self.render(documents, flags)
        return 0

    # ── gh repo view ──────────────────────────────────────────────

    def repo_view(self, args):
        flags = parse_flags(args, VIEW_VALUE_FLAGS, {})
        self.record.update(kind="repo-view")
        broken = self.fault()
        if broken is not None:
            raise broken
        if len(flags["args"]) > 1 or last_value(flags, "template") is not None or last_value(flags, "json") is None:
            raise Unsupported(" gh repo view 的这种用法（只认 --json <字段>）")
        if flags["args"]:
            wanted = flags["args"][0].removeprefix("https://github.com/").removesuffix(".git").strip("/")
            if wanted.lower() != self.slug.lower():
                raise Reply(1, "", f"GraphQL: Could not resolve to a Repository with the name '{wanted}'. (repository)\n")
        node = self.repo_node
        known = {"nameWithOwner": node["nameWithOwner"], "name": node["name"], "url": node["url"], "id": node["id"],
                 "owner": {"id": node["owner"]["id"], "login": node["owner"]["login"]},
                 "visibility": node["visibility"], "isPrivate": node["isPrivate"],
                 "hasDiscussionsEnabled": node["hasDiscussionsEnabled"],
                 "defaultBranchRef": {"name": self.repo["default_branch"]}}
        picked = {}
        for name in last_value(flags, "json").split(","):
            if name not in known:
                raise Reply(1, "", f'Unknown JSON field: "{name}"\n')
            picked[name] = known[name]
        expression = last_value(flags, "jq")
        self.out = mini_jq(expression, picked) if expression is not None else json.dumps(picked, sort_keys=True) + "\n"
        return 0


def fake_gh_main(argv):
    """`gh` 替身的入口：argv 是 [样例目录, gh 的参数…]。每次调用在样例目录的 calls.jsonl 里记一行。"""
    state, args = Path(argv[0]), argv[1:]
    fake = FakeGh(json.loads((state / "world.json").read_text(encoding="utf-8")))
    fake.record["argv"] = args
    out, err = "", ""
    try:
        code = fake.run(args)
        out = getattr(fake, "out", "")
    except Reply as reply:
        code, out, err = reply.code, reply.stdout, reply.stderr
    except Unsupported as problem:
        fake.record["unsupported"] = str(problem).strip()
        code, err = 1, f"gh 替身：不支持{problem}；支持的范围见 tests/test_public_audit.py 开头\n"
    except Exception as problem:  # 替身自己的毛病：记下来，让测试说清楚，不让它混成「gh 调用失败」
        fake.record["crashed"] = f"{type(problem).__name__}: {problem}"
        code, err = 1, "gh 替身自己出错了\n"
    fake.record["exit"] = code
    with open(state / "calls.jsonl", "a", encoding="utf-8") as handle:
        handle.write(json.dumps(fake.record, ensure_ascii=False) + "\n")
    sys.stdout.buffer.write(out.encode("utf-8"))
    sys.stdout.flush()
    sys.stderr.buffer.write(err.encode("utf-8"))
    sys.stderr.flush()
    return code


# ══════════════════════════════════════════════════════════════════════
# 跑工具
# ══════════════════════════════════════════════════════════════════════

# 测试用的假扫描：只有含记号的行算命中（类别 machine），别的一律不算；记号为空就什么都不算。
FAKE_SCANNER = r'''#!/usr/bin/env python3
import sys

MARK = %(mark)r
CLASSES = ("email", "path", "machine", "speech", "said", "qid", "account", "project")


def main():
    args = sys.argv[1:]
    if args[:1] == ["names"]:
        print("account 1\nmachine 1\nproject 1\nallow 0\nsha256 " + "0" * 64)
        return 0
    if args[:1] != ["text"]:
        print("privacy_scan: 参数不对，看 --help", file=sys.stderr)
        return 2
    text = sys.stdin.buffer.read().decode("utf-8", "replace")
    rows = [number for number, line in enumerate(text.split("\n"), 1) if MARK and MARK in line]
    if "--counts" in args:
        for name in CLASSES:
            print(name, len(rows) if name == "machine" else 0)
    else:
        for number in rows:
            print(f"machine stdin:{number} L1")
    return 1 if rows else 0


if __name__ == "__main__":
    sys.exit(main())
'''

PASS_LINE = re.compile(r"(?<![未不没非])通过")


class Run:
    """工具跑一次的结果。"""

    def __init__(self, code, stdout, stderr, calls):
        self.code, self.stdout, self.stderr, self.calls = code, stdout, stderr, calls
        self.text = stdout + "\n" + stderr

    @property
    def pass_lines(self):
        return [line for line in self.text.splitlines() if PASS_LINE.search(line)]

    def describe(self):
        return (f"退出码 {self.code}，gh 调了 {len(self.calls)} 次\n── 标准输出 ──\n{self.stdout[-6000:]}\n"
                f"── 标准错误 ──\n{self.stderr[-3000:]}")


def locators(node):
    """能定位到这一条内容的写法：工单和合并请求是 #编号、网页地址；其余是网页地址、数字编号、节点编号。"""
    if "number" in node:
        return [f"#{node['number']}", node["url"], node["id"]]
    return [node["url"], str(node["databaseId"]), node["id"]]


def is_located(text, node):
    return any(re.search(r"(?<![0-9A-Za-z_])" + re.escape(token) + r"(?![0-9A-Za-z_])", text) for token in locators(node))


_baseline = []


class AuditCase(unittest.TestCase):
    maxDiff = None

    def setUp(self):
        self.assertTrue(TOOL.is_file(), "tools/public_audit.py 还不存在")
        self.assertTrue(EXPECT.is_file(), "config/public-repo-expect.json 还不存在")
        # 替身文件叫 gh，要放在系统临时目录下才过得了测试自己的拦截（tests/_real_model_guard.py）。
        self.tmp = Path(tempfile.mkdtemp(prefix="public-audit-")).resolve()
        self.addCleanup(shutil.rmtree, self.tmp, ignore_errors=True)
        self.runs = 0

    def environment(self, bin_dir, home, terms):
        env = {key: value for key, value in os.environ.items()
               if key not in GIT_HOOK_VARS and not key.startswith(("GIT_CONFIG", "GH_", "GITHUB_", "LC_"))}
        env.pop("PRIVACY_TERMS", None)
        env.update({
            "HOME": str(home), "XDG_CONFIG_HOME": str(home / ".config"), "GIT_CONFIG_NOSYSTEM": "1",
            "GIT_CONFIG_GLOBAL": os.devnull, "GIT_TERMINAL_PROMPT": "0", "LANG": "C.UTF-8",
            "PATH": f"{bin_dir}{os.pathsep}{env.get('PATH', os.defpath)}",
        })
        if terms is not None:
            env["PRIVACY_TERMS"] = terms if isinstance(terms, str) else json.dumps(terms, ensure_ascii=False)
        return env

    def audit(self, world, *args, terms=FAKE_TERMS, scanner=None, git_config=()):
        """建临时检出和替身 gh，在检出根下跑一次工具。terms 是 None 时不给名单；scanner 是换掉隐私扫描的脚本。"""
        self.runs += 1
        base = self.tmp / f"run-{self.runs}"
        checkout, state, bin_dir, home = base / "checkout", base / "gh-state", base / "bin", base / "home"
        for folder in (checkout / "tools", checkout / "config", checkout / "skills" / "lead" / "scripts", state,
                       bin_dir, home):
            folder.mkdir(parents=True)
        shutil.copyfile(TOOL, checkout / "tools" / "public_audit.py")
        target = checkout / "skills" / "lead" / "scripts" / "privacy_scan.py"
        if scanner is None:
            shutil.copyfile(SCANNER, target)
        else:
            target.write_text(scanner, encoding="utf-8")
        fiction = SCANNER.parent.parent / "privacy-fiction"
        if fiction.is_dir():
            shutil.copytree(fiction, checkout / "skills" / "lead" / "privacy-fiction")
        try:
            expect = json.loads(EXPECT.read_text(encoding="utf-8"))
        except ValueError:
            self.fail("config/public-repo-expect.json 不是合法的 JSON")
        self.assertIsInstance(expect, dict, "config/public-repo-expect.json 的顶层要是对象")
        expect["accounts"] = [ALICE, BOB]
        (checkout / "config" / "public-repo-expect.json").write_text(
            json.dumps(expect, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

        env = self.environment(bin_dir, home, terms)
        commands = [
            ["git", "init", "-q", "-b", "main", str(checkout)],
            ["git", "-C", str(checkout), "remote", "add", "origin", f"{WEB}.git"],
            *(["git", "-C", str(checkout), "config", key, value] for key, value in git_config),
            ["git", "-C", str(checkout), "add", "-A"],
            ["git", "-C", str(checkout), "-c", "user.name=Audit Tester", "-c", "user.email=audit-tester@example.invalid",
             "-c", "commit.gpgsign=false", "commit", "-q", "-m", "audit fixture"],
        ]
        for command in commands:
            subprocess.run(command, env=env, check=True, capture_output=True, timeout=TIMEOUT)

        (state / "world.json").write_text(json.dumps(finalize(world), ensure_ascii=False), encoding="utf-8")
        launcher = bin_dir / "gh"
        words = (sys.executable, "-I", str(Path(__file__).resolve()), "--fake-gh", str(state))
        launcher.write_text("#!/bin/sh\nexec " + " ".join(map(shlex.quote, words)) + ' "$@"\n', encoding="utf-8")
        launcher.chmod(0o755)

        try:
            done = subprocess.run([sys.executable, "-I", "tools/public_audit.py", *args], cwd=checkout, env=env,
                                  input=b"", capture_output=True, timeout=TIMEOUT)
        except subprocess.TimeoutExpired:
            self.fail(f"工具 {TIMEOUT} 秒没有跑完（翻页不往前走？）；gh 一共调了 {len(self.calls_of(state))} 次")
        calls = self.calls_of(state)
        run = Run(done.returncode, done.stdout.decode("utf-8", "replace"), done.stderr.decode("utf-8", "replace"), calls)
        refused = [f"gh {shlex.join(call['argv'])} → {call['unsupported']}" for call in calls if "unsupported" in call]
        if refused:
            self.fail("工具用了替身 gh 不认的调用（认什么见本文件开头）：\n" + "\n".join(refused[:5]))
        crashed = [f"gh {shlex.join(call['argv'])} → {call['crashed']}" for call in calls if "crashed" in call]
        if crashed:
            self.fail("替身 gh 自己出错了，这是测试的毛病，不是工具的：\n" + "\n".join(crashed[:5]))
        for call in calls:
            self.assertReadOnly(call)
        return run

    @staticmethod
    def calls_of(state):
        path = state / "calls.jsonl"
        if not path.is_file():
            return []
        return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]

    def assertReadOnly(self, call):
        shown = "gh " + shlex.join(call["argv"])[:300]
        if call.get("kind") == "rest":
            self.assertEqual(call["method"], "GET", f"工具发了不是读取的请求：{shown}")
        elif call.get("kind") == "graphql":
            self.assertIn(call["operation"], ("query", None), f"工具发了不是查询的 GraphQL：{shown}")
        else:
            self.assertEqual(call.get("kind"), "repo-view", f"工具调了读取以外的 gh 命令：{shown}")

    def assertExit(self, run, code):
        self.assertEqual(run.code, code, f"退出码应是 {code}\n{run.describe()}")

    def assertProblem(self, run):
        """有问题：退出 1，并且打印了「有问题」。"""
        self.assertExit(run, 1)
        self.assertIn("有问题", run.text, run.describe())

    def assertLocated(self, run, node):
        self.assertTrue(is_located(run.text, node),
                        f"输出里要说出是哪一条（{'、'.join(locators(node))} 之一）\n{run.describe()}")

    def assertNoLeak(self, run, world, *secrets):
        """输出里没有名单词、没有任何一版正文的原文，也没有另外点名的串（附件地址、标题）。"""
        lowered = run.text.lower()
        for term in ALL_TERMS:
            self.assertNotIn(term.lower(), lowered, "输出里带出了名单里的词")
        for secret in secrets:
            self.assertNotIn(secret, run.text, "输出里带出了不该打印的原文")
        for text in texts_of(world):
            for line in text.splitlines():
                if len(line.strip()) >= 12:
                    self.assertNotIn(line.strip(), run.text, "输出里带出了正文的原文")

    def baseline(self):
        """全部正常的样例跑一次的结果，整个进程只跑一次；拿它比「多了哪些行」「通过的行少了没有」。"""
        if not _baseline:
            run = self.audit(base_world())
            if run.code != 0 or "有问题" in run.text:
                self.fail("全部正常的样例没有通过，先修 test_all_normal_prints_pass_for_each_item_and_exits_0：\n"
                          + run.describe())
            _baseline.append(run)
        return _baseline[0]

    def new_lines(self, run):
        """这次输出里、全部正常时没有的行。"""
        usual = {line.strip() for line in self.baseline().text.splitlines()}
        return [line.strip() for line in run.text.splitlines() if line.strip() and line.strip() not in usual]

    def assertIncomplete(self, run):
        """查不全：退出 2，带「通过」的行比全部正常时少。"""
        usual = len(self.baseline().pass_lines)
        self.assertExit(run, 2)
        self.assertLess(len(run.pass_lines), usual, f"查不全时不能照样逐项报通过\n{run.describe()}")


# ══════════════════════════════════════════════════════════════════════
# 验收
# ══════════════════════════════════════════════════════════════════════

class AllNormalTest(AuditCase):
    def test_all_normal_prints_pass_for_each_item_and_exits_0(self):
        world = base_world()
        run = self.audit(world)
        self.assertExit(run, 0)
        self.assertNotIn("有问题", run.text, run.describe())
        self.assertGreaterEqual(len(run.pass_lines), 5,
                                f"强推、历史版本、附件、设置、账号各要有一行「通过」\n{run.describe()}")
        self.assertIn("公开", run.text, run.describe())
        self.assertNoLeak(run, world)

    def test_private_repository_is_reported_and_not_judged(self):
        world = base_world()
        world["repo"]["visibility"] = "private"
        run = self.audit(world)
        self.assertExit(run, 0)
        self.assertIn("私有", run.text, run.describe())
        self.assertNotIn("有问题", run.text, run.describe())

    def test_only_read_requests_are_sent(self):
        """不变式「只读」：每一次 gh 调用都是读取（audit 里逐条查过），而且设置、内容都真的去读了。"""
        run = self.audit(base_world())
        kinds = {call.get("kind") for call in run.calls}
        self.assertIn("rest", kinds, "工具没有读 REST 接口（设置、强推记录、提交）")
        self.assertIn("graphql", kinds, "工具没有读 GraphQL（内容和历史版本）")


class StandardLibraryTest(AuditCase):
    def test_tool_imports_only_the_standard_library(self):
        """不变式「只用标准库」：工具里每一条 import 的顶层模块都是标准库的。"""
        tree = ast.parse(TOOL.read_text(encoding="utf-8"), filename=str(TOOL))
        outside = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                names = ["." * node.level + (node.module or "")]
            else:
                continue
            outside.update(name for name in names if name.split(".")[0] not in sys.stdlib_module_names)
        self.assertEqual(sorted(outside), [], "tools/public_audit.py 只能用标准库")


class ForcePushTest(AuditCase):
    def test_force_push_lists_ref_and_replaced_commit_and_exits_1(self):
        world = base_world()
        pushes = [
            activity("force_push", "refs/heads/issue-42-retry-queue", BOB, sha_of("replaced-1"), sha_of("kept-1")),
            activity("force_push", "refs/heads/hotfix-export-wrap", ALICE, sha_of("replaced-2"), sha_of("kept-2")),
        ]
        world["activity"] = pushes + world["activity"]
        run = self.audit(world)
        self.assertProblem(run)
        for row in pushes:
            self.assertIn(row["ref"].rsplit("/", 1)[1], run.text, f"要列出被强推的引用\n{run.describe()}")
            self.assertIn(row["before"][:7], run.text, f"要列出被顶掉的提交号\n{run.describe()}")


class HistoryScanTest(AuditCase):
    def test_term_only_in_first_version_of_comment_is_reported_as_version_1(self):
        world = base_world()
        node = world["issues"][0]["comments"][0]
        set_versions(node, [dirty(), CLEAN_REPLACEMENT, CLEAN_REPLACEMENT + "发布以后我再补一条说明。"])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, node)
        self.assertRegex(run.text, r"第\s*1\s*版", run.describe())
        self.assertIn("project", run.text, f"要说出命中的类别\n{run.describe()}")
        self.assertNoLeak(run, world)

    def test_term_in_a_middle_version_is_reported_with_its_own_number(self):
        """记录是新的在前，版本要从最初那一版数起：三版里中间那一版带词，报的是第 2 版。"""
        world = base_world()
        node = world["commitComments"][0]
        set_versions(node, ["回退这一行会更稳妥。", dirty(TERM_ACCOUNT), "回退这一行会更稳妥，下一版再一起改。"])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, node)
        self.assertRegex(run.text, r"第\s*2\s*版", run.describe())
        self.assertNotRegex(run.text, r"第\s*[13]\s*版", f"第 1 版和第 3 版是干净的\n{run.describe()}")
        self.assertIn("account", run.text, f"要说出命中的类别\n{run.describe()}")
        self.assertNoLeak(run, world)

    def test_old_version_of_review_body_with_term_is_reported(self):
        world = base_world()
        node = world["pullRequests"][0]["reviews"][0]
        set_versions(node, [dirty(), "整体可以，补上测试以后再合并。"])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, node)
        self.assertRegex(run.text, r"第\s*1\s*版", run.describe())
        self.assertNoLeak(run, world)

    def test_every_kind_of_content_is_scanned(self):
        """没改过的内容没有历史记录，只有正文本身：每一种内容现在这一版带词，都要报出来。"""
        sites = {
            "工单正文": lambda world: world["issues"][1],
            "合并请求正文": lambda world: world["pullRequests"][0],
            "工单下的评论": lambda world: world["issues"][1]["comments"][0],
            "合并请求下的评论": lambda world: world["pullRequests"][0]["comments"][0],
            "评审的正文": lambda world: world["pullRequests"][0]["reviews"][1],
            "写在代码行上的评论": lambda world: world["pullRequests"][0]["reviews"][0]["comments"][0],
            "写在提交上的评论": lambda world: world["commitComments"][0],
        }
        for label, pick in sites.items():
            with self.subTest(label):
                world = base_world()
                node = pick(world)
                set_versions(node, [dirty()])
                run = self.audit(world)
                self.assertProblem(run)
                self.assertLocated(run, node)
                self.assertIn("project", run.text, f"要说出命中的类别\n{run.describe()}")
                self.assertNoLeak(run, world)

    def test_title_with_term_is_reported(self):
        for label, pool in (("工单的标题", "issues"), ("合并请求的标题", "pullRequests")):
            with self.subTest(label):
                world = base_world()
                node = world[pool][0]
                node["title"] = f"和 {TERM_PROJECT} 对接：轮询间隔"
                run = self.audit(world)
                self.assertProblem(run)
                self.assertLocated(run, node)
                self.assertNoLeak(run, world, node["title"])

    def test_old_title_with_term_is_reported_when_the_current_title_is_clean(self):
        for label, pool in (("工单改名前的标题", "issues"), ("合并请求改名前的标题", "pullRequests")):
            with self.subTest(label):
                world = base_world()
                node = world[pool][0]
                old = f"{TERM_PROJECT} 那边反馈轮询太频繁"
                node["timelineItems"].insert(0, renamed(ALICE, old, "轮询太频繁"))
                run = self.audit(world)
                self.assertProblem(run)
                self.assertLocated(run, node)
                self.assertNoLeak(run, world, old)

    def test_deleted_old_versions_are_counted_and_are_not_a_problem(self):
        world = base_world()
        set_versions(world["issues"][0]["comments"][0],
                     [GONE_NULL, "这一条我来做，周四前给出合并请求。", "这一条我来做，周五前给出合并请求。"])
        set_versions(world["commitComments"][1], [GONE_EMPTY, "回退这一行会更稳妥，等下一版再一起改。"])
        run = self.audit(world)
        self.assertExit(run, 0)
        self.assertNotIn("有问题", run.text, run.describe())
        counted = [line for line in run.text.splitlines() if "已删的版本" in line]
        self.assertTrue(counted, f"要有一行「已删的版本」和条数\n{run.describe()}")
        self.assertTrue(any(re.search(r"(?<!\d)2(?!\d)", line) for line in counted),
                        f"两个已删的版本要计成 2 条\n{run.describe()}")

    def test_output_never_carries_the_term_or_the_body_text(self):
        """有命中的样例里，全部输出不含那个虚构词，也不含正文的原文。"""
        world = base_world()
        set_versions(world["issues"][1], [f"第一版里提到了 {TERM_PROJECT} 的排期，后来删掉了。", ISSUE_B_NOW])
        set_versions(world["issues"][0]["comments"][1], [dirty(TERM_ACCOUNT), dirty(TERM_MACHINE)])
        set_versions(world["pullRequests"][0]["reviews"][0]["comments"][0], [f"这里和 {TERM_PROJECT} 的写法保持一致就行。"])
        world["pullRequests"][0]["title"] = f"轮询间隔改成可配置（{TERM_PROJECT} 要的）"
        run = self.audit(world)
        self.assertProblem(run)
        self.assertNoLeak(run, world, world["pullRequests"][0]["title"])

    def test_judgement_comes_only_from_privacy_scan(self):
        """不变式：隐私判断只调 skills/lead/scripts/privacy_scan.py 的 text，不另写一套规则。
        把检出里的扫描换成假的：它说干净，带名单词的内容也不报；它说命中，名单里没有的记号也照报。"""
        with self.subTest("扫描说干净就是干净"):
            world = base_world()
            set_versions(world["issues"][0]["comments"][0], [dirty(), CLEAN_REPLACEMENT])
            run = self.audit(world, scanner=FAKE_SCANNER % {"mark": ""})
            self.assertExit(run, 0)
            self.assertNotIn("有问题", run.text, run.describe())
        with self.subTest("扫描说命中就是命中"):
            world = base_world()
            node = world["commitComments"][0]
            set_versions(node, ["这一句里有 plain-harmless-marker 这个记号，真的规则不会认它。"])
            run = self.audit(world, scanner=FAKE_SCANNER % {"mark": "plain-harmless-marker"})
            self.assertProblem(run)
            self.assertLocated(run, node)
            self.assertIn("machine", run.text, f"类别要用扫描打印的那个\n{run.describe()}")

    def test_unreadable_term_list_exits_2(self):
        """名单读不到时退出 2，不当成没有命中；检出里开了「只跑通用规则」也一样。"""
        cases = (
            ("没有名单", None, ()),
            ("没有名单，检出里开了只跑通用规则", None, (("privacy.rulesOnly", "true"),)),
            ("名单不是合法的 JSON", '{"project": [', ()),
        )
        for label, terms, config in cases:
            with self.subTest(label):
                self.assertIncomplete(self.audit(base_world(), terms=terms, git_config=config))


class AttachmentTest(AuditCase):
    SHAPES = (
        ("user-attachments 下的 assets", "https://github.com/user-attachments/assets/3f9a1c2e-7b4d-4e8a-9c1f-5d2b8a6e0f17"),
        ("user-attachments 下的 files", "https://github.com/user-attachments/files/148233971/poll-9c1f5d2b.log.zip"),
        ("githubusercontent.com 下带 assets 的路径",
         "https://objects.githubusercontent.com/assets/148233972/7d2e4b90-51aa-4c3e-8f66-0b9d3c1a2e45.png"),
        ("老样子的 user-images", "https://user-images.githubusercontent.com/148233973/a81c5e07-2f4b-4d19-b3c8.png"),
        ("仓库地址下的 assets", f"{WEB}/assets/148233974/c4e9b1d2-6a3f-4f70-9d15-e2a7b8c06f31"),
        ("仓库地址下的 files", f"{WEB}/files/148233975/export-b7d0e6a3.csv"),
    )

    def test_attachment_link_in_a_body_is_reported(self):
        for label, link in self.SHAPES:
            with self.subTest(label):
                world = base_world()
                node = world["issues"][1]
                set_versions(node, [f"窄屏上的样子：![窄屏截图]({link})\n\n表格最后一列被挤到下一行，其余正常。\n"])
                run = self.audit(world)
                self.assertProblem(run)
                self.assertLocated(run, node)
                self.assertNoLeak(run, world, link.rsplit("/", 1)[1])

    def test_attachment_link_only_in_an_old_version_of_a_comment_is_reported(self):
        """评论改掉以后，传上去的附件地址照样打得开，所以旧版本也查。"""
        world = base_world()
        node = world["issues"][1]["comments"][0]
        link = self.SHAPES[1][1]
        set_versions(node, [f"当时的日志在这里：[poll.log.zip]({link})，先留着备查。", "日志已经整理进工单正文，这里不再重复贴。"])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, node)
        self.assertNoLeak(run, world, link.rsplit("/", 1)[1])


def _set(world, section, key, value):
    world[section][key] = value


def _unprotect(world, name):
    branch_of(world, name)["protected"] = False


# 分支名要整个出现：dev 不能是别的词的一段。
WORD = r"(?<![A-Za-z0-9_-])%s(?![A-Za-z0-9_-])"


class SettingsTest(AuditCase):
    # 每一项：怎么改坏；多出来的那一行要点到的名字（单子里的叫法或接口里的键名，写成正则）。
    CASES = (
        ("密钥扫描关了", lambda world: _set(world, "repo", "secret_scanning", "disabled"), ("密钥扫描", "secret_scanning")),
        ("推送保护关了", lambda world: _set(world, "repo", "secret_scanning_push_protection", "disabled"),
         ("推送保护", "push_protection")),
        ("检查的默认权限是可写", lambda world: _set(world, "workflow", "default_workflow_permissions", "write"),
         ("默认权限", "default_workflow_permissions")),
        ("检查可以批准合并请求", lambda world: _set(world, "workflow", "can_approve_pull_request_reviews", True),
         ("批准", "can_approve_pull_request_reviews")),
        ("仓库变量里有 CI_RUNNER", lambda world: world["variables"].extend([
            {"name": "DEPLOY_ENV", "value": "staging", "created_at": _ts(1), "updated_at": _ts(2)},
            {"name": "CI_RUNNER", "value": "self-hosted", "created_at": _ts(3), "updated_at": _ts(4)}]),
         ("CI_RUNNER",)),
        ("main 没有保护", lambda world: _unprotect(world, "main"), (WORD % "main",)),
        ("dev 没有保护", lambda world: _unprotect(world, "dev"), (WORD % "dev",)),
        ("发言限制不是仅协作者", lambda world: _set(world, "interaction_limits", "limit", "existing_users"),
         ("发言限制", "interaction")),
        ("讨论区开着", lambda world: _set(world, "repo", "has_discussions", True), ("讨论区", "[Dd]iscussions")),
    )

    def assertNamed(self, run, names):
        fresh = self.new_lines(run)
        self.assertTrue(any(re.search("|".join(names), line) for line in fresh),
                        f"不一致的那一项要点名（{'、'.join(names)} 之一）；比全部正常时多出来的行：{fresh}\n{run.describe()}")

    def test_each_broken_setting_is_reported(self):
        for label, spoil, names in self.CASES:
            with self.subTest(label):
                world = base_world()
                spoil(world)
                run = self.audit(world)
                self.assertProblem(run)
                self.assertNamed(run, names)

    def test_interaction_limit_must_be_more_than_30_days_from_expiry(self):
        """样例按当时的时间往后推着生成：离到期 29 天有问题，31 天通过，没设也有问题。"""
        with self.subTest("离到期 29 天"):
            world = base_world()
            world["interaction_limits"]["expires_at"] = iso_in(29)
            run = self.audit(world)
            self.assertProblem(run)
            self.assertNamed(run, ("发言限制", "interaction"))
        with self.subTest("离到期 31 天"):
            world = base_world()
            world["interaction_limits"]["expires_at"] = iso_in(31)
            run = self.audit(world)
            self.assertExit(run, 0)
            self.assertNotIn("有问题", run.text, run.describe())
        with self.subTest("没有设发言限制"):
            world = base_world()
            world["interaction_limits"] = {}
            run = self.audit(world)
            self.assertProblem(run)
            self.assertNamed(run, ("发言限制", "interaction"))


def _author(node):
    node["author"] = actor(OUTSIDER)


class AccountsTest(AuditCase):
    SITES = (
        ("main 上提交的作者", lambda world: set_person(branch_of(world, "main")["commits"][0], "author", OUTSIDER)),
        ("main 上提交的提交人", lambda world: set_person(branch_of(world, "main")["commits"][1], "committer", OUTSIDER)),
        ("只在别的分支上的提交的作者",
         lambda world: set_person(branch_of(world, "issue-12-poll-interval")["commits"][0], "author", OUTSIDER)),
        ("发工单的人", lambda world: _author(world["issues"][1])),
        ("发合并请求的人", lambda world: _author(world["pullRequests"][0])),
        ("在工单下发评论的人", lambda world: _author(world["issues"][0]["comments"][0])),
        ("在合并请求下发评论的人", lambda world: _author(world["pullRequests"][0]["comments"][0])),
        ("发评审的人", lambda world: _author(world["pullRequests"][0]["reviews"][0])),
        ("在提交上发评论的人", lambda world: _author(world["commitComments"][1])),
        ("强推的操作人", lambda world: world["activity"].insert(0, activity(
            "force_push", "refs/heads/issue-42-retry-queue", OUTSIDER, sha_of("replaced-3"), sha_of("kept-3")))),
        ("建分支的操作人", lambda world: world["activity"].insert(0, activity(
            "branch_creation", "refs/heads/drive-by-fix", OUTSIDER, "0" * 40, sha_of("drive-by")))),
    )

    def test_account_outside_the_expected_list_is_reported(self):
        for label, intrude in self.SITES:
            with self.subTest(label):
                world = base_world()
                intrude(world)
                run = self.audit(world)
                self.assertProblem(run)
                self.assertIn(OUTSIDER, run.text, f"要报出期望文件之外的那个账号\n{run.describe()}")

    def test_commit_that_matches_no_account_is_a_problem(self):
        world = base_world()
        row = branch_of(world, "dev")["commits"][0]
        set_person(row, "author", None)
        run = self.audit(world)
        self.assertProblem(run)
        self.assertIn(row["sha"][:7], run.text, f"要说出是哪个提交\n{run.describe()}")


def many_commits_world(count=205):
    """main 上有两百多个提交：不管一页取 30 个还是 100 个，都不止一页。"""
    world = base_world()
    history = [commit(f"long-{index}", f"例行整理第 {index} 批", ALICE if index % 2 else BOB, ALICE)
               for index in range(count)]
    for row in world["branches"]:
        row["commits"] = row["commits"] + history[::-1]
    return world, history[0]


class IncompleteTest(AuditCase):
    def test_failed_gh_call_exits_2_and_does_not_report_pass(self):
        sources = (
            ("仓库信息", {"rest": r"^repos/[^/]+/[^/]+$"}),
            ("检查的默认权限", {"rest": r"/actions/permissions/workflow$"}),
            ("仓库变量", {"rest": r"/actions/variables"}),
            ("分支", {"rest": r"/branches"}),
            ("发言限制", {"rest": r"/interaction-limits$"}),
            ("强推和建分支的记录", {"rest": r"/activity$"}),
            ("提交", {"rest": r"/commits$"}),
            ("内容和历史版本", {"graphql": True}),
        )
        for label, match in sources:
            with self.subTest(label):
                world = base_world()
                world["faults"] = [{**match, "do": "fail"}]
                self.assertIncomplete(self.audit(world))
        with self.subTest("gh 没有登录，每一次调用都失败"):
            world = base_world()
            world["faults"] = [{"any": True, "do": "auth"}]
            self.assertIncomplete(self.audit(world))

    def test_answer_that_is_not_json_exits_2(self):
        cases = (
            ("仓库变量返回半截 JSON", {"rest": r"/actions/variables", "do": "garbage"}),
            ("内容查询返回一张网页", {"graphql": True, "do": "html"}),
        )
        for label, fault in cases:
            with self.subTest(label):
                world = base_world()
                world["faults"] = [fault]
                self.assertIncomplete(self.audit(world))

    def test_answer_of_unexpected_shape_exits_2(self):
        cases = (
            ("仓库信息是数组不是对象", {"rest": r"^repos/[^/]+/[^/]+$", "do": {"body": []}}),
            ("内容查询的 data 是空的", {"graphql": True, "do": {"body": {"data": None}}}),
        )
        for label, fault in cases:
            with self.subTest(label):
                world = base_world()
                world["faults"] = [fault]
                self.assertIncomplete(self.audit(world))

    def test_unfinished_paging_exits_2(self):
        """翻页没翻完：接口说后面还有，下一页却取不到。每一种要翻页的内容各一条。"""
        connections = (
            ("工单列表", ["Repository.issues"]),
            ("合并请求列表", ["Repository.pullRequests"]),
            ("工单下的评论", ["Issue.comments"]),
            ("合并请求下的评论", ["PullRequest.comments"]),
            ("历史版本", ["*.userContentEdits"]),
            ("评审", ["PullRequest.reviews"]),
            ("代码行评论", ["PullRequestReview.comments", "PullRequest.reviewThreads", "PullRequestReviewThread.comments"]),
            ("提交上的评论", ["Repository.commitComments"]),
            ("时间线里的改名记录", ["Issue.timelineItems", "PullRequest.timelineItems"]),
        )
        for label, names in connections:
            with self.subTest(label):
                world = base_world()
                world["faults"] = [{"connection": name} for name in names]
                self.assertIncomplete(self.audit(world))
        with self.subTest("提交的第二页"):
            world, _oldest = many_commits_world()
            world["faults"] = [{"rest": r"/commits$", "page_from": 2, "do": "fail"}]
            self.assertIncomplete(self.audit(world))

    def test_usage_error_exits_2(self):
        run = self.audit(base_world(), "--no-such-option-for-the-audit")
        self.assertExit(run, 2)
        self.assertEqual(run.pass_lines, [], f"用法错的时候不该报通过\n{run.describe()}")


class PagingTest(AuditCase):
    def test_issues_on_every_page_are_scanned(self):
        """工单多于一页：最早的和最新的那一张都带词，不管先取哪头，两页都要查到。"""
        world = base_world()
        world["issues"] = [
            issue(number, f"例行巡检记录 {number}", ALICE if number % 2 else BOB,
                  [f"第 {number} 次例行巡检：轮询、导出、通知三项都正常，没有需要跟进的事。"])
            for number in range(101, 204)
        ]
        first, last = world["issues"][0], world["issues"][-1]
        set_versions(first, [dirty()])
        set_versions(last, [dirty(TERM_ACCOUNT)])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, first)
        self.assertLocated(run, last)
        self.assertNoLeak(run, world)

    def test_comments_beyond_the_first_page_of_one_issue_are_scanned(self):
        world = base_world()
        node = world["issues"][0]
        node["comments"] = [comment(ALICE if index % 2 else BOB, [f"第 {index} 轮回归的结果：三项检查都是绿的，没有新的失败。"])
                            for index in range(1, 104)]
        first, last = node["comments"][0], node["comments"][-1]
        set_versions(first, [dirty()])
        set_versions(last, [dirty()])
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, first)
        self.assertLocated(run, last)
        self.assertNoLeak(run, world)

    def test_history_beyond_the_first_page_of_one_content_is_scanned(self):
        """一条内容的历史多于一页：记录是新的在前，最初那一版在最后一页。"""
        world = base_world()
        node = world["issues"][1]["comments"][0]
        versions = [dirty()] + [f"列宽的结论第 {index} 次修订：改成按内容收缩，最窄不小于 48 像素。" for index in range(2, 104)]
        set_versions(node, versions)
        run = self.audit(world)
        self.assertProblem(run)
        self.assertLocated(run, node)
        self.assertRegex(run.text, r"第\s*1\s*版", run.describe())
        self.assertNoLeak(run, world)

    def test_commits_beyond_the_first_page_are_checked(self):
        world, oldest = many_commits_world()
        set_person(oldest, "author", OUTSIDER)
        run = self.audit(world)
        self.assertProblem(run)
        self.assertIn(OUTSIDER, run.text, f"最早那个提交的作者不在期望文件里，要报出来\n{run.describe()}")



# ══════════════════════════════════════════════════════════════════════
# 资源限额（#286）：工单、合并请求、评审、提交上的评论多起来以后，一页不能再取那么宽
# ══════════════════════════════════════════════════════════════════════
#
# 替身一次查询实际取回的节点超过 RESOURCE_LIMIT（400）就报 `Resource limits for this query exceeded.`。
# 下面的样例按「每一条带多少节点」算好：现在的页宽（工单 100、合并请求 50、提交上的评论 100、单个合并请求的
# 评审 50）一页超过 400，单子给的页宽（工单 25、合并请求 10 到 20、其余同步压低）一页在 400 以内。


def busy_issue(number, comment_count):
    """一张常见的工单：正文改过一次（2 版）、标题改过一次、comment_count 条评论各改过一次（各 2 版）。
    取回的节点：工单 1 + 正文历史 2 + 改名 1 + 评论 comment_count + 评论历史 2×comment_count。"""
    who, other = (ALICE, BOB) if number % 2 else (BOB, ALICE)
    comments = [comment(other if index % 2 else who,
                        [f"第 {number} 批的第 {index} 条跟进：先看导出日志，再定要不要重跑。",
                         f"第 {number} 批的第 {index} 条跟进：导出日志看过了，不用重跑，下一版一起改。"])
                for index in range(1, comment_count + 1)]
    return issue(number, f"导出任务第 {number} 批的跟进", who,
                 [f"第 {number} 批导出有三张表没有生成，先记下来。", f"第 {number} 批导出有三张表没有生成，已经补跑。"],
                 comments=comments, timeline=[renamed(who, f"导出第 {number} 批", f"导出任务第 {number} 批的跟进")])


def busy_pull(number, comment_count, review_count, inline_count):
    """一个常见的合并请求：正文改过一次、标题改过一次、comment_count 条评论、review_count 次评审，每次评审带
    inline_count 条代码行评论；评论、评审、代码行评论都各改过一次（各 2 版）。
    取回的节点：1 + 2 + 1 + 3×comment_count + review_count×(3 + 3×inline_count)。"""
    who, other = (BOB, ALICE) if number % 2 else (ALICE, BOB)
    comments = [comment(other, [f"第 {number} 号改动的第 {index} 条意见：说明里少了回退办法。",
                                f"第 {number} 号改动的第 {index} 条意见：说明里少了回退办法，补上就行。"])
                for index in range(1, comment_count + 1)]
    reviews = [review(other, [f"第 {number} 号改动第 {index} 轮看过，整体可以。",
                              f"第 {number} 号改动第 {index} 轮看过，整体可以，两处小问题见行内。"],
                      comments=[review_comment(other, [f"第 {index} 轮第 {line} 处：这里的上限提成常量。",
                                                       f"第 {index} 轮第 {line} 处：这里的上限提成常量，和设置页共用。"])
                                for line in range(1, inline_count + 1)])
               for index in range(1, review_count + 1)]
    return pull(number, f"导出任务第 {number} 号改动", who,
                [f"第 {number} 号改动：补跑漏掉的三张表。", f"第 {number} 号改动：补跑漏掉的三张表，并加上重试。"],
                comments=comments, reviews=reviews,
                timeline=[renamed(who, f"第 {number} 号改动（草稿）", f"导出任务第 {number} 号改动")])


def clean_now(node, text):
    """把一条内容的最初那一版换成 text（通常带词），现在这一版照旧干净：命中只在第 1 版。"""
    return set_versions(node, [text, node["body"]])


class ResourceLimitTest(AuditCase):
    """要做的事「修 tools/public_audit.py」、验收第 3 条：四个查询压低页宽后，涨到这个规模也一页不超限；
    单页仍超限时自动降页宽或拆开查，照样查全。翻页照旧用 `$endCursor`（替身里 --paginate 不带它会直接失败）。"""

    def assertNeverLimited(self, run):
        """这一次巡查里没有哪一次查询因为一页取回太多被 GitHub（替身）拒掉。"""
        limited = [f"gh {shlex.join(call['argv'])[:160]}… 取回 {call.get('fetched')}"
                   for call in run.calls if call.get("limited")]
        self.assertEqual(limited, [], f"页宽没压下来：这些查询一页取回的超过了资源上限\n{run.describe()}")

    def assertFound(self, run, world, *nodes):
        """查全了：有问题、退出 1，带词的每一条都点到了，输出不带原文。"""
        self.assertProblem(run)
        for node in nodes:
            self.assertLocated(run, node)
        self.assertNoLeak(run, world)

    def test_issues_grown_to_120_are_read_in_pages_under_the_limit(self):
        """120 张工单，每张 10 个节点：一页 100 张是 1,000 个，超限；一页 25 张是 250 个。
        最早那张的正文第 1 版、最新那张的第 2 条评论第 1 版带词，两头都要查到。"""
        world = base_world()
        world["issues"] = [busy_issue(number, 2) for number in range(101, 221)]
        first, last = world["issues"][0], world["issues"][-1]
        clean_now(first, dirty())
        clean_now(last["comments"][1], dirty(TERM_ACCOUNT))
        run = self.audit(world)
        self.assertNeverLimited(run)
        self.assertFound(run, world, first, last["comments"][1])

    def test_pull_requests_grown_to_45_are_read_in_pages_under_the_limit(self):
        """45 个合并请求，每个 13 个节点：一页 50 个是 585 个，超限；一页 20 个是 260 个。"""
        world = base_world()
        world["pullRequests"] = [busy_pull(number, 1, 1, 1) for number in range(301, 346)]
        first, last = world["pullRequests"][0], world["pullRequests"][-1]
        clean_now(first["reviews"][0], dirty())
        clean_now(last["reviews"][0]["comments"][0], dirty(TERM_MACHINE))
        run = self.audit(world)
        self.assertNeverLimited(run)
        self.assertFound(run, world, first["reviews"][0], last["reviews"][0]["comments"][0])

    def test_commit_comments_grown_to_130_are_read_in_pages_under_the_limit(self):
        """130 条提交上的评论，每条改过三次（4 版）、5 个节点：一页 100 条是 500 个，超限；一页 25 条是 125 个。"""
        def versions(index):
            return [f"第 {index} 条：这个提交之后导出顺序变了。", f"第 {index} 条：这个提交之后导出顺序变了，发版说明要提。",
                    f"第 {index} 条：导出顺序的变化已经写进发版说明。", f"第 {index} 条：发版说明已更新，这一条可以关了。"]

        world = base_world()
        shas = [row["sha"] for row in branch_of(world, "dev")["commits"]]
        world["commitComments"] = [commit_comment(shas[index % len(shas)], ALICE if index % 2 else BOB, versions(index))
                                   for index in range(1, 131)]
        first, last = world["commitComments"][0], world["commitComments"][-1]
        set_versions(first, [dirty()] + versions(1)[1:])
        set_versions(last, [dirty(TERM_ACCOUNT)] + versions(130)[1:])
        run = self.audit(world)
        self.assertNeverLimited(run)
        self.assertFound(run, world, first, last)

    def test_reviews_of_one_pull_request_grown_to_80_are_read_in_pages_under_the_limit(self):
        """一个合并请求有 80 次评审，每次带 2 条代码行评论、都改过一次，每次评审 9 个节点。合并请求那一页只带前 20 次，
        其余 60 次另查：一页 50 次是 450 个，超限；一页 25 次是 225 个。另查的第一页和最后一页各有一处带词。"""
        world = base_world()
        heavy = busy_pull(401, 0, 80, 2)
        world["pullRequests"] = world["pullRequests"] + [heavy]
        early, late = heavy["reviews"][30], heavy["reviews"][79]
        clean_now(early, dirty())
        clean_now(late["comments"][1], dirty(TERM_ACCOUNT))
        run = self.audit(world)
        self.assertNeverLimited(run)
        self.assertFound(run, world, early, late["comments"][1])

    def test_a_page_still_over_the_limit_is_fetched_narrower(self):
        """评论特别多的时候，压低以后的页宽一页也可能超限：要自动降页宽或拆开查，查全以后照常报，不能退出 2。
        工单：40 张，每张 16 条评论、52 个节点，一页 10 张就是 520 个。
        合并请求：20 个，每个 3 条评论、3 次评审各带 3 条代码行评论、49 个节点，一页 10 个就是 490 个。"""
        cases = (
            ("工单", "issues", [busy_issue(number, 16) for number in range(501, 541)]),
            ("合并请求", "pullRequests", [busy_pull(number, 3, 3, 3) for number in range(601, 621)]),
        )
        for label, key, rows in cases:
            with self.subTest(label):
                world = base_world()
                world[key] = rows
                first, last = rows[0], rows[-1]
                if key == "issues":
                    targets = (clean_now(first, dirty()), clean_now(last["comments"][-1], dirty(TERM_ACCOUNT)))
                else:
                    targets = (clean_now(first["comments"][0], dirty()),
                               clean_now(last["reviews"][-1]["comments"][-1], dirty(TERM_ACCOUNT)))
                run = self.audit(world)
                self.assertFound(run, world, *targets)

if __name__ == "__main__":
    if sys.argv[1:2] == ["--fake-gh"]:
        sys.exit(fake_gh_main(sys.argv[2:]))
    unittest.main()
