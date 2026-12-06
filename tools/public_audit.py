#!/usr/bin/env python3
"""公开仓库在 GitHub 网页侧的只读巡查工具（#7）。

检查项：
1. 仓库可见性（公开 / 私有，只报告，不判错）
2. 强推记录（列出引用、时间、被顶掉的提交号）
3. 历史版本与标题的隐私扫描（调用 skills/lead/scripts/privacy_scan.py text）
4. 附件链接（正文与历史版本）
5. 仓库设置对照 config/public-repo-expect.json
6. 参与账号对照期望名单

退出码：0 全部通过；1 存在问题；2 用法错误、配置或名单异常、读取不全。
"""
from __future__ import annotations

import argparse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
import json
import os
from pathlib import Path
import re
import subprocess
import sys
from typing import Any, Callable
import urllib.parse

sys.dont_write_bytecode = True

EXPECT_REL = Path("config/public-repo-expect.json")
SCANNER_REL = Path("skills/lead/scripts/privacy_scan.py")
GIT_ENV_DROP = (
    "GIT_DIR",
    "GIT_WORK_TREE",
    "GIT_INDEX_FILE",
    "GIT_PREFIX",
    "GIT_COMMON_DIR",
    "GIT_OBJECT_DIRECTORY",
    "GIT_ALTERNATE_OBJECT_DIRECTORIES",
)
GH_TIMEOUT = 120
SCAN_TIMEOUT = 120
SCAN_BATCH_ITEMS = 50
SCAN_BATCH_BYTES = 200_000
SLUG_PART_RE = re.compile(r"^[A-Za-z0-9._-]+$")
ATTACHMENT_RE = re.compile(
    r"https?://(?:"
    r"[^\s<>\"')\]`]*\buser-attachments\b[^\s<>\"')\]`]*"
    r"|(?:[A-Za-z0-9-]+\.)*githubusercontent\.com/(?:[^\s<>\"')\]`/]+/)*assets/[^\s<>\"')\]`]+"
    r"|user-images\.githubusercontent\.com/\d+/[^\s<>\"')\]`]+"
    r"|(?:www\.)?github\.com/(?!user-attachments/)[A-Za-z0-9_.-]+/[A-Za-z0-9_.-]+/(?:assets|files)/[^\s<>\"')\]`]+"
    r")",
    re.IGNORECASE,
)

USER_CONTENT_EDIT_FIELDS = "id createdAt editedAt deletedAt diff"
TIMELINE_ITEM_FIELDS = "... on RenamedTitleEvent { id createdAt previousTitle currentTitle }"
COMMENT_FIELDS = (
    "id databaseId url body author { login } "
    "userContentEdits(first: 10) { pageInfo { hasNextPage endCursor } "
    f"nodes {{ {USER_CONTENT_EDIT_FIELDS} }} }}"
)

ISSUES_QUERY = f"""
query($owner: String!, $name: String!, $endCursor: String) {{
  repository(owner: $owner, name: $name) {{
    issues(first: 25, after: $endCursor) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        id number url title body author {{ login }}
        userContentEdits(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
        }}
        timelineItems(first: 10, itemTypes: [RENAMED_TITLE_EVENT]) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {TIMELINE_ITEM_FIELDS} }}
        }}
        comments(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {COMMENT_FIELDS} }}
        }}
      }}
    }}
  }}
}}
"""

PULL_REQUESTS_QUERY = f"""
query($owner: String!, $name: String!, $endCursor: String) {{
  repository(owner: $owner, name: $name) {{
    pullRequests(first: 10, after: $endCursor) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        id number url title body author {{ login }}
        userContentEdits(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
        }}
        timelineItems(first: 10, itemTypes: [RENAMED_TITLE_EVENT]) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {TIMELINE_ITEM_FIELDS} }}
        }}
        comments(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {COMMENT_FIELDS} }}
        }}
        reviews(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{
            id databaseId url body author {{ login }}
            userContentEdits(first: 5) {{
              pageInfo {{ hasNextPage endCursor }}
              nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
            }}
            comments(first: 5) {{
              pageInfo {{ hasNextPage endCursor }}
              nodes {{
                id databaseId url body author {{ login }}
                userContentEdits(first: 5) {{
                  pageInfo {{ hasNextPage endCursor }}
                  nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
                }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
}}
"""

COMMIT_COMMENTS_QUERY = f"""
query($owner: String!, $name: String!, $endCursor: String) {{
  repository(owner: $owner, name: $name) {{
    commitComments(first: 25, after: $endCursor) {{
      pageInfo {{ hasNextPage endCursor }}
      nodes {{
        id databaseId url body author {{ login }}
        commit {{ oid }}
        userContentEdits(first: 10) {{
          pageInfo {{ hasNextPage endCursor }}
          nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
        }}
      }}
    }}
  }}
}}
"""


