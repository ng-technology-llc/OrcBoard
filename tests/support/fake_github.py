#!/usr/bin/env python3
"""测试用的假 `gh`：按资源建模，带调用计数、条件读和两种额度（#56）。

直接跑这个文件就是假 `gh`（`install_fake_gh` 把它装到 `run` 的 `PATH` 上）；被测试 `import` 时提供摆世界的
函数（`new_world`、`add_issue` 一类）和读账的函数（`calls`、`spent`）。

状态是一个 JSON 文件，路径由环境变量 `ORCBOARD_FAKE_GH_STATE` 给；读写加文件锁，写时先写临时文件再
`os.replace`。每次被测程序起的 `gh` 往状态旁边的 `gh-calls.jsonl` 追加一行：参数、退出码、HTTP 码、扣的额度。
摆世界的函数和 `add-comment` 小命令不记账、不扣额度。

和真 GitHub 必须一致的几点（「省调用」那张单拿它当尺子）：304 不扣额度，`api rate_limit` 不扣额度，其余每次
调用扣 1；`issue`、`pr`、`repo view`、`api graphql` 扣 `graphql`，`api <REST 路径>` 和 `run` 扣 `core`。
额度不会自己恢复：设回去就是再调一次 `set_quota`。

ETag 由响应正文算出，内容一改就换。假程序不判隐私、不判密钥：那是外壳和 `gh_guard.py` 的事。
只用标准库，不联网。
"""

import argparse
import contextlib
import fcntl
import hashlib
import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import parse_qsl, urlencode, urlsplit

STATE_ENV = "ORCBOARD_FAKE_GH_STATE"
CALLS_NAME = "gh-calls.jsonl"
DEFAULT_REPO = "example-org/demo"
DEFAULT_QUOTA = 5000
API_ROOT = "https://api.github.com/"
WEB_ROOT = "https://github.com/"
ZERO_TIME = "0001-01-01T00:00:00Z"
RATE_LIMIT_TEXT = "API rate limit exceeded for user ID 1."
QUOTA_KINDS = ("core", "graphql")
FAILED_CONCLUSIONS = ("failure", "cancelled", "timed_out", "startup_failure")

_REASONS = {200: "OK", 202: "Accepted", 304: "Not Modified", 403: "Forbidden", 404: "Not Found",
            422: "Unprocessable Entity"}


# ---------------------------------------------------------------------------------------------- 状态文件


@contextlib.contextmanager
def _locked(path):
    path = Path(path)
    with open(f"{path}.lock", "a+", encoding="utf-8") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def _write(path, state):
    path = Path(path)
    fd, tmp = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=path.parent)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(state, handle, ensure_ascii=False, indent=1, sort_keys=True)
        os.replace(tmp, path)
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(tmp)
        raise


@contextlib.contextmanager
def _edit(path):
    """读出状态交给调用方改，退出时写回。"""
    with _locked(path):
        state = _read(path)
        yield state
        _write(path, state)


def _calls_path(path):
    return Path(path).parent / CALLS_NAME


# ---------------------------------------------------------------------------------------------- 时间


