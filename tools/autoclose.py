#!/usr/bin/env python3
"""关闭「范围内真正合入的 PR」正文里 Closes #N 指向的 open 单子。

范围由 .github/workflows/autoclose.yml 给：tmp 分支是那次 push；dev 每天扫一次最近 72 小时（#2724）。
下面说的「这次 push」在每天那次里就是这 72 小时。

判定规则：
- 只看这次 push 范围里的提交（before..after，加上 after 本身）；
- 只认 PR 的 merged_at 不为空、merge_commit_sha 在这次 push 范围里、
  base.ref 等于被 push 的分支的 PR；其余（包括只是把 dev 合进了自己分支的 open PR）一律跳过；
- 关单依据只有这些 PR 的正文，不读提交说明，也不从提交说明里抓 #数字去拉 PR；
- 被重新打开的单（state_reason 是 reopened）不关：每天扫会再碰到它，宁可漏关，不误关。

GitHub 访问全部经由一个很小的客户端对象（GhClient），测试里换成假的。
"""

import json
import os
import re
import subprocess
import sys

ZERO_SHA = "0" * 40
CLOSING_RE = re.compile(r"(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)", re.IGNORECASE)


class GhError(RuntimeError):
    """gh 调用失败（非零退出）。"""


class GhClient:
    def __init__(self, repo):
        self.repo = repo

    def get_json(self, path):
        proc = subprocess.run(
            ["gh", "api", path],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise GhError(f"gh api {path} 失败：{proc.stderr.strip()}")
        return json.loads(proc.stdout)

    def close_issue(self, number, comment):
        proc = subprocess.run(
            ["gh", "issue", "close", str(number), "--repo", self.repo, "--comment", comment],
            capture_output=True,
            text=True,
            check=False,
        )
        if proc.returncode != 0:
            raise GhError(f"gh issue close #{number} 失败：{proc.stderr.strip()}")


def closing_issues(body):
    """从 PR 正文里取出所有 Closes/Fixes/Resolves #N 的编号（升序、去重）。"""
    return sorted({int(n) for n in CLOSING_RE.findall(body or "")})


def push_commits(gh, repo, before, after, log=print):
    """这次 push 范围里的提交 sha 集合。比较失败时只认头提交（宁可漏关，不误关）。"""
    shas = {after}
    if not before or before == ZERO_SHA:
        return shas
    found = set()
    page = 1
    try:
        # 一页最多 250 个提交；不带 page 只给最新的 250 个，带了从最老的开始给，翻过头是空页。
        while True:
            data = gh.get_json(f"repos/{repo}/compare/{before}...{after}?page={page}")
            commits = data.get("commits", [])
            found.update(commit["sha"] for commit in commits)
            if not commits or len(found) >= data.get("total_commits", 0):
                return shas | found
            page += 1
    except GhError as exc:
        log(f"无法比较 {before[:7]}...{after[:7]}，只认头提交 {after[:7]}：{exc}")
        return shas


def pulls_for_commits(gh, repo, shas):
    """与这些提交关联的 PR，按编号去重。"""
    found = {}
    for sha in sorted(shas):
        for pull in gh.get_json(f"repos/{repo}/commits/{sha}/pulls"):
            found[pull["number"]] = pull
    return list(found.values())


def merged_by_push(pull, push_shas, branch):
    """PR 确实是这次 push 合入的：已合入、合入提交在本次 push 范围内、目标分支就是被 push 的分支。"""
    return (
        bool(pull.get("merged_at"))
        and pull.get("merge_commit_sha") in push_shas
        and (pull.get("base") or {}).get("ref") == branch
    )


def issues_to_close(pulls, push_shas, branch):
    """这次 push 真正合入的 PR 正文里引用的单子编号。"""
    issues = set()
    for pull in pulls:
        if merged_by_push(pull, push_shas, branch):
            issues.update(closing_issues(pull.get("body")))
    return sorted(issues)


def close_referenced_issues(gh, repo, before, after, branch, log=print):
    """关闭这次 push 真正合入的 PR 引用的 open 单子，返回实际关闭的编号。"""
    shas = push_commits(gh, repo, before, after, log=log)
    pulls = pulls_for_commits(gh, repo, shas)
    targets = issues_to_close(pulls, shas, branch)
    if not targets:
        log("这次 push 没有真正合入的 PR 带 Closes #N 指令。")
        return []

    closed = []
    for number in targets:
        log(f"发现需关闭的 issue: #{number}")
        issue = gh.get_json(f"repos/{repo}/issues/{number}")
        state = issue.get("state")
        if state != "open":
            log(f"Issue #{number} 当前状态为 {state}，跳过。")
            continue
        if issue.get("state_reason") == "reopened":
            log(f"Issue #{number} 被重新打开过，跳过。")
            continue
        log(f"关闭 issue #{number}...")
        gh.close_issue(number, f"Closed by commit {after}")
        closed.append(number)
        log(f"已成功关闭 issue #{number}。")
    return closed


def main(env=os.environ):
    repo = env["REPO"]
    after = env["COMMIT_SHA"]
    before = env.get("BEFORE_SHA", "")
    branch = env["PUSH_BRANCH"]
    print(f"Checking push {after} to {branch} in {repo} for closing issues...")
    try:
        close_referenced_issues(GhClient(repo), repo, before, after, branch)
    except GhError as exc:
        print(f"autoclose: {exc}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