OUTER_FIRST_RE = re.compile(r"\bfirst\s*:\s*(\d+)(\s*,\s*after\s*:\s*\$endCursor)")
INNER_FIRST_RE = re.compile(r"\bfirst\s*:\s*(\d+)(?!\s*,\s*after\s*:\s*\$endCursor)")


def _is_resource_limit_message(text: str) -> bool:
    """判断 gh 返回的报错是否属于单页 GraphQL 资源/节点上限错误。"""
    lowered = text.lower()
    return (
        "resource limits for this query exceeded" in lowered
        or "max_node_limit_exceeded" in lowered
        or "exceeds the maximum limit" in lowered
    )


def _narrow_graphql_query(query: str) -> str | None:
    """触发单页资源上限时依次折半外层页宽，外层降到 1 仍超限则压低内嵌页宽以拆分给补翻查询。"""
    match = OUTER_FIRST_RE.search(query)
    if match:
        current = int(match.group(1))
        if current > 1:
            smaller = max(1, current // 2)
            return OUTER_FIRST_RE.sub(f"first: {smaller}\\2", query, count=1)
    changed = False

    def shrink_inner(inner_match: re.Match[str]) -> str:
        nonlocal changed
        val = int(inner_match.group(1))
        if val > 1:
            changed = True
            return "first: 1"
        return inner_match.group(0)

    narrowed = INNER_FIRST_RE.sub(shrink_inner, query)
    return narrowed if changed else None


class _QueryResourceLimit(Exception):
    """单页 GraphQL 触发资源上限，可降页宽重试。"""


class AuditError(Exception):
    """用法、配置、名单或远端读取不完整导致的失败（退出 2）。"""


@dataclass(frozen=True)
class TextUnit:
    locator: str
    version_label: str
    text: str


@dataclass(frozen=True)
class PrivacyHit:
    locator: str
    version_label: str
    classes: tuple[str, ...]


@dataclass(frozen=True)
class AttachmentHit:
    locator: str
    version_label: str
    count: int


def git_env() -> dict[str, str]:
    env = {k: v for k, v in os.environ.items() if k not in GIT_ENV_DROP}
    env["GIT_OPTIONAL_LOCKS"] = "0"
    return env


def run_git(cwd: Path, *args: str) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(cwd), *args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            env=git_env(),
            timeout=30,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        raise AuditError(f"执行 git 失败：{exc}") from exc
    if proc.returncode != 0:
        raise AuditError(f"读取 git 仓库信息失败（exit {proc.returncode}）")
    return proc.stdout.strip()


def parse_github_repo(url: str) -> tuple[str, str]:
    raw = url.strip()
    host = ""
    path = ""
    if "://" in raw:
        parsed = urllib.parse.urlsplit(raw)
        host = (parsed.hostname or "").lower()
        path = parsed.path
    else:
        scp = re.match(r"^(?:[^/@:]+@)?([^/:]+):(.+)$", raw)
        if scp:
            host = scp.group(1).lower()
            path = scp.group(2)
    host = host.rstrip(".")
    if not (host == "github.com" or host.endswith(".github.com")):
        raise AuditError("origin 远端不是 GitHub 仓库地址")
    cleaned = path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    cleaned = cleaned.strip("/")
    parts = cleaned.split("/")
    if len(parts) != 2 or not all(SLUG_PART_RE.fullmatch(part) for part in parts):
        raise AuditError("无法从 origin 解析 owner/repo")
    return parts[0], parts[1]


def resolve_repo(cwd: Path) -> tuple[Path, str, str]:
    root = Path(run_git(cwd, "rev-parse", "--show-toplevel")).resolve()
    origin_url = run_git(root, "remote", "get-url", "origin")
    owner, repo = parse_github_repo(origin_url)
    return root, owner, repo


def load_expect(path: Path) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except OSError as exc:
        raise AuditError(f"无法读取期望文件 {EXPECT_REL}：{exc}") from exc
    except ValueError as exc:
        raise AuditError(f"期望文件 {EXPECT_REL} 不是合法 JSON：{exc}") from exc
    if not isinstance(data, dict):
        raise AuditError(f"期望文件 {EXPECT_REL} 顶层必须是对象")

    required_str = ("secret_scanning", "secret_scanning_push_protection", "default_workflow_permissions")
    for key in required_str:
        val = data.get(key)
        if not isinstance(val, str) or not val.strip():
            raise AuditError(f"期望文件缺少有效字段 {key}")

    for key in ("can_approve_pull_request_reviews", "has_discussions"):
        if not isinstance(data.get(key), bool):
            raise AuditError(f"期望文件字段 {key} 必须是布尔值")

    for key in ("forbidden_variables", "protected_branches", "accounts"):
        val = data.get(key)
        if not isinstance(val, list) or not all(isinstance(x, str) and x.strip() for x in val):
            raise AuditError(f"期望文件字段 {key} 必须是非空字符串列表")

    il = data.get("interaction_limit")
    if not isinstance(il, dict):
        raise AuditError("期望文件缺少对象字段 interaction_limit")
    if not isinstance(il.get("limit"), str) or not il["limit"].strip():
        raise AuditError("期望文件 interaction_limit.limit 必须是非空字符串")
    min_days = il.get("min_days_remaining")
    if isinstance(min_days, bool) or not isinstance(min_days, (int, float)) or min_days < 0:
        raise AuditError("期望文件 interaction_limit.min_days_remaining 必须是非负数字")

    return data


class GhClient:
    """只读封装 gh api 调用与分页校验。"""

    def __init__(self, root: Path, owner: str, repo: str) -> None:
        self.root = root
        self.owner = owner
        self.repo = repo

    def _run_json(self, args: list[str]) -> Any:
        try:
            proc = subprocess.run(
                ["gh", *args],
                cwd=self.root,
                stdin=subprocess.DEVNULL,
                capture_output=True,
                timeout=GH_TIMEOUT,
            )
        except FileNotFoundError as exc:
            raise AuditError("未找到 gh 命令") from exc
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AuditError(f"调用 gh 失败：{exc}") from exc
        if proc.returncode != 0:
            err = proc.stderr.decode("utf-8", errors="replace").strip().splitlines()
            detail = err[0] if err else f"exit {proc.returncode}"
            raise AuditError(f"gh 调用失败：{detail}")
        raw = proc.stdout.decode("utf-8", errors="replace")
        try:
            return json.loads(raw)
        except ValueError as exc:
            raise AuditError(f"gh 返回的内容不是合法 JSON：{exc}") from exc

    def rest_object(self, tail: str) -> dict[str, Any]:
        endpoint = f"repos/{self.owner}/{self.repo}" + (f"/{tail}" if tail else "")
        data = self._run_json(["api", endpoint])
        if not isinstance(data, dict):
            raise AuditError(f"REST 接口 {endpoint} 返回的不是对象")
        return data

    def rest_list_paginated(self, tail: str, wrap_key: str | None = None) -> list[dict[str, Any]]:
        endpoint = f"repos/{self.owner}/{self.repo}/{tail}"
        sep = "&" if "?" in endpoint else "?"
        pages = self._run_json(["api", f"{endpoint}{sep}per_page=100", "--paginate", "--slurp"])
        if not isinstance(pages, list):
            raise AuditError(f"REST 接口 {endpoint} 分页结果格式不对")
        rows: list[dict[str, Any]] = []
        for page in pages:
            if wrap_key is not None:
                if not isinstance(page, dict) or not isinstance(page.get(wrap_key), list):
                    raise AuditError(f"REST 接口 {endpoint} 缺少数组字段 {wrap_key}")
                chunk = page[wrap_key]
            else:
                if not isinstance(page, list):
                    raise AuditError(f"REST 接口 {endpoint} 的分页元素不是数组")
                chunk = page
            for item in chunk:
                if not isinstance(item, dict):
                    raise AuditError(f"REST 接口 {endpoint} 列表项不是对象")
                rows.append(item)
        return rows

    def graphql_paginated(
        self,
        query: str,
        variables: dict[str, str],
        extract_conn: Callable[[dict[str, Any]], Any],
    ) -> list[Any]:
        current_query = query
        while True:
            cmd = ["api", "graphql", "--paginate", "--slurp", "-f", f"query={current_query}"]
            for key, value in variables.items():
                cmd.extend(["-f", f"{key}={value}"])
            try:
                pages = self._run_json(cmd)
                if not isinstance(pages, list) or not pages:
                    raise AuditError("GraphQL 分页返回为空或格式不对")
                collected: list[Any] = []
                last_page_info: dict[str, Any] | None = None
                for page in pages:
                    if not isinstance(page, dict):
                        raise AuditError("GraphQL 响应页不是对象")
                    errors = page.get("errors")
                    if errors:
                        if any(
                            isinstance(err, dict)
                            and _is_resource_limit_message(f"{err.get('type', '')} {err.get('message', '')}")
                            for err in (errors if isinstance(errors, list) else [])
                        ):
                            raise _QueryResourceLimit("GraphQL 返回了资源上限错误")
                        raise AuditError("GraphQL 返回了错误")
                    data = page.get("data")
                    if not isinstance(data, dict):
                        raise AuditError("GraphQL 响应缺少 data 对象")
                    conn = extract_conn(data)
                    nodes, page_info = validate_connection(conn)
                    collected.extend(nodes)
                    last_page_info = page_info
                if last_page_info is None or last_page_info["hasNextPage"]:
                    raise AuditError("GraphQL 翻页未完成（hasNextPage 仍为 true）")
                return collected
            except (_QueryResourceLimit, AuditError) as exc:
                if isinstance(exc, AuditError) and not _is_resource_limit_message(str(exc)):
                    raise
                narrowed = _narrow_graphql_query(current_query)
                if narrowed is None:
                    if isinstance(exc, _QueryResourceLimit):
                        raise AuditError("GraphQL 查询在最小页宽下仍超出资源上限") from None
                    raise
                current_query = narrowed

    def complete_connection(
        self,
        node_id: str,
        conn: Any,
        follow_up_query: str,
        field_name: str,
    ) -> list[Any]:
        nodes, page_info = validate_connection(conn)
        items = list(nodes)
        if page_info["hasNextPage"]:
            cursor = page_info.get("endCursor")
            if not isinstance(cursor, str) or not cursor:
                raise AuditError(f"节点 {node_id} 的 {field_name} 翻页缺少游标")
            more = self.graphql_paginated(
                follow_up_query,
                {"id": node_id, "endCursor": cursor},
                lambda data: (data.get("node") or {}).get(field_name),
            )
            items.extend(more)
        return items


def validate_connection(conn: Any) -> tuple[list[Any], dict[str, Any]]:
    if not isinstance(conn, dict):
        raise AuditError("GraphQL 连接字段不是对象")
    page_info = conn.get("pageInfo")
    nodes = conn.get("nodes")
    if not isinstance(page_info, dict) or not isinstance(page_info.get("hasNextPage"), bool):
        raise AuditError("GraphQL 连接缺少合法 pageInfo")
    if not isinstance(nodes, list):
        raise AuditError("GraphQL 连接缺少 nodes 数组")
    return nodes, page_info


def node_edits_query(typename: str) -> str:
    return f"""
query($id: ID!, $endCursor: String) {{
  node(id: $id) {{
    ... on {typename} {{
      userContentEdits(first: 100, after: $endCursor) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
      }}
    }}
  }}
}}
"""


def node_timeline_query(typename: str) -> str:
    return f"""
query($id: ID!, $endCursor: String) {{
  node(id: $id) {{
    ... on {typename} {{
      timelineItems(first: 100, after: $endCursor, itemTypes: [RENAMED_TITLE_EVENT]) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {TIMELINE_ITEM_FIELDS} }}
      }}
    }}
  }}
}}
"""


def node_comments_query(typename: str) -> str:
    return f"""
query($id: ID!, $endCursor: String) {{
  node(id: $id) {{
    ... on {typename} {{
      comments(first: 25, after: $endCursor) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{ {COMMENT_FIELDS} }}
      }}
    }}
  }}
}}
"""


NODE_REVIEWS_QUERY = f"""
query($id: ID!, $endCursor: String) {{
  node(id: $id) {{
    ... on PullRequest {{
      reviews(first: 25, after: $endCursor) {{
        pageInfo {{ hasNextPage endCursor }}
        nodes {{
          id databaseId url body author {{ login }}
          userContentEdits(first: 10) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
          }}
          comments(first: 10) {{
            pageInfo {{ hasNextPage endCursor }}
            nodes {{
              id databaseId url body author {{ login }}
              userContentEdits(first: 10) {{
                pageInfo {{ hasNextPage endCursor }}
                nodes {{ {USER_CONTENT_EDIT_FIELDS} }}
              }}
            }}
          }}
        }}
      }}
    }}
  }}
}}
"""


def comment_locator(prefix: str, node: dict[str, Any]) -> str:
    url = node.get("url")
    node_id = node.get("id")
    db_id = node.get("databaseId")
    token = url if isinstance(url, str) and url else str(db_id or node_id or "")
    if isinstance(node_id, str) and node_id and node_id != token:
        return f"{prefix} {token}（{node_id}）"
    return f"{prefix} {token}"


def collect_content_versions(
    gh: GhClient,
    node: dict[str, Any],
    typename: str,
    locator: str,
    text_units: list[TextUnit],
) -> int:
    """收集一条内容的全部历史版本和当前正文，返回已删版本条数。"""
    node_id = node.get("id")
    if not isinstance(node_id, str) or not node_id:
        raise AuditError(f"{typename} 节点缺少 id")
    edits = gh.complete_connection(
        node_id,
        node.get("userContentEdits"),
        node_edits_query(typename),
        "userContentEdits",
    )
    deleted_count = 0
    if edits:
        # GitHub 按新到旧返回 userContentEdits，反转后第 1 版是最早一版。
        for ver_num, edit in enumerate(reversed(edits), 1):
            if not isinstance(edit, dict):
                raise AuditError(f"{locator} 的历史版本记录不是对象")
            diff = edit.get("diff")
            deleted_at = edit.get("deletedAt")
            if deleted_at is not None and (diff is None or diff == ""):
                deleted_count += 1
            elif isinstance(diff, str) and diff:
                text_units.append(TextUnit(locator, f"第 {ver_num} 版", diff))
        body = node.get("body")
        newest_diff = edits[0].get("diff") if isinstance(edits[0], dict) else None
        if isinstance(body, str) and body and body != newest_diff:
            text_units.append(TextUnit(locator, "当前正文", body))
    else:
        body = node.get("body")
        if isinstance(body, str) and body:
            text_units.append(TextUnit(locator, "第 1 版", body))
    return deleted_count


def collect_titles(
    gh: GhClient,
    node: dict[str, Any],
    typename: str,
    locator: str,
    text_units: list[TextUnit],
) -> None:
    seen: set[str] = set()
    title = node.get("title")
    if isinstance(title, str) and title:
        seen.add(title)
        text_units.append(TextUnit(locator, "当前标题", title))
    timeline = gh.complete_connection(
        node["id"],
        node.get("timelineItems"),
        node_timeline_query(typename),
        "timelineItems",
    )
    for idx, event in enumerate(timeline, 1):
        if not isinstance(event, dict):
            continue
        for key, label in (("previousTitle", f"旧标题（第 {idx} 次改名）"), ("currentTitle", f"历史标题（第 {idx} 次改名）")):
            val = event.get(key)
            if isinstance(val, str) and val and val not in seen:
                seen.add(val)
                text_units.append(TextUnit(locator, label, val))


def record_author(
    author: Any,
    where: str,
    expected_lower: set[str],
    unexpected: list[tuple[str, str]],
) -> None:
    if isinstance(author, dict):
        login = author.get("login")
        if isinstance(login, str) and login:
            if login.lower() not in expected_lower:
                unexpected.append((login, where))
            return
    unexpected.append(("<空账号>", where))


def fetch_graphql_content(
    gh: GhClient,
    expected_lower: set[str],
) -> tuple[list[TextUnit], int, list[tuple[str, str]]]:
    text_units: list[TextUnit] = []
    deleted_total = 0
    unexpected_accounts: list[tuple[str, str]] = []

    issues = gh.graphql_paginated(
        ISSUES_QUERY,
        {"owner": gh.owner, "name": gh.repo},
        lambda d: (d.get("repository") or {}).get("issues"),
    )
    for item in issues:
        if not isinstance(item, dict) or not isinstance(item.get("number"), int):
            raise AuditError("Issue 节点格式不对")
        loc = f"工单 #{item['number']}"
        record_author(item.get("author"), loc, expected_lower, unexpected_accounts)
        collect_titles(gh, item, "Issue", loc, text_units)
        deleted_total += collect_content_versions(gh, item, "Issue", loc, text_units)

        comments = gh.complete_connection(item["id"], item.get("comments"), node_comments_query("Issue"), "comments")
        for c in comments:
            if not isinstance(c, dict):
                raise AuditError(f"{loc} 评论节点格式不对")
            cloc = comment_locator(f"{loc} 评论", c)
            record_author(c.get("author"), cloc, expected_lower, unexpected_accounts)
            deleted_total += collect_content_versions(gh, c, "IssueComment", cloc, text_units)

    pulls = gh.graphql_paginated(
        PULL_REQUESTS_QUERY,
        {"owner": gh.owner, "name": gh.repo},
        lambda d: (d.get("repository") or {}).get("pullRequests"),
    )
    for item in pulls:
        if not isinstance(item, dict) or not isinstance(item.get("number"), int):
            raise AuditError("PullRequest 节点格式不对")
        loc = f"合并请求 #{item['number']}"
        record_author(item.get("author"), loc, expected_lower, unexpected_accounts)
        collect_titles(gh, item, "PullRequest", loc, text_units)
        deleted_total += collect_content_versions(gh, item, "PullRequest", loc, text_units)

        comments = gh.complete_connection(
            item["id"], item.get("comments"), node_comments_query("PullRequest"), "comments"
        )
        for c in comments:
            if not isinstance(c, dict):
                raise AuditError(f"{loc} 评论节点格式不对")
            cloc = comment_locator(f"{loc} 评论", c)
            record_author(c.get("author"), cloc, expected_lower, unexpected_accounts)
            deleted_total += collect_content_versions(gh, c, "IssueComment", cloc, text_units)

        reviews = gh.complete_connection(item["id"], item.get("reviews"), NODE_REVIEWS_QUERY, "reviews")
        for rev in reviews:
            if not isinstance(rev, dict):
                raise AuditError(f"{loc} 评审节点格式不对")
            rloc = comment_locator(f"{loc} 评审", rev)
            record_author(rev.get("author"), rloc, expected_lower, unexpected_accounts)
            deleted_total += collect_content_versions(gh, rev, "PullRequestReview", rloc, text_units)

            rcomments = gh.complete_connection(
                rev["id"], rev.get("comments"), node_comments_query("PullRequestReview"), "comments"
            )
            for rc in rcomments:
                if not isinstance(rc, dict):
                    raise AuditError(f"{loc} 代码行评论节点格式不对")
                rcloc = comment_locator(f"{loc} 代码行评论", rc)
                record_author(rc.get("author"), rcloc, expected_lower, unexpected_accounts)
                deleted_total += collect_content_versions(gh, rc, "PullRequestReviewComment", rcloc, text_units)

    commit_comments = gh.graphql_paginated(
        COMMIT_COMMENTS_QUERY,
        {"owner": gh.owner, "name": gh.repo},
        lambda d: (d.get("repository") or {}).get("commitComments"),
    )
    for cc in commit_comments:
        if not isinstance(cc, dict):
            raise AuditError("CommitComment 节点格式不对")
        sha = ((cc.get("commit") or {}).get("oid") or "")[:7]
        prefix = f"提交 {sha} 评论" if sha else "提交评论"
        ccloc = comment_locator(prefix, cc)
        record_author(cc.get("author"), ccloc, expected_lower, unexpected_accounts)
        deleted_total += collect_content_versions(gh, cc, "CommitComment", ccloc, text_units)

    return text_units, deleted_total, unexpected_accounts


class PrivacyScanner:
    """只通过子进程调用 skills/lead/scripts/privacy_scan.py text，不另写规则。"""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.script = root / SCANNER_REL
        if not self.script.is_file():
            raise AuditError(f"缺少隐私扫描脚本 {SCANNER_REL}")

    def _run_text(self, payload: bytes) -> tuple[int, str]:
        try:
            proc = subprocess.run(
                [sys.executable, "-I", str(self.script), "text", "--repo-dir", str(self.root)],
                cwd=self.root,
                input=payload,
                capture_output=True,
                timeout=SCAN_TIMEOUT,
            )
        except (OSError, subprocess.TimeoutExpired) as exc:
            raise AuditError(f"运行隐私扫描失败：{exc}") from exc
        if proc.returncode not in (0, 1):
            err = proc.stderr.decode("utf-8", errors="replace").strip()
            raise AuditError(err or f"隐私扫描失败（exit {proc.returncode}）")
        return proc.returncode, proc.stdout.decode("utf-8", errors="replace")

    def verify_ready(self) -> None:
        self._run_text(b"")

    def _scan_chunk(self, chunk: list[TextUnit]) -> list[PrivacyHit]:
        payload = b"\n".join(unit.text.encode("utf-8", errors="replace") for unit in chunk)
        code, stdout = self._run_text(payload)
        if code == 0:
            return []
        if len(chunk) > 1:
            mid = len(chunk) // 2
            return self._scan_chunk(chunk[:mid]) + self._scan_chunk(chunk[mid:])
        classes = tuple(dict.fromkeys(line.split()[0] for line in stdout.splitlines() if line.strip()))
        if not classes:
            classes = ("unknown",)
        unit = chunk[0]
        return [PrivacyHit(unit.locator, unit.version_label, classes)]

    def scan_all(self, units: list[TextUnit]) -> list[PrivacyHit]:
        self.verify_ready()
        hits: list[PrivacyHit] = []
        batch: list[TextUnit] = []
        batch_bytes = 0
        for unit in units:
            size = len(unit.text.encode("utf-8", errors="replace"))
            if batch and (len(batch) >= SCAN_BATCH_ITEMS or batch_bytes + size > SCAN_BATCH_BYTES):
                hits.extend(self._scan_chunk(batch))
                batch = []
                batch_bytes = 0
            batch.append(unit)
            batch_bytes += size
        if batch:
            hits.extend(self._scan_chunk(batch))
        return hits


def scan_attachments(units: list[TextUnit]) -> list[AttachmentHit]:
    hits: list[AttachmentHit] = []
    for unit in units:
        found = ATTACHMENT_RE.findall(unit.text)
        if found:
            hits.append(AttachmentHit(unit.locator, unit.version_label, len(found)))
    return hits


def check_settings(
    repo_data: dict[str, Any],
    workflow_data: dict[str, Any],
    variables: list[dict[str, Any]],
    branches: list[dict[str, Any]],
    interaction_data: dict[str, Any],
    expect: dict[str, Any],
) -> list[str]:
    problems: list[str] = []

    sec = repo_data.get("security_and_analysis")
    sec_dict = sec if isinstance(sec, dict) else {}
    for key, label in (
        ("secret_scanning", "密钥扫描"),
        ("secret_scanning_push_protection", "推送保护"),
    ):
        item = sec_dict.get(key)
        actual = item.get("status") if isinstance(item, dict) else None
        wanted = expect[key]
        if actual != wanted:
            problems.append(f"{label}（{key}）：当前为 {actual or '未开启'}，期望 {wanted}")

    default_perm = workflow_data.get("default_workflow_permissions")
    if not isinstance(default_perm, str):
        raise AuditError("actions/permissions/workflow 缺少 default_workflow_permissions")
    if default_perm != expect["default_workflow_permissions"]:
        problems.append(
            f"检查默认权限（default_workflow_permissions）：当前为 {default_perm}，期望 {expect['default_workflow_permissions']}"
        )

    can_approve = workflow_data.get("can_approve_pull_request_reviews")
    if not isinstance(can_approve, bool):
        raise AuditError("actions/permissions/workflow 缺少布尔字段 can_approve_pull_request_reviews")
    if can_approve != expect["can_approve_pull_request_reviews"]:
        problems.append(
            f"检查批准合并请求（can_approve_pull_request_reviews）：当前为 {can_approve}，期望 {expect['can_approve_pull_request_reviews']}"
        )

    present_vars: set[str] = set()
    for var in variables:
        name = var.get("name")
        if not isinstance(name, str) or not name:
            raise AuditError("actions/variables 存在缺少 name 的条目")
        present_vars.add(name.upper())
    for forbidden in expect["forbidden_variables"]:
        if forbidden.upper() in present_vars:
            problems.append(f"仓库变量 {forbidden}：禁止存在，当前仍存在")

    branch_map: dict[str, bool] = {}
    for branch in branches:
        name = branch.get("name")
        protected = branch.get("protected")
        if not isinstance(name, str) or not isinstance(protected, bool):
            raise AuditError("branches 返回项缺少 name 或布尔字段 protected")
        branch_map[name] = protected
    for required_branch in expect["protected_branches"]:
        if required_branch not in branch_map:
            problems.append(f"分支 {required_branch}：不存在，未达到保护要求")
        elif not branch_map[required_branch]:
            problems.append(f"分支 {required_branch}：未开启分支保护")

    exp_il = expect["interaction_limit"]
    exp_limit = exp_il["limit"]
    min_days = exp_il["min_days_remaining"]
    if not interaction_data:
        problems.append(f"发言限制（interaction_limits）：未设置，期望 {exp_limit} 且离到期多于 {min_days} 天")
    else:
        actual_limit = interaction_data.get("limit")
        if actual_limit != exp_limit:
            problems.append(f"发言限制（interaction_limits）：当前为 {actual_limit}，期望 {exp_limit}")
        expires_at = interaction_data.get("expires_at")
        if not isinstance(expires_at, str) or not expires_at:
            problems.append("发言限制（interaction_limits）：缺少到期时间 expires_at")
        else:
            try:
                expires_dt = datetime.fromisoformat(expires_at)
            except ValueError as exc:
                raise AuditError(f"interaction_limits.expires_at 格式无法解析：{expires_at}") from exc
            if expires_dt.tzinfo is None:
                expires_dt = expires_dt.replace(tzinfo=timezone.utc)
            remaining = expires_dt - datetime.now(timezone.utc)
            if remaining <= timedelta(days=min_days):
                rem_days = remaining.total_seconds() / 86400
                problems.append(
                    f"发言限制（interaction_limits）：离到期不足或等于 {min_days} 天（剩余 {rem_days:.1f} 天，到期 {expires_at}）"
                )

    has_discussions = repo_data.get("has_discussions")
    if not isinstance(has_discussions, bool):
        raise AuditError("仓库信息缺少布尔字段 has_discussions")
    if has_discussions != expect["has_discussions"]:
        problems.append(f"讨论区（has_discussions）：当前为 {has_discussions}，期望 {expect['has_discussions']}")

    return problems


def check_commit_and_activity_accounts(
    gh: GhClient,
    branches: list[dict[str, Any]],
    activities: list[dict[str, Any]],
    expected_lower: set[str],
) -> tuple[list[dict[str, str]], list[tuple[str, str]], list[tuple[str, str, str]]]:
    force_pushes: list[dict[str, str]] = []
    unexpected: list[tuple[str, str]] = []
    unlinked_commits: list[tuple[str, str, str]] = []

    for item in activities:
        kind = item.get("activity_type")
        if kind == "force_push":
            ref = item.get("ref")
            before = item.get("before")
            ts = item.get("timestamp")
            if not isinstance(ref, str) or not isinstance(before, str) or not isinstance(ts, str):
                raise AuditError("activity 强推记录缺少 ref/before/timestamp")
            force_pushes.append({"ref": ref, "before": before, "timestamp": ts})
        if kind in ("force_push", "branch_creation"):
            ref = str(item.get("ref") or "")
            record_author(item.get("actor"), f"活动 {kind} {ref}", expected_lower, unexpected)

    seen_commits: set[str] = set()
    for branch in branches:
        bname = branch["name"]
        encoded = urllib.parse.quote(bname, safe="")
        commits = gh.rest_list_paginated(f"commits?sha={encoded}")
        for row in commits:
            sha = row.get("sha")
            if not isinstance(sha, str) or not sha:
                raise AuditError(f"分支 {bname} 提交记录缺少 sha")
            if sha in seen_commits:
                continue
            seen_commits.add(sha)
            for role, role_zh in (("author", "作者"), ("committer", "提交人")):
                person = row.get(role)
                if person is None:
                    unlinked_commits.append((sha, bname, role_zh))
                elif not isinstance(person, dict):
                    raise AuditError(f"提交 {sha[:7]} 的 {role} 字段格式不对")
                else:
                    login = person.get("login")
                    if not isinstance(login, str) or not login:
                        unlinked_commits.append((sha, bname, role_zh))
                    elif login.lower() not in expected_lower:
                        unexpected.append((login, f"分支 {bname} 提交 {sha[:7]} {role_zh}"))

    return force_pushes, unexpected, unlinked_commits


def format_visibility(repo_data: dict[str, Any]) -> str:
    vis = repo_data.get("visibility")
    if not isinstance(vis, str) or not vis:
        raise AuditError("仓库信息缺少 visibility")
    labels = {"public": "公开", "private": "私有", "internal": "内部"}
    return labels.get(vis.lower(), vis)


def audit(cwd: Path) -> int:
    root, owner, repo = resolve_repo(cwd)
    expect = load_expect(root / EXPECT_REL)
    scanner = PrivacyScanner(root)
    gh = GhClient(root, owner, repo)

    repo_data = gh.rest_object("")
    vis_label = format_visibility(repo_data)
    workflow_data = gh.rest_object("actions/permissions/workflow")
    variables = gh.rest_list_paginated("actions/variables", wrap_key="variables")
    branches = gh.rest_list_paginated("branches")
    interaction_data = gh.rest_object("interaction-limits")
    activities = gh.rest_list_paginated("activity")

    expected_lower = {name.lower() for name in expect["accounts"]}
    force_pushes, act_unexpected, unlinked_commits = check_commit_and_activity_accounts(
        gh, branches, activities, expected_lower
    )
    text_units, deleted_versions, gql_unexpected = fetch_graphql_content(gh, expected_lower)

    privacy_hits = scanner.scan_all(text_units)
    attachment_hits = scan_attachments(text_units)
    setting_problems = check_settings(repo_data, workflow_data, variables, branches, interaction_data, expect)

    unexpected_accounts = list(dict.fromkeys(act_unexpected + gql_unexpected))

    has_problem = bool(
        force_pushes or privacy_hits or attachment_hits or setting_problems or unexpected_accounts or unlinked_commits
    )

    print(f"仓库：{owner}/{repo}（{vis_label}）")

    if force_pushes:
        print(f"强推记录：有问题（{len(force_pushes)} 条）")
        for fp in force_pushes:
            print(f"  - 引用 {fp['ref']} 时间 {fp['timestamp']} 被顶掉的提交 {fp['before']}")
    else:
        print("强推记录：通过（0 条）")

    if privacy_hits:
        print(f"历史版本与标题：有问题（{len(privacy_hits)} 处命中）")
        for hit in privacy_hits:
            cls_text = "、".join(hit.classes)
            print(f"  - 位置：{hit.locator}；版本：{hit.version_label}；类别：{cls_text}")
    else:
        print(f"历史版本与标题：通过（已查 {len(text_units)} 份）")
    print(f"已删的版本：{deleted_versions} 条")

    if attachment_hits:
        print(f"附件链接：有问题（{len(attachment_hits)} 处）")
        for att in attachment_hits:
            print(f"  - 位置：{att.locator}（{att.version_label}）发现 {att.count} 个附件链接")
    else:
        print("附件链接：通过（0 处）")

    if setting_problems:
        print(f"设置：有问题（{len(setting_problems)} 项）")
        for problem in setting_problems:
            print(f"  - {problem}")
    else:
        print("设置：通过")

    account_problem_count = len(unexpected_accounts) + len(unlinked_commits)
    if account_problem_count:
        print(f"参与账号：有问题（{account_problem_count} 处）")
        for login, where in unexpected_accounts:
            print(f"  - 期望名单外账号：{login}（{where}）")
        for sha, branch_name, role_zh in unlinked_commits:
            print(f"  - 提交 {sha} 的{role_zh}账号为空（分支 {branch_name}）")
    else:
        print("参与账号：通过")

    return 1 if has_problem else 0


class AuditArgParser(argparse.ArgumentParser):
    def error(self, message: str) -> None:
        raise AuditError(f"参数错误：{message}")


def main(argv: list[str] | None = None) -> int:
    for stream in (sys.stdout, sys.stderr):
        stream.reconfigure(encoding="utf-8", errors="backslashreplace")
    parser = AuditArgParser(description="公开仓库在 GitHub 网页侧的只读巡查", allow_abbrev=False)
    try:
        parser.parse_args(argv)
        return audit(Path.cwd())
    except AuditError as exc:
        print(f"public_audit: {exc}", file=sys.stderr)
        return 2


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