def _iso(epoch):
    return datetime.fromtimestamp(int(epoch), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _to_epoch(value):
    if isinstance(value, (int, float)):
        return float(value)
    if isinstance(value, datetime):
        moment = value if value.tzinfo else value.replace(tzinfo=timezone.utc)
        return moment.timestamp()
    text = str(value).strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    moment = datetime.fromisoformat(text)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.timestamp()


def _as_time(value):
    """测试给的时间：字符串原样用，datetime 和秒数换成 ISO。"""
    if value is None or isinstance(value, str):
        return value
    return _iso(_to_epoch(value))


def _now_epoch(state):
    clock = state.get("clock") or {}
    if clock.get("at") is not None:
        return int(_to_epoch(clock["at"]))
    return int(time.time()) + int(clock.get("after_now") or 0)


def _now(state):
    return _iso(_now_epoch(state))


def _later(a, b):
    if not a:
        return b
    if not b:
        return a
    return a if _to_epoch(a) >= _to_epoch(b) else b


# ---------------------------------------------------------------------------------------------- 摆世界


def _next_id(state):
    state["next_id"] += 1
    return state["next_id"]


def _sha(text):
    return hashlib.sha1(text.encode("utf-8")).hexdigest()


def _quota(limit=DEFAULT_QUOTA, remaining=DEFAULT_QUOTA, reset=None):
    return {"limit": int(limit), "remaining": int(remaining),
            "reset": int(reset) if reset is not None else int(time.time()) + 3600}


def new_world(path, *, repo=DEFAULT_REPO):
    """建一个空世界，两种额度各 5000；返回状态文件路径。"""
    path = Path(path)
    path.parent.mkdir(parents=True, exist_ok=True)
    owner = repo.partition("/")[0]
    state = {
        "repo": repo,
        "default_branch": "main",
        "viewer": owner,
        "clock": {"at": None, "after_now": 0},
        "quota": {kind: _quota() for kind in QUOTA_KINDS},
        "next_id": 1000,
        "issues": {},
        "prs": {},
        "runs": {},
        "runners": [],
    }
    with _locked(path):
        _write(path, state)
    return path


def _number_taken(state, n):
    return str(n) in state["issues"] or str(n) in state["prs"]


def add_issue(path, n, *, title, body="", state="OPEN", labels=(), created_at=None, state_reason=None):
    """加单。"""
    with _edit(path) as world:
        if _number_taken(world, n):
            raise ValueError(f"编号 {n} 已经有单或合并请求")
        created = _as_time(created_at) or _now(world)
        status = state.upper()
        closed = status == "CLOSED"
        world["issues"][str(n)] = {
            "number": int(n), "title": title, "body": body, "state": status,
            "state_reason": state_reason or ("COMPLETED" if closed else None),
            "labels": list(labels), "author": world["viewer"],
            "created_at": created, "updated_at": created, "closed_at": created if closed else None,
            "comments": [],
        }


def _check(entry):
    name, status, conclusion = entry
    return {"name": name, "status": str(status).lower(),
            "conclusion": str(conclusion).lower() if conclusion else None}


def add_pr(path, n, *, title, head_ref, head_sha, base="dev", body="", state="OPEN", mergeable="MERGEABLE",
           draft=False, checks=(), closes=(), files=(), created_at=None):
    """加合并请求；`checks` 是 `(名字, 状态, 结论)` 的列表，`closes` 是它关联的单号，`files` 是改了的文件。"""
    with _edit(path) as world:
        if _number_taken(world, n):
            raise ValueError(f"编号 {n} 已经有单或合并请求")
        created = _as_time(created_at) or _now(world)
        status = state.upper()
        merged = status == "MERGED"
        world["prs"][str(n)] = {
            "number": int(n), "title": title, "body": body, "head_ref": head_ref, "head_sha": head_sha,
            "base": base, "state": status, "mergeable": mergeable, "draft": bool(draft),
            "checks": [_check(entry) for entry in checks], "closes": [int(x) for x in closes],
            "files": list(files), "author": world["viewer"], "comments": [],
            "created_at": created, "updated_at": created,
            "closed_at": created if status != "OPEN" else None,
            "merged_at": created if merged else None,
            "merge_commit": _sha(f"merge:{n}:{head_sha}") if merged else None,
        }


def add_comment(path, n, *, author, body, kind="issue", created_at=None):
    """加留言；返回它的 REST `id`。"""
    with _edit(path) as world:
        return _put_comment(world, n, author=author, body=body, kind=kind, created_at=_as_time(created_at))


def _put_comment(world, n, *, author, body, kind, created_at=None):
    table = {"issue": "issues", "pr": "prs"}.get(kind)
    if table is None:
        raise ValueError(f"kind 要是 issue 或 pr：{kind!r}")
    record = world[table].get(str(n))
    if record is None:
        raise ValueError(f"没有编号 {n} 的{'单' if kind == 'issue' else '合并请求'}")
    created = created_at or _now(world)
    comment_id = _next_id(world)
    record["comments"].append(
        {"id": comment_id, "author": author, "body": body, "created_at": created, "updated_at": created})
    record["updated_at"] = _later(record["updated_at"], created)
    return comment_id


def add_run(path, run_id, *, name, head_sha, branch, event="push", status="completed", conclusion="success",
            attempt=1, jobs=(), log_failed=""):
    """加运行；`jobs` 是 `(名字, 结论)` 的列表。"""
    with _edit(path) as world:
        if str(run_id) in world["runs"]:
            raise ValueError(f"运行 {run_id} 已经有了")
        now = _now(world)
        status = status.lower()
        job_rows = []
        for job_name, job_conclusion in jobs:
            done = bool(job_conclusion)
            job_rows.append({
                "id": _next_id(world), "name": job_name,
                "status": "completed" if done else ("queued" if status == "queued" else "in_progress"),
                "conclusion": str(job_conclusion).lower() if done else None,
            })
        snapshot = {"status": status, "conclusion": conclusion.lower() if conclusion else None, "jobs": job_rows}
        world["runs"][str(run_id)] = {
            "id": int(run_id), "name": name, "workflow": name, "head_sha": head_sha, "branch": branch,
            "event": event, "attempt": int(attempt), "log_failed": log_failed,
            "created_at": now, "updated_at": now,
            "attempts": {str(a): json.loads(json.dumps(snapshot)) for a in range(1, int(attempt) + 1)},
        }


def set_quota(path, kind, *, remaining, reset=None, limit=DEFAULT_QUOTA):
    """设一种额度（`core` 或 `graphql`）。"""
    if kind not in QUOTA_KINDS:
        raise ValueError(f"额度只有 core 和 graphql：{kind!r}")
    with _edit(path) as world:
        world["quota"][kind] = _quota(limit, remaining, reset)


def set_clock(path, *, at=None, after_now=None):
    """设钟：`at` 定在某个时间；`after_now` 跟着真时间走、再加 N 秒；都不给就是真时间。"""
    if at is not None and after_now is not None:
        raise ValueError("at 和 after_now 只给一个")
    with _edit(path) as world:
        world["clock"] = {"at": _as_time(at), "after_now": int(after_now or 0)}


def load(path):
    """读出状态。"""
    with _locked(path):
        return _read(path)


def calls(path):
    """被测程序起的全部 `gh` 调用，照先后。"""
    log = _calls_path(path)
    if not log.exists():
        return []
    with _locked(path):
        lines = log.read_text(encoding="utf-8").splitlines()
    return [json.loads(line) for line in lines if line.strip()]


def spent(path, kind=None):
    """扣了额度的调用次数；`kind` 不给时两种合计。"""
    return sum(1 for call in calls(path) if call["quota"] and (kind is None or call["quota"] == kind))


def install_fake_gh(path):
    """把这个文件当 `gh` 装到以后每次 `run` 的 `PATH` 上，状态文件是 `path`；返回装它的目录。"""
    from . import run

    return run.install_fake("gh", Path(__file__), STATE_ENV, path)


# ---------------------------------------------------------------------------------------------- 一次调用


class Usage(Exception):
    """调用写法不认识：退出 2。"""


class Result:
    def __init__(self, code=0, out="", err="", http=None, quota=None):
        self.code, self.out, self.err, self.http, self.quota = code, out, err, http, quota


def _option_parser(argv, spec, *, allow_positionals=True):
    """按 spec（选项名 → (规范名, 带值, 可重复)）拆参数；不认识的选项抛 Usage。"""
    values, positionals = {}, []
    words = list(argv)
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word.startswith("-") and word != "-":
            name, eq, inline = word.partition("=")
            if name not in spec:
                raise Usage(word)
            canonical, takes_value, repeated = spec[name]
            if takes_value:
                if eq:
                    value = inline
                elif index < len(words):
                    value = words[index]
                    index += 1
                else:
                    raise Usage(word)
            else:
                if eq:
                    raise Usage(word)
                value = True
            if repeated:
                values.setdefault(canonical, []).append(value)
            else:
                values[canonical] = value
        else:
            if not allow_positionals:
                raise Usage(word)
            positionals.append(word)
    return values, positionals


def _opt(*names, value=True, repeated=False):
    return {name: (names[-1].lstrip("-"), value, repeated) for name in names}


_REPO = _opt("-R", "--repo")
_JSON = {**_opt("--json"), **_opt("-q", "--jq"), **_opt("-t", "--template")}


def _same_repo(state, given):
    if given is None:
        return True
    given = given.removeprefix(WEB_ROOT).removesuffix(".git").strip("/")
    return given.lower() == state["repo"].lower()


def _no_repo(given):
    return Result(1, err=f"GraphQL: Could not resolve to a Repository with the name '{given}'. (repository)\n")


def _not_found_number(n):
    return Result(1, err=f"GraphQL: Could not resolve to an issue or pull request with the number of {n}. "
                         "(repository.issueOrPullRequest)\n")


def _jq(value, expression):
    if expression not in (".state", ".body"):
        raise Usage(f"--jq {expression}")
    if not isinstance(value, dict):
        raise Usage(f"--jq {expression}")
    picked = value.get(expression[1:])
    if picked is None:
        return "null\n"
    if isinstance(picked, str):
        return picked + "\n"
    return json.dumps(picked, ensure_ascii=False) + "\n"


def _select(record, fields, builders):
    unknown = [field for field in fields if field not in builders]
    if unknown:
        names = ", ".join(unknown)
        available = "\n  ".join(sorted(builders))
        raise _UnknownField(f"fake gh: unknown JSON field: {names}\nAvailable fields:\n  {available}\n")
    return {field: builders[field](record) for field in fields}


class _UnknownField(Exception):
    pass


def _fields(options, builders):
    """`--json` 点的字段；没给 `--json` 是 None。不认识的字段在读任何东西之前就报。"""
    if "json" not in options:
        return None
    fields = [part.strip() for part in str(options["json"]).split(",") if part.strip()]
    if not fields:
        raise Usage("--json")
    unknown = [field for field in fields if field not in builders]
    if unknown:
        _select({}, unknown, builders)
    return fields


def _json_out(value, options):
    if "jq" in options:
        return _jq(value, options["jq"])
    if "template" in options:
        raise Usage(f"--template {options['template']}")
    return json.dumps(value, ensure_ascii=False) + "\n"


def _web(state, *parts):
    return WEB_ROOT + state["repo"] + "/" + "/".join(str(part) for part in parts)


def _node(prefix, number):
    return f"{prefix}_kwDOFAKE{number}"


def _repo_ref(state):
    owner, _, name = state["repo"].partition("/")
    return {"id": _node("R", 1), "name": name, "owner": {"id": _node("U", 1), "login": owner}}


def _person(login):
    return {"id": _node("U", sum(login.encode("utf-8"))), "is_bot": False, "login": login, "name": ""}


def _association(state, login):
    return "OWNER" if login in (state["viewer"], state["repo"].partition("/")[0]) else "NONE"


def _comment_url(state, record, comment):
    kind = "pull" if "head_sha" in record else "issues"
    return _web(state, kind, record["number"]) + f"#issuecomment-{comment['id']}"


def _gql_comments(state, record):
    return [{
        "id": _node("IC", comment["id"]),
        "author": {"login": comment["author"]},
        "authorAssociation": _association(state, comment["author"]),
        "body": comment["body"],
        "createdAt": comment["created_at"],
        "includesCreatedEdit": False,
        "isMinimized": False,
        "minimizedReason": "",
        "reactionGroups": [],
        "url": _comment_url(state, record, comment),
        "viewerDidAuthor": comment["author"] == state["viewer"],
    } for comment in record["comments"]]


def _gql_labels(record):
    return [{"id": _node("LA", sum(label.encode("utf-8"))), "name": label, "description": "", "color": "ededed"}
            for label in record["labels"]]


def _pr_ref(state, pr):
    return {"id": _node("PR", pr["number"]), "number": pr["number"], "url": _web(state, "pull", pr["number"]),
            "repository": _repo_ref(state)}


def _issue_ref(state, issue_number):
    return {"id": _node("I", issue_number), "number": issue_number, "url": _web(state, "issues", issue_number),
            "repository": _repo_ref(state)}


def _issue_builders(state):
    def closed_by(issue):
        return [_pr_ref(state, pr) for pr in _sorted_prs(state)
                if pr["state"] == "MERGED" and issue["number"] in pr["closes"]]

    return {
        "author": lambda r: _person(r["author"]),
        "body": lambda r: r["body"],
        "closedAt": lambda r: r["closed_at"],
        "closedByPullRequestsReferences": closed_by,
        "comments": lambda r: _gql_comments(state, r),
        "createdAt": lambda r: r["created_at"],
        "id": lambda r: _node("I", r["number"]),
        "labels": _gql_labels,
        "number": lambda r: r["number"],
        "state": lambda r: r["state"],
        "stateReason": lambda r: r["state_reason"] or "",
        "title": lambda r: r["title"],
        "updatedAt": lambda r: r["updated_at"],
        "url": lambda r: _web(state, "issues", r["number"]),
    }


def _rollup(check):
    done = check["status"] == "completed"
    return {
        "__typename": "CheckRun",
        "completedAt": "2000-01-01T00:00:00Z" if done else ZERO_TIME,
        "conclusion": (check["conclusion"] or "").upper(),
        "detailsUrl": f"{WEB_ROOT}example-org/checks/{check['name']}",
        "name": check["name"],
        "startedAt": "2000-01-01T00:00:00Z",
        "status": check["status"].upper(),
        "workflowName": "CI",
    }


def _pr_builders(state):
    return {
        "author": lambda r: _person(r["author"]),
        "baseRefName": lambda r: r["base"],
        "body": lambda r: r["body"],
        "closedAt": lambda r: r["closed_at"],
        "closingIssuesReferences": lambda r: [_issue_ref(state, n) for n in r["closes"]],
        "comments": lambda r: _gql_comments(state, r),
        "createdAt": lambda r: r["created_at"],
        "files": lambda r: [{"path": f, "additions": 1, "deletions": 0} for f in r["files"]],
        "headRefName": lambda r: r["head_ref"],
        "headRefOid": lambda r: r["head_sha"],
        "id": lambda r: _node("PR", r["number"]),
        "isDraft": lambda r: r["draft"],
        "labels": lambda r: [],
        "mergeCommit": lambda r: {"oid": r["merge_commit"]} if r["merge_commit"] else None,
        "mergeable": lambda r: r["mergeable"],
        "mergedAt": lambda r: r["merged_at"],
        "number": lambda r: r["number"],
        "state": lambda r: r["state"],
        "statusCheckRollup": lambda r: [_rollup(check) for check in r["checks"]],
        "title": lambda r: r["title"],
        "updatedAt": lambda r: r["updated_at"],
        "url": lambda r: _web(state, "pull", r["number"]),
    }


def _run_builders(state):
    def current(r):
        return r["attempts"][str(r["attempt"])]

    def jobs(r):
        return [{"completedAt": "2000-01-01T00:00:00Z" if job["status"] == "completed" else ZERO_TIME,
                 "conclusion": job["conclusion"] or "", "databaseId": job["id"], "name": job["name"],
                 "startedAt": "2000-01-01T00:00:00Z", "status": job["status"], "steps": [],
                 "url": _web(state, "actions/runs", r["id"], "job", job["id"])}
                for job in current(r)["jobs"]]

    return {
        "attempt": lambda r: r["attempt"],
        "conclusion": lambda r: current(r)["conclusion"] or "",
        "createdAt": lambda r: r["created_at"],
        "databaseId": lambda r: r["id"],
        "displayTitle": lambda r: r["name"],
        "event": lambda r: r["event"],
        "headBranch": lambda r: r["branch"],
        "headSha": lambda r: r["head_sha"],
        "jobs": jobs,
        "name": lambda r: r["name"],
        "number": lambda r: r["id"] % 1000,
        "startedAt": lambda r: r["created_at"],
        "status": lambda r: current(r)["status"],
        "updatedAt": lambda r: r["updated_at"],
        "url": lambda r: _web(state, "actions/runs", r["id"]),
        "workflowDatabaseId": lambda r: 1,
        "workflowName": lambda r: r["workflow"],
    }


def _number(word):
    text = str(word).lstrip("#")
    if not text.isdigit():
        raise Usage(word)
    return int(text)


def _sorted_issues(state):
    return sorted(state["issues"].values(), key=lambda r: (_to_epoch(r["created_at"]), r["number"]), reverse=True)


def _sorted_prs(state):
    return sorted(state["prs"].values(), key=lambda r: (_to_epoch(r["created_at"]), r["number"]), reverse=True)


def _limit(options, default):
    raw = options.get("limit", default)
    try:
        value = int(raw)
    except (TypeError, ValueError):
        raise Usage(f"--limit {raw}") from None
    if value < 1:
        raise Usage(f"--limit {raw}")
    return value


def _cmd_issue(state, words):
    if not words:
        raise Usage("issue")
    action, rest = words[0], words[1:]
    if action == "view":
        options, positionals = _option_parser(rest, {**_REPO, **_JSON, **_opt("-c", "--comments", value=False)})
        if len(positionals) != 1:
            raise Usage("issue view")
        n = _number(positionals[0])
        fields = _fields(options, _issue_builders(state))
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        record = state["issues"].get(str(n)) or state["prs"].get(str(n))
        if record is None:
            return _not_found_number(n)
        builders = _issue_builders(state) if "head_sha" not in record else _pr_builders(state)
        if fields is None:
            return Result(0, f"title:\t{record['title']}\nstate:\t{record['state']}\n--\n{record['body']}\n")
        return Result(0, _json_out(_select(record, fields, builders), options))
    if action == "list":
        options, positionals = _option_parser(rest, {
            **_REPO, **_JSON, **_opt("-s", "--state"), **_opt("-l", "--label", repeated=True),
            **_opt("-L", "--limit"), **_opt("-S", "--search")}, allow_positionals=False)
        builders = _issue_builders(state)
        fields = _fields(options, builders)
        wanted = options.get("state", "open").lower()
        if wanted not in ("open", "closed", "all"):
            raise Usage(f"--state {wanted}")
        limit = _limit(options, 30)
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        rows = [r for r in _sorted_issues(state) if wanted == "all" or r["state"].lower() == wanted]
        for label in options.get("label", []):
            rows = [r for r in rows if label in r["labels"]]
        if "search" in options:
            rows = [r for r in rows if _matches_search(state, r, options["search"])]
        rows = rows[:limit]
        if fields is None:
            return Result(0, "".join(f"{r['number']}\t{r['state']}\t{r['title']}\t{','.join(r['labels'])}\t"
                                     f"{r['updated_at']}\n" for r in rows))
        return Result(0, _json_out([_select(r, fields, builders) for r in rows], options))
    if action == "comment":
        options, positionals = _option_parser(rest, {**_REPO, **_opt("-b", "--body"), **_opt("-F", "--body-file")})
        if len(positionals) != 1 or ("body" in options) == ("body-file" in options):
            raise Usage("issue comment")
        n = _number(positionals[0])
        body = options["body"] if "body" in options else _read_body(options["body-file"])
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        kind = "issue" if str(n) in state["issues"] else "pr" if str(n) in state["prs"] else None
        if kind is None:
            return _not_found_number(n)
        _put_comment(state, n, author=state["viewer"], body=body, kind=kind)
        record = state["issues" if kind == "issue" else "prs"][str(n)]
        comment = record["comments"][-1]
        return Result(0, _comment_url(state, record, comment) + "\n")
    if action == "close":
        options, positionals = _option_parser(rest, {**_REPO, **_opt("-c", "--comment"), **_opt("-r", "--reason")})
        if len(positionals) != 1:
            raise Usage("issue close")
        n = _number(positionals[0])
        reason = options.get("reason", "completed").lower()
        if reason not in ("completed", "not planned"):
            raise Usage(f"--reason {options['reason']}")
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        issue = state["issues"].get(str(n))
        if issue is None:
            return _not_found_number(n)
        if issue["state"] == "CLOSED":
            return Result(0, err=f"! Issue #{n} ({issue['title']}) is already closed\n")
        if "comment" in options:
            _put_comment(state, n, author=state["viewer"], body=options["comment"], kind="issue")
        now = _now(state)
        issue.update(state="CLOSED", state_reason="NOT_PLANNED" if reason == "not planned" else "COMPLETED",
                     closed_at=now, updated_at=_later(issue["updated_at"], now))
        return Result(0, err=f"✓ Closed issue #{n} ({issue['title']})\n")
    raise Usage("issue " + action)


def _read_body(source):
    if source == "-":
        return sys.stdin.read()
    return Path(source).read_text(encoding="utf-8")


def _matches_search(state, record, query):
    """`--search` 只认几种：`head:`、`base:`、`merged:>=日期`、`is:open|closed|merged`，其余的词都要出现在标题或正文里。"""
    text = f"{record.get('title', '')}\n{record.get('body', '')}".lower()
    for word in query.split():
        key, colon, value = word.partition(":")
        if colon and key == "head":
            if record.get("head_ref") != value:
                return False
        elif colon and key == "base":
            if record.get("base") != value:
                return False
        elif colon and key == "merged" and value.startswith(">="):
            if not record.get("merged_at") or _to_epoch(record["merged_at"]) < _to_epoch(value[2:] + "T00:00:00Z"):
                return False
        elif colon and key == "is":
            if record.get("state", "").lower() != value.lower():
                return False
        elif word.lower() not in text:
            return False
    return True


def _find_pr(state, word):
    if str(word).lstrip("#").isdigit():
        return state["prs"].get(str(int(str(word).lstrip("#"))))
    matches = [pr for pr in _sorted_prs(state) if pr["head_ref"] == word]
    open_first = [pr for pr in matches if pr["state"] == "OPEN"] or matches
    return open_first[0] if open_first else None


def _no_pr(word):
    return Result(1, err=f"no pull requests found for branch \"{word}\"\n" if not str(word).lstrip("#").isdigit()
                  else f"GraphQL: Could not resolve to a PullRequest with the number of {str(word).lstrip('#')}. "
                       "(repository.pullRequest)\n")


def _cmd_pr(state, words):
    if not words:
        raise Usage("pr")
    action, rest = words[0], words[1:]
    if action == "view":
        options, positionals = _option_parser(rest, {**_REPO, **_JSON, **_opt("-c", "--comments", value=False)})
        if len(positionals) != 1:
            raise Usage("pr view")
        builders = _pr_builders(state)
        fields = _fields(options, builders)
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        pr = _find_pr(state, positionals[0])
        if pr is None:
            return _no_pr(positionals[0])
        if fields is None:
            return Result(0, f"title:\t{pr['title']}\nstate:\t{pr['state']}\n--\n{pr['body']}\n")
        return Result(0, _json_out(_select(pr, fields, builders), options))
    if action == "list":
        options, _ = _option_parser(rest, {
            **_REPO, **_JSON, **_opt("-s", "--state"), **_opt("-H", "--head"), **_opt("-B", "--base"),
            **_opt("-L", "--limit"), **_opt("-S", "--search"), **_opt("-l", "--label", repeated=True)},
            allow_positionals=False)
        builders = _pr_builders(state)
        fields = _fields(options, builders)
        wanted = options.get("state", "open").lower()
        if wanted not in ("open", "closed", "merged", "all"):
            raise Usage(f"--state {wanted}")
        limit = _limit(options, 30)
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        rows = [pr for pr in _sorted_prs(state)
                if wanted == "all" or pr["state"].lower() == wanted
                or (wanted == "closed" and pr["state"] == "MERGED")]
        if "head" in options:
            rows = [pr for pr in rows if pr["head_ref"] == options["head"]]
        if "base" in options:
            rows = [pr for pr in rows if pr["base"] == options["base"]]
        if options.get("label"):
            rows = []
        if "search" in options:
            rows = [pr for pr in rows if _matches_search(state, pr, options["search"])]
        rows = rows[:limit]
        if fields is None:
            return Result(0, "".join(f"{pr['number']}\t{pr['title']}\t{pr['head_ref']}\t{pr['state']}\n"
                                     for pr in rows))
        return Result(0, _json_out([_select(pr, fields, builders) for pr in rows], options))
    if action == "diff":
        options, positionals = _option_parser(rest, {**_REPO, **_opt("--name-only", value=False)})
        if len(positionals) != 1:
            raise Usage("pr diff")
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        pr = _find_pr(state, positionals[0])
        if pr is None:
            return _no_pr(positionals[0])
        if options.get("name-only"):
            return Result(0, "".join(f"{f}\n" for f in pr["files"]))
        return Result(0, "".join(f"diff --git a/{f} b/{f}\n--- a/{f}\n+++ b/{f}\n@@ -0,0 +1 @@\n+changed\n"
                                 for f in pr["files"]))
    if action == "merge":
        options, positionals = _option_parser(rest, {
            **_REPO, **_opt("-s", "--squash", value=False), **_opt("-m", "--merge", value=False),
            **_opt("-r", "--rebase", value=False), **_opt("--match-head-commit"),
            **_opt("-d", "--delete-branch", value=False), **_opt("--admin", value=False),
            **_opt("--auto", value=False)})
        if len(positionals) != 1:
            raise Usage("pr merge")
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        pr = _find_pr(state, positionals[0])
        if pr is None:
            return _no_pr(positionals[0])
        n = pr["number"]
        if pr["state"] == "MERGED":
            return Result(1, err=f"X Pull request #{n} ({pr['title']}) was already merged\n")
        if pr["state"] != "OPEN":
            return Result(1, err=f"X Pull request #{n} ({pr['title']}) is closed\n")
        if pr["draft"]:
            return Result(1, err=f"X Pull request #{n} is still a draft\n")
        expected = options.get("match-head-commit")
        if expected is not None and expected != pr["head_sha"]:
            return Result(1, err="GraphQL: Head branch was modified. Review and try the merge again. "
                                 "(mergePullRequest)\n")
        if pr["mergeable"] == "CONFLICTING":
            return Result(1, err=f"X Pull request #{n} is not mergeable: the merge commit cannot be cleanly "
                                 "created.\n")
        now = _now(state)
        pr.update(state="MERGED", merged_at=now, closed_at=now, updated_at=_later(pr["updated_at"], now),
                  merge_commit=_sha(f"merge:{n}:{pr['head_sha']}"))
        if pr["base"] == state["default_branch"]:
            for issue_number in pr["closes"]:
                issue = state["issues"].get(str(issue_number))
                if issue and issue["state"] == "OPEN":
                    issue.update(state="CLOSED", state_reason="COMPLETED", closed_at=now,
                                 updated_at=_later(issue["updated_at"], now))
        how = "Rebased and merged" if options.get("rebase") else (
            "Merged" if options.get("merge") else "Squashed and merged")
        return Result(0, err=f"✓ {how} pull request #{n} ({pr['title']})\n")
    raise Usage("pr " + action)


def _sorted_runs(state):
    return sorted(state["runs"].values(), key=lambda r: (_to_epoch(r["created_at"]), r["id"]), reverse=True)


def _cmd_run(state, words):
    if not words:
        raise Usage("run")
    action, rest = words[0], words[1:]
    builders = _run_builders(state)
    if action == "list":
        options, _ = _option_parser(rest, {
            **_REPO, **_JSON, **_opt("-c", "--commit"), **_opt("-b", "--branch"), **_opt("-e", "--event"),
            **_opt("-L", "--limit"), **_opt("-s", "--status"), **_opt("-w", "--workflow")},
            allow_positionals=False)
        fields = _fields(options, builders)
        limit = _limit(options, 20)
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        rows = _sorted_runs(state)
        if "commit" in options:
            rows = [r for r in rows if r["head_sha"] == options["commit"]]
        if "branch" in options:
            rows = [r for r in rows if r["branch"] == options["branch"]]
        if "event" in options:
            rows = [r for r in rows if r["event"] == options["event"]]
        if "workflow" in options:
            rows = [r for r in rows if r["workflow"] == options["workflow"]]
        if "status" in options:
            rows = [r for r in rows if options["status"] in (builders["status"](r), builders["conclusion"](r))]
        rows = rows[:limit]
        if fields is None:
            return Result(0, "".join(f"{builders['status'](r)}\t{builders['conclusion'](r)}\t{r['name']}\t"
                                     f"{r['branch']}\t{r['event']}\t{r['id']}\n" for r in rows))
        return Result(0, _json_out([_select(r, fields, builders) for r in rows], options))
    if action == "view":
        options, positionals = _option_parser(rest, {
            **_REPO, **_JSON, **_opt("--log-failed", value=False), **_opt("--log", value=False),
            **_opt("-a", "--attempt")})
        if len(positionals) != 1:
            raise Usage("run view")
        run_id = _number(positionals[0])
        fields = _fields(options, builders)
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        run = state["runs"].get(str(run_id))
        if run is None:
            return Result(1, err=f"failed to get run: HTTP 404: Not Found ({API_ROOT}repos/{state['repo']}/"
                                 f"actions/runs/{run_id})\n")
        if options.get("log-failed") or options.get("log"):
            if builders["status"](run) != "completed":
                return Result(1, err=f"run {run_id} is still in progress; logs will be available when it is "
                                     "complete\n")
            return Result(0, run["log_failed"])
        if fields is None:
            return Result(0, f"{run['name']} {builders['status'](run)} {builders['conclusion'](run)}\n")
        return Result(0, _json_out(_select(run, fields, builders), options))
    if action == "rerun":
        options, positionals = _option_parser(rest, {
            **_REPO, **_opt("--failed", value=False), **_opt("-d", "--debug", value=False), **_opt("-j", "--job")})
        if len(positionals) != 1:
            raise Usage("run rerun")
        run_id = _number(positionals[0])
        if not _same_repo(state, options.get("repo")):
            return _no_repo(options.get("repo"))
        run = state["runs"].get(str(run_id))
        if run is None:
            return Result(1, err=f"failed to get run: HTTP 404: Not Found ({API_ROOT}repos/{state['repo']}/"
                                 f"actions/runs/{run_id})\n")
        current = run["attempts"][str(run["attempt"])]
        if current["status"] != "completed":
            return Result(1, err=f"run {run_id} cannot be rerun; it is still in progress\n")
        only_failed = bool(options.get("failed"))
        if only_failed and not any(job["conclusion"] in FAILED_CONCLUSIONS for job in current["jobs"]):
            return Result(1, err=f"run {run_id} has no failed jobs to rerun\n")
        jobs = []
        for job in current["jobs"]:
            again = not only_failed or job["conclusion"] in FAILED_CONCLUSIONS
            jobs.append({"id": _next_id(state) if again else job["id"], "name": job["name"],
                         "status": "queued" if again else job["status"],
                         "conclusion": None if again else job["conclusion"]})
        run["attempt"] += 1
        run["attempts"][str(run["attempt"])] = {"status": "queued", "conclusion": None, "jobs": jobs}
        run["updated_at"] = _now(state)
        what = "(failed jobs) " if only_failed else ""
        return Result(0, err=f"✓ Requested rerun {what}of run {run_id}\n")
    raise Usage("run " + action)


def _cmd_repo(state, words):
    if not words or words[0] != "view":
        raise Usage("repo " + (words[0] if words else ""))
    options, positionals = _option_parser(words[1:], {**_JSON, **_opt("-w", "--web", value=False)})
    if len(positionals) > 1 or options.get("web"):
        raise Usage("repo view")
    owner, _, name = state["repo"].partition("/")
    builders = {
        "defaultBranchRef": lambda r: {"name": state["default_branch"]},
        "id": lambda r: _node("R", 1),
        "isPrivate": lambda r: False,
        "name": lambda r: name,
        "nameWithOwner": lambda r: state["repo"],
        "owner": lambda r: {"id": _node("U", 1), "login": owner},
        "url": lambda r: WEB_ROOT + state["repo"],
        "visibility": lambda r: "PUBLIC",
    }
    fields = _fields(options, builders)
    if positionals and not _same_repo(state, positionals[0]):
        return _no_repo(positionals[0])
    if fields is None:
        return Result(0, f"name:\t{state['repo']}\n")
    return Result(0, _json_out(_select({}, fields, builders), options))


# ---------------------------------------------------------------------------------------------- api


class _Reply:
    """一个 REST 回答；`etag` 只在 GET 的 200 上有。"""

    def __init__(self, status, body, *, etag=False, link=None, text=False):
        self.status, self.body, self.link, self.text = status, body, link, text
        self.raw = body if text else json.dumps(body, ensure_ascii=False, separators=(",", ":"))
        self.etag = ('W/"' + hashlib.sha256(self.raw.encode("utf-8")).hexdigest() + '"') if etag else None


def _error(status, message):
    return _Reply(status, {"message": message, "documentation_url": "https://docs.github.com/rest",
                           "status": str(status)})


def _rest_issue(state, record):
    is_pr = "head_sha" in record
    kind = "pull" if is_pr else "issues"
    body = {
        "id": 500000 + record["number"],
        "node_id": _node("PR" if is_pr else "I", record["number"]),
        "number": record["number"],
        "title": record["title"],
        "body": record["body"],
        "user": {"login": record["author"]},
        "labels": [{"name": label} for label in record.get("labels", [])],
        "state": "open" if record["state"] == "OPEN" else "closed",
        "state_reason": (record.get("state_reason") or "").lower() or None,
        "comments": len(record["comments"]),
        "created_at": record["created_at"],
        "updated_at": record["updated_at"],
        "closed_at": record["closed_at"],
        "url": f"{API_ROOT}repos/{state['repo']}/issues/{record['number']}",
        "html_url": _web(state, kind, record["number"]),
    }
    if is_pr:
        body["pull_request"] = {"url": f"{API_ROOT}repos/{state['repo']}/pulls/{record['number']}",
                                "merged_at": record["merged_at"]}
        body.pop("state_reason")
    return body


def _rest_pr(state, pr):
    return {
        "id": 600000 + pr["number"],
        "node_id": _node("PR", pr["number"]),
        "number": pr["number"],
        "title": pr["title"],
        "body": pr["body"],
        "user": {"login": pr["author"]},
        "state": "open" if pr["state"] == "OPEN" else "closed",
        "draft": pr["draft"],
        "merged": pr["state"] == "MERGED",
        "merged_at": pr["merged_at"],
        "merge_commit_sha": pr["merge_commit"],
        "mergeable": {"MERGEABLE": True, "CONFLICTING": False}.get(pr["mergeable"]),
        "mergeable_state": {"MERGEABLE": "clean", "CONFLICTING": "dirty"}.get(pr["mergeable"], "unknown"),
        "head": {"ref": pr["head_ref"], "sha": pr["head_sha"]},
        "base": {"ref": pr["base"]},
        "created_at": pr["created_at"],
        "updated_at": pr["updated_at"],
        "closed_at": pr["closed_at"],
        "html_url": _web(state, "pull", pr["number"]),
    }


def _rest_comment(state, record, comment):
    kind = "pull" if "head_sha" in record else "issues"
    return {
        "id": comment["id"],
        "node_id": _node("IC", comment["id"]),
        "user": {"login": comment["author"]},
        "author_association": _association(state, comment["author"]),
        "created_at": comment["created_at"],
        "updated_at": comment["updated_at"],
        "html_url": _web(state, kind, record["number"]) + f"#issuecomment-{comment['id']}",
        "issue_url": f"{API_ROOT}repos/{state['repo']}/issues/{record['number']}",
        "body": comment["body"],
    }


def _rest_run(state, run, attempt=None):
    attempt = run["attempt"] if attempt is None else attempt
    snapshot = run["attempts"][str(attempt)]
    return {
        "id": run["id"],
        "name": run["workflow"],
        "display_title": run["name"],
        "head_sha": run["head_sha"],
        "head_branch": run["branch"],
        "event": run["event"],
        "status": snapshot["status"],
        "conclusion": snapshot["conclusion"],
        "run_attempt": attempt,
        "created_at": run["created_at"],
        "updated_at": run["updated_at"],
        "run_started_at": run["created_at"],
        "html_url": _web(state, "actions/runs", run["id"]),
    }


def _rest_job(state, run, attempt, job):
    return {
        "id": job["id"],
        "run_id": run["id"],
        "run_attempt": attempt,
        "name": job["name"],
        "status": job["status"],
        "conclusion": job["conclusion"],
        "head_sha": run["head_sha"],
        "started_at": run["created_at"],
        "completed_at": run["updated_at"] if job["status"] == "completed" else None,
        "html_url": _web(state, "actions/runs", run["id"], "job", job["id"]),
    }


def _page(items, path, query, default=30):
    try:
        per_page = max(1, min(100, int(query.get("per_page", default))))
        page = max(1, int(query.get("page", 1)))
    except ValueError:
        return None, None
    last = max(1, -(-len(items) // per_page))
    chunk = items[(page - 1) * per_page: page * per_page]

    def url(number):
        pairs = [(k, v) for k, v in query.items() if k != "page"] + [("page", str(number))]
        return f"<{API_ROOT}{path}?{urlencode(pairs, safe=':,')}>"

    links = []
    if page < last:
        links += [f'{url(page + 1)}; rel="next"', f'{url(last)}; rel="last"']
    if page > 1:
        links += [f'{url(page - 1)}; rel="prev"', f'{url(1)}; rel="first"']
    return chunk, ", ".join(links) or None


def _checks_for(state, sha):
    prs = [pr for pr in _sorted_prs(state) if pr["head_sha"] == sha]
    prs.sort(key=lambda pr: pr["state"] != "OPEN")
    return prs[0]["checks"] if prs else []


def _combined_state(checks):
    if not checks:
        return "pending"
    if any(check["conclusion"] in FAILED_CONCLUSIONS for check in checks):
        return "failure"
    if any(check["status"] != "completed" for check in checks):
        return "pending"
    return "success"


def _rest_get(state, path, query):
    repo = state["repo"]
    head = f"repos/{repo}"
    issues, prs, runs = state["issues"], state["prs"], state["runs"]
    owner = repo.partition("/")[0]

    def is_route(pattern):
        return re.fullmatch(pattern.replace("{R}", re.escape(head)), path, flags=re.IGNORECASE)

    if is_route(r"{R}"):
        return _Reply(200, {"id": 1, "full_name": repo, "default_branch": state["default_branch"],
                            "private": False}, etag=True)
    found = is_route(r"{R}/issues")
    if found:
        wanted = query.get("state", "open")
        rows = list(issues.values()) + list(prs.values())
        if wanted != "all":
            rows = [r for r in rows if (r["state"] == "OPEN") == (wanted == "open")]
        if "labels" in query:
            needed = [label for label in query["labels"].split(",") if label]
            rows = [r for r in rows if all(label in r.get("labels", []) for label in needed)]
        if "since" in query:
            since = _to_epoch(query["since"])
            rows = [r for r in rows if _to_epoch(r["updated_at"]) >= since]
        sort = "updated_at" if query.get("sort") == "updated" else "created_at"
        rows.sort(key=lambda r: (_to_epoch(r[sort]), r["number"]), reverse=query.get("direction", "desc") != "asc")
        chunk, link = _page(rows, path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, [_rest_issue(state, r) for r in chunk], etag=True, link=link)
    found = is_route(r"{R}/issues/(\d+)")
    if found:
        record = issues.get(found.group(1)) or prs.get(found.group(1))
        return _Reply(200, _rest_issue(state, record), etag=True) if record else _error(404, "Not Found")
    found = is_route(r"{R}/issues/(\d+)/comments")
    if found:
        record = issues.get(found.group(1)) or prs.get(found.group(1))
        if record is None:
            return _error(404, "Not Found")
        chunk, link = _page(record["comments"], path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, [_rest_comment(state, record, c) for c in chunk], etag=True, link=link)
    found = is_route(r"{R}/pulls/(\d+)")
    if found:
        pr = prs.get(found.group(1))
        return _Reply(200, _rest_pr(state, pr), etag=True) if pr else _error(404, "Not Found")
    found = is_route(r"{R}/commits/([0-9a-fA-F]+)/check-runs")
    if found:
        checks = _checks_for(state, found.group(1))
        rows = [{"id": 700000 + index, "name": c["name"], "head_sha": found.group(1), "status": c["status"],
                 "conclusion": c["conclusion"]} for index, c in enumerate(checks)]
        chunk, link = _page(rows, path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, {"total_count": len(rows), "check_runs": chunk}, etag=True, link=link)
    found = is_route(r"{R}/commits/([0-9a-fA-F]+)/status")
    if found:
        return _Reply(200, {"state": _combined_state(_checks_for(state, found.group(1))), "statuses": [],
                            "sha": found.group(1), "total_count": 0}, etag=True)
    found = is_route(r"{R}/actions/runs")
    if found:
        rows = _sorted_runs(state)
        for key, field in (("branch", "branch"), ("event", "event"), ("head_sha", "head_sha")):
            if key in query:
                rows = [r for r in rows if r[field] == query[key]]
        if "status" in query:
            rows = [r for r in rows if query["status"] in (r["attempts"][str(r["attempt"])]["status"],
                                                           r["attempts"][str(r["attempt"])]["conclusion"])]
        chunk, link = _page(rows, path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, {"total_count": len(rows), "workflow_runs": [_rest_run(state, r) for r in chunk]},
                      etag=True, link=link)
    found = is_route(r"{R}/actions/runs/(\d+)")
    if found:
        run = runs.get(found.group(1))
        return _Reply(200, _rest_run(state, run), etag=True) if run else _error(404, "Not Found")
    found = is_route(r"{R}/actions/runs/(\d+)/attempts/(\d+)") or is_route(r"{R}/actions/runs/(\d+)/(jobs)")
    found = found or is_route(r"{R}/actions/runs/(\d+)/attempts/(\d+)/jobs")
    if found:
        run = runs.get(found.group(1))
        if run is None:
            return _error(404, "Not Found")
        attempt = run["attempt"] if found.group(2) == "jobs" else int(found.group(2))
        if str(attempt) not in run["attempts"]:
            return _error(404, "Not Found")
        if not path.lower().endswith("/jobs"):
            return _Reply(200, _rest_run(state, run, attempt), etag=True)
        jobs = [_rest_job(state, run, attempt, job) for job in run["attempts"][str(attempt)]["jobs"]]
        chunk, link = _page(jobs, path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, {"total_count": len(jobs), "jobs": chunk}, etag=True, link=link)
    found = is_route(r"{R}/actions/jobs/(\d+)/logs")
    if found:
        for run in runs.values():
            for job in run["attempts"][str(run["attempt"])]["jobs"]:
                if str(job["id"]) == found.group(1):
                    failed = job["conclusion"] in FAILED_CONCLUSIONS
                    return _Reply(200, run["log_failed"] if failed else "", etag=True, text=True)
        return _error(404, "Not Found")
    found = re.fullmatch(r"orgs/([^/]+)/actions/runners", path, flags=re.IGNORECASE)
    if found and found.group(1).lower() == owner.lower():
        chunk, link = _page(state["runners"], path, query)
        if chunk is None:
            return _error(422, "Validation Failed")
        return _Reply(200, {"total_count": len(state["runners"]), "runners": chunk}, etag=True, link=link)
    return _error(404, "Not Found")


def _rest_put(state, path, fields):
    found = re.fullmatch(re.escape(f"repos/{state['repo']}") + r"/pulls/(\d+)/update-branch", path,
                         flags=re.IGNORECASE)
    if not found:
        return _error(404, "Not Found")
    pr = state["prs"].get(found.group(1))
    if pr is None:
        return _error(404, "Not Found")
    expected = fields.get("expected_head_sha")
    if expected is not None and expected != pr["head_sha"]:
        return _error(422, "expected head sha didn't match current head ref.")
    if pr["state"] != "OPEN":
        return _error(422, "Pull request is not open.")
    pr["head_sha"] = _sha(f"update:{pr['head_sha']}:{_next_id(state)}")
    pr["checks"] = []
    pr["updated_at"] = _later(pr["updated_at"], _now(state))
    return _Reply(202, {"message": "Updating pull request branch.", "url": _web(state, "pull", pr["number"])})


_GRAPHQL_ALIAS = re.compile(r"(\w+)\s*:\s*issueOrPullRequest\s*\(\s*number\s*:\s*(\d+)\s*\)")


def _graphql(state, fields):
    """只认看板按编号批量查单子的那一种查询（`watcher.py` 的 `_fetch_graphql_issues`）。"""
    query = fields.get("query", "")
    aliases = _GRAPHQL_ALIAS.findall(query)
    if not aliases or "repository(" not in query.replace(" ", ""):
        return None
    if f"{fields.get('owner')}/{fields.get('name')}".lower() != state["repo"].lower():
        payload = {"data": {"repository": None}, "errors": [{
            "type": "NOT_FOUND", "path": ["repository"],
            "message": f"Could not resolve to a Repository with the name '{fields.get('owner')}/"
                       f"{fields.get('name')}'."}]}
        return 1, payload
    data, errors = {}, []
    for alias, number in aliases:
        issue = state["issues"].get(number)
        if issue is not None:
            data[alias] = {
                "__typename": "Issue", "number": issue["number"], "title": issue["title"],
                "state": issue["state"], "url": _web(state, "issues", issue["number"]),
                "closedAt": issue["closed_at"], "updatedAt": issue["updated_at"],
                "stateReason": issue["state_reason"],
                "labels": {"nodes": [{"name": label} for label in issue["labels"]]},
            }
        elif number in state["prs"]:
            data[alias] = {"__typename": "PullRequest"}
        else:
            data[alias] = None
            errors.append({"type": "NOT_FOUND", "path": ["repository", alias],
                           "locations": [{"line": 1, "column": 1}],
                           "message": f"Could not resolve to an issue or pull request with the number of {number}."})
    payload = {"data": {"repository": data}}
    if errors:
        payload["errors"] = errors
    return (1 if errors else 0), payload


def _rate_limit_body(state):
    now = _now_epoch(state)
    resources = {}
    for kind in QUOTA_KINDS:
        quota = state["quota"][kind]
        resources[kind] = {"limit": quota["limit"], "used": quota["limit"] - quota["remaining"],
                           "remaining": quota["remaining"], "reset": quota["reset"], "resource": kind}
    resources["search"] = {"limit": 30, "used": 0, "remaining": 30, "reset": now + 60, "resource": "search"}
    return {"resources": resources, "rate": resources["core"]}


def _http_text(status, headers, body):
    lines = [f"HTTP/2.0 {status} {_REASONS.get(status, 'Error')}"]
    lines += [f"{name}: {value}" for name, value in sorted(headers.items())]
    return "\n".join(lines) + "\n\n" + body


_API_SPEC = {
    **_opt("-i", "--include", value=False), **_opt("-H", "--header", repeated=True), **_opt("-X", "--method"),
    **_opt("-f", "--raw-field", repeated=True), **_opt("-F", "--field", repeated=True), **_opt("-q", "--jq"),
    **_opt("--allow-escape-sequences", value=False), **_opt("--hostname"),
}


def _parse_fields(raw_fields):
    fields = {}
    for item in raw_fields:
        key, eq, value = item.partition("=")
        if not eq or not key:
            raise Usage(item)
        if value.startswith("@"):
            value = _read_body(value[1:])
        fields[key] = value
    return fields


def _cmd_api(state, words, quota_left):
    """`api` 的一次调用；`quota_left` 是这次要扣的那种额度还剩几次（扣之前）。返回 (Result, 要不要扣)。"""
    options, positionals = _option_parser(words, _API_SPEC)
    if len(positionals) != 1:
        raise Usage("api")
    owner, _, name = state["repo"].partition("/")
    endpoint = positionals[0].replace("{owner}", owner).replace("{repo}", name)
    fields = _parse_fields(options.get("raw-field", []) + options.get("field", []))
    if endpoint == "rate_limit":
        if "jq" in options:
            raise Usage(f"--jq {options['jq']}")
        body = json.dumps(_rate_limit_body(state), ensure_ascii=False, separators=(",", ":"))
        out = _http_text(200, {"Content-Type": "application/json; charset=utf-8"}, body) if options.get("include") \
            else body + "\n"
        return Result(0, out, http=200), True  # 扣不扣由 _kind_of 定：rate_limit 那里是 None
    if endpoint == "graphql":
        answered = _graphql(state, fields)
        if answered is None:
            raise Usage("api graphql")
        if quota_left <= 0:
            payload = {"errors": [{"type": "RATE_LIMITED", "message": RATE_LIMIT_TEXT}]}
            return Result(1, json.dumps(payload) + "\n", f"GraphQL: {RATE_LIMIT_TEXT}\n", http=200), False
        code, payload = answered
        err = "".join(f"GraphQL: {e['message']} ({'.'.join(e['path'])})\n" for e in payload.get("errors", []))
        return Result(code, json.dumps(payload, ensure_ascii=False) + "\n", err, http=200), True
    if endpoint.startswith(API_ROOT):
        endpoint = endpoint[len(API_ROOT):]
    parts = urlsplit(endpoint.lstrip("/"))
    path, query = parts.path.strip("/"), dict(parse_qsl(parts.query, keep_blank_values=True))
    method = str(options.get("method") or ("POST" if fields else "GET")).upper()
    if_none_match = None
    for header in options.get("header", []):
        key, colon, value = header.partition(":")
        if not colon:
            raise Usage(f"-H {header}")
        if key.strip().lower() == "if-none-match":
            if_none_match = value.strip()
    quota = state["quota"]["core"]
    if quota_left <= 0:
        reply = _error(403, RATE_LIMIT_TEXT)
    elif method == "GET":
        reply = _rest_get(state, path, {**query, **fields})
    elif method == "PUT":
        reply = _rest_put(state, path, fields)
    else:
        reply = _error(404, "Not Found")
    not_modified = (reply.status == 200 and reply.etag is not None and if_none_match is not None
                    and if_none_match.removeprefix("W/") == reply.etag.removeprefix("W/"))
    charge = quota_left > 0 and not not_modified  # 304 不扣额度：只在这一处定
    remaining = quota["remaining"] - (1 if charge else 0)
    headers = {
        "Content-Type": "text/plain; charset=utf-8" if reply.text else "application/json; charset=utf-8",
        "X-Ratelimit-Limit": str(quota["limit"]),
        "X-Ratelimit-Remaining": str(max(remaining, 0)),
        "X-Ratelimit-Reset": str(quota["reset"]),
        "X-Ratelimit-Resource": "core",
        "X-Ratelimit-Used": str(quota["limit"] - max(remaining, 0)),
    }
    if reply.etag:
        headers["Etag"] = reply.etag
    if reply.link:
        headers["Link"] = reply.link
    if not_modified:
        out = _http_text(304, headers, "") if options.get("include") else ""
        return Result(1, out, "gh: HTTP 304\n", http=304), charge
    body = reply.raw
    if "jq" in options and reply.status < 300:
        if reply.text:
            raise Usage(f"--jq {options['jq']}")
        body = _jq(reply.body, options["jq"]).rstrip("\n")
    end = "" if reply.text else "\n"  # 日志原样给，不再加换行
    out = _http_text(reply.status, headers, body) + end if options.get("include") else body + end
    if reply.status >= 400:
        return Result(1, out, f"gh: {reply.body['message']} (HTTP {reply.status})\n", http=reply.status), charge
    return Result(0, out, http=reply.status), charge


# ---------------------------------------------------------------------------------------------- 入口


def _kind_of(words):
    """这次调用扣哪种额度；不扣的（`api rate_limit`）是 None。"""
    top = words[0]
    if top == "api":
        positionals = _option_parser(words[1:], _API_SPEC)[1]
        if positionals == ["rate_limit"]:
            return None
        return "graphql" if positionals == ["graphql"] else "core"
    return "core" if top == "run" else "graphql"


def _dispatch(state, argv):
    if not argv or argv[0] not in ("issue", "pr", "run", "repo", "api"):
        raise Usage(" ".join(argv))
    kind = _kind_of(argv)
    quota_left = state["quota"][kind]["remaining"] if kind else 1
    if argv[0] == "api":
        result, charge = _cmd_api(state, argv[1:], quota_left)
    else:
        handler = {"issue": _cmd_issue, "pr": _cmd_pr, "run": _cmd_run, "repo": _cmd_repo}[argv[0]]
        handler_state = json.loads(json.dumps(state))
        result = handler(handler_state, argv[1:])  # 先跑一遍：写法不对在扣额度之前就报
        if quota_left <= 0:
            return Result(1, err=f"{RATE_LIMIT_TEXT}\n")
        state.clear()
        state.update(handler_state)
        charge = True
    if charge and kind and state["quota"][kind]["remaining"] > 0:
        state["quota"][kind]["remaining"] -= 1
        result.quota = kind
    return result


def main(argv=None):
    argv = list(sys.argv[1:] if argv is None else argv)
    if argv[:1] == ["add-comment"]:
        return _add_comment_cli(argv[1:])
    state_path = os.environ.get(STATE_ENV)
    if not state_path:
        sys.stderr.write(f"fake gh: {STATE_ENV} is not set\n")
        return 2
    with _locked(state_path):
        state = _read(state_path)
        try:
            result = _dispatch(state, argv)
        except Usage:
            result = Result(2, err=f"fake gh: unknown command: {' '.join(argv)}\n")
            state = None
        except _UnknownField as unknown:
            result = Result(2, err=str(unknown))
            state = None
        if state is not None:
            _write(state_path, state)
        record = {"argv": argv, "exit": result.code, "http": result.http, "quota": result.quota}
        with open(_calls_path(state_path), "a", encoding="utf-8") as log:
            log.write(json.dumps(record, ensure_ascii=False) + "\n")
    sys.stdout.write(result.out)
    sys.stderr.write(result.err)
    return result.code


def _add_comment_cli(argv):
    parser = argparse.ArgumentParser(prog="fake_github.py add-comment")
    parser.add_argument("--state", required=True)
    parser.add_argument("--kind", choices=("issue", "pr"), required=True)
    parser.add_argument("--number", type=int, required=True)
    parser.add_argument("--author", required=True)
    parser.add_argument("--body-file", required=True)
    when = parser.add_mutually_exclusive_group()
    when.add_argument("--created-at")
    when.add_argument("--after-now", type=int)
    args = parser.parse_args(argv)
    body = _read_body(args.body_file)
    created = args.created_at
    if args.after_now is not None:
        created = _iso(int(time.time()) + args.after_now)
    try:
        add_comment(args.state, args.number, author=args.author, body=body, kind=args.kind, created_at=created)
    except ValueError as error:
        sys.stderr.write(f"fake gh: {error}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
