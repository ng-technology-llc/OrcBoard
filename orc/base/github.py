"""底座的 GitHub 口子：全产品唯一起 gh 的地方（#68）。"""

from __future__ import annotations

import hashlib
import json
import math
import os
import re
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import readonly

GH_TIMEOUT: float = 60.0

_RATE_LIMIT_RE = re.compile(r"API rate limit", re.IGNORECASE)
_QUOTA_KEYS = ("remaining", "limit", "used", "reset")
_HTTP_STATUS_LINE_RE = re.compile(r"^HTTP/\S+\s+(\d{3})\b")
_STDERR_HTTP_STATUS_RE = re.compile(r"HTTP (\d{3})")
_REST_KINDS = {"issue": "issues", "pull": "pulls"}
_PASSTHROUGH_ERRORS = {"missing", "readonly"}
_CALL_ERROR_KINDS = {"rate_limited", "auth", "not_found"}


class GitHubError(Exception):
    """调用 gh 或解析限额失败。"""

    def __init__(self, message: str, kind: str, result: Result | None = None) -> None:
        super().__init__(message)
        self.kind = kind
        self.result = result


@dataclass(frozen=True)
class Result:
    """一次 gh 调用的结果。"""

    argv: tuple[str, ...]
    returncode: int
    stdout: str
    stderr: str
    kind: str | None

    @property
    def ok(self) -> bool:
        return self.returncode == 0


@dataclass(frozen=True)
class Quota:
    """GitHub 某类接口的当前额度（reset 为纪元秒）。"""

    remaining: float
    limit: float
    used: float
    reset: float


def error_kind(stderr: str, returncode: int) -> str | None:
    """按约定次序从 gh 退出码和标准错误识别错误种类。"""
    if returncode == 0:
        return None
    text = stderr or ""
    if _RATE_LIMIT_RE.search(text):
        return "rate_limited"
    if "HTTP 401" in text or "gh auth login" in text:
        return "auth"
    if "HTTP 404" in text or "Could not resolve to" in text:
        return "not_found"
    if "HTTP 304" in text:
        return "not_modified"
    return "failed"


def _first_stderr_line(stderr: str, returncode: int) -> str:
    for line in stderr.splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return f"exit {returncode}"


def call(
    argv: Sequence[str],
    *,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
    timeout: float | None = GH_TIMEOUT,
    check: bool = False,
    on_rate_limit: Callable[[Result], bool] | None = None,
) -> Result:
    """运行一次 gh，全产品唯一起 gh 的函数。

    `argv` 不含开头的 `"gh"`。子进程按名字经环境搜索表查找 `"gh"`，不解析绝对路径、不缓存路径；
    `env` 为 None 时继承当前环境，给定则原样作为子进程的全部环境，不增删改任何键。
    `timeout=None` 表示不设超时。

    当退出码非 0 且 `kind == "rate_limited"` 时，若给了 `on_rate_limit`，调用 `on_rate_limit(result)`；
    返回真就以原参数重试，直到不再限额或回调返回假。接力的回调写法：回调至少等 60 秒再返回真，
    等多久按一次 `call` 设上限，读不到额度就返回假；写法见接力的 `_github_rate_limit_waiter`。
    """
    import subprocess

    if argv is None or isinstance(argv, (str, bytes)):
        raise GitHubError("gh argv must be a sequence of strings", "invalid")
    args = tuple(str(arg) for arg in argv)
    if not args or args[0] == "gh":
        raise GitHubError("gh argv must be non-empty and must not start with 'gh'", "invalid")

    cmd = ["gh", *args]
    child_env = None if env is None else (env if isinstance(env, dict) else dict(env))

    while True:
        try:
            readonly.check_exec(cmd)
        except readonly.ReadOnlyRefused as exc:
            raise GitHubError(str(exc), "readonly") from exc

        try:
            proc = subprocess.run(
                cmd,
                cwd=cwd,
                env=child_env,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout,
            )
        except subprocess.TimeoutExpired as exc:
            raise GitHubError(f"gh {' '.join(args[:2])}: timed out after {timeout}s", "timeout") from exc
        except OSError as exc:
            raise GitHubError(f"gh {' '.join(args[:2])}: {exc}", "missing") from exc

        stdout = proc.stdout or ""
        stderr = proc.stderr or ""
        result = Result(
            argv=args,
            returncode=proc.returncode,
            stdout=stdout,
            stderr=stderr,
            kind=error_kind(stderr, proc.returncode),
        )
        if result.kind == "rate_limited" and on_rate_limit is not None:
            if on_rate_limit(result):
                continue
        break

    if check and not result.ok:
        detail = _first_stderr_line(result.stderr, result.returncode)
        raise GitHubError(
            f"gh {' '.join(args[:2])}: {detail}",
            result.kind or "failed",
            result=result,
        )
    return result


def _is_usable_number(value: Any) -> bool:
    return (
        isinstance(value, (int, float))
        and not isinstance(value, bool)
        and math.isfinite(value)
        and value >= 0
    )


def quota(
    resource: str = "graphql",
    *,
    timeout: float | None = GH_TIMEOUT,
    env: Mapping[str, str] | None = None,
) -> Quota:
    """读取指定资源的当前额度（不消耗额度）；`env` 的意思同 `call`。"""
    res = call(["api", "rate_limit"], timeout=timeout, env=env)
    if not res.ok:
        raise GitHubError(f"gh exit {res.returncode}", res.kind or "failed", result=res)
    try:
        payload = json.loads(res.stdout)
    except (TypeError, ValueError) as exc:
        raise GitHubError("rate_limit output is not the expected shape", "failed", result=res) from exc
    if not isinstance(payload, dict):
        raise GitHubError("rate_limit output is not the expected shape", "failed", result=res)
    resources = payload.get("resources")
    if not isinstance(resources, dict):
        raise GitHubError("rate_limit output is not the expected shape", "failed", result=res)
    bucket = resources.get(resource)
    if not isinstance(bucket, dict):
        raise GitHubError("rate_limit output is not the expected shape", "failed", result=res)

    values: dict[str, float] = {}
    for key in _QUOTA_KEYS:
        raw = bucket.get(key)
        if not _is_usable_number(raw):
            raise GitHubError(
                f"rate_limit output has no usable {resource} {key}",
                "failed",
                result=res,
            )
        values[key] = float(raw)

    if values["limit"] <= 0:
        raise GitHubError(f"rate_limit {resource} limit is zero", "failed", result=res)

    return Quota(
        remaining=values["remaining"],
        limit=values["limit"],
        used=values["used"],
        reset=values["reset"],
    )


def wait_for_quota(
    *,
    resource: str = "graphql",
    max_wait: float,
    timeout: float | None = GH_TIMEOUT,
    sleep: Callable[[float], None] = time.sleep,
    clock: Callable[[], float] = time.time,
) -> bool:
    """等待指定额度的重置时间，最多等待 max_wait 秒；返回在 max_wait 内到达重置还是未到达。"""
    info = quota(resource, timeout=timeout)
    now = clock()
    if info.reset <= now:
        return True
    wait_seconds = min(info.reset - now, max_wait)
    if wait_seconds > 0:
        sleep(wait_seconds)
    return clock() >= info.reset


def comment_time(value: Any) -> datetime | None:
    """解析 ISO-8601 时间字符串，无时区按 UTC 处理，非法或空值返回 None。"""
    if not value or not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


@dataclass(frozen=True)
class Response:
    """一次带条件读的 REST 回答。"""

    status: int
    body: str
    etag: str | None
    from_cache: bool


def cache_dir() -> Path:
    """返回当前家目录下的 GitHub REST 缓存目录，不存在时以 700 权限创建。"""
    directory = Path.home() / ".cache" / "orcboard" / "github"
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    os.chmod(directory, 0o700)
    return directory


def _cache_key(path: str, repo: str | None, cwd: str | Path | None) -> tuple[str, str]:
    """返回 (发给 gh 的路径, 缓存键)。"""
    if repo:
        request_path = path.replace("{owner}/{repo}", repo)
        return request_path, f"repo:{request_path}"
    base_dir = Path(cwd).resolve() if cwd is not None else Path.cwd().resolve()
    return path, f"cwd:{base_dir}|{path}"


def _read_cache(cache_path: Path, key: str) -> tuple[str, str] | None:
    """读取缓存条目；损坏、缺失或键不一致时视为没有缓存。"""
    try:
        raw = cache_path.read_text(encoding="utf-8")
    except (OSError, UnicodeError):
        return None
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return None
    if not isinstance(data, dict) or data.get("key") != key:
        return None
    etag = data.get("etag")
    body = data.get("body")
    if not isinstance(etag, str) or not etag or not isinstance(body, str):
        return None
    return etag, body


def _write_cache(filename: str, key: str, etag: str, body: str) -> None:
    """在缓存目录内以 600 权限写临时文件并原子替换目标缓存文件。"""
    directory = cache_dir()
    payload = json.dumps(
        {"key": key, "etag": etag, "body": body, "saved_at": time.time()},
        ensure_ascii=False,
    )
    fd, tmp_name = tempfile.mkstemp(prefix=f".{filename}.", suffix=".tmp", dir=directory)
    tmp_path = Path(tmp_name)
    try:
        try:
            handle = os.fdopen(fd, "w", encoding="utf-8")
        except BaseException:
            os.close(fd)
            raise
        with handle:
            handle.write(payload)
        os.chmod(tmp_path, 0o600)
        os.replace(tmp_path, directory / filename)
    except BaseException:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _parse_http_response(stdout: str, stderr: str) -> tuple[int | None, dict[str, str], str]:
    """解析 `gh api -i` 的标准输出；首行非状态行时回退从标准错误提取状态码。"""
    head, _, body = (stdout or "").replace("\r\n", "\n").partition("\n\n")
    first, *header_lines = head.split("\n")
    match = _HTTP_STATUS_LINE_RE.match(first.strip())
    if match:
        headers: dict[str, str] = {}
        for line in header_lines:
            name, sep, value = line.partition(":")
            if sep:
                headers[name.strip().lower()] = value.strip()
        return int(match.group(1)), headers, body
    err_match = _STDERR_HTTP_STATUS_RE.search(stderr or "")
    status = int(err_match.group(1)) if err_match else None
    return status, {}, ""


def _rest_error_kind(res: Result, status: int | None, headers: Mapping[str, str]) -> str:
    """按约定三级优先级确定 REST 失败的 GitHubError.kind。"""
    if res.kind in _CALL_ERROR_KINDS:
        return res.kind
    if status == 403 and headers.get("x-ratelimit-remaining") == "0":
        return "rate_limited"
    if status == 404:
        return "not_found"
    if status == 401:
        return "auth"
    return "failed"


def rest_get(
    path: str,
    *,
    repo: str | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> Response:
    """带 ETag 条件读和跨进程盘上缓存的 REST GET；304 复用缓存不消耗额度。`env` 的意思同 `call`。"""
    request_path, key = _cache_key(path, repo, cwd)
    filename = hashlib.sha256(key.encode("utf-8")).hexdigest() + ".json"
    cache_path = cache_dir() / filename
    cached = _read_cache(cache_path, key)

    argv = ["api", "-i"]
    if cached is not None:
        argv.extend(["-H", f"If-None-Match: {cached[0]}"])
    argv.append(request_path)

    res = call(argv, cwd=cwd, env=env)
    status, headers, body = _parse_http_response(res.stdout, res.stderr)

    if status == 304 and cached is not None:
        cached_etag, cached_body = cached
        return Response(
            status=304,
            body=cached_body,
            etag=headers.get("etag") or cached_etag,
            from_cache=True,
        )

    if status == 200:
        etag = headers.get("etag") or None
        if etag is not None:
            _write_cache(filename, key, etag, body)
        else:
            cache_path.unlink(missing_ok=True)
        return Response(status=200, body=body, etag=etag, from_cache=False)

    kind = _rest_error_kind(res, status, headers)
    detail = _first_stderr_line(res.stderr, res.returncode)
    if not (res.stderr or "").strip() and status is not None:
        detail = f"HTTP {status}"
    raise GitHubError(f"gh api: {detail}", kind, result=res)


def changed(
    kind: str,
    number: int,
    *,
    repo: str | None = None,
    cwd: str | Path | None = None,
    env: Mapping[str, str] | None = None,
) -> str | None:
    """读取工单或合并请求的 updated_at；读取失败（missing/readonly 除外）或缺少时间时返回 None。`env` 的意思同 `call`。"""
    resource = _REST_KINDS.get(kind)
    if resource is None:
        raise GitHubError(f"invalid kind: {kind!r}", "invalid")
    path = f"repos/{{owner}}/{{repo}}/{resource}/{number}"
    try:
        response = rest_get(path, repo=repo, cwd=cwd, env=env)
    except GitHubError as exc:
        if exc.kind in _PASSTHROUGH_ERRORS:
            raise
        return None
    try:
        payload = json.loads(response.body)
    except (TypeError, ValueError):
        return None
    if not isinstance(payload, dict):
        return None
    updated_at = payload.get("updated_at")
    if not isinstance(updated_at, str) or not updated_at:
        return None
    return updated_at


def _comment_from_rest(item: Mapping[str, Any]) -> dict[str, Any]:
    """将 REST 留言条目转换为与 `gh … --json comments` 兼容的六个字段。"""
    user = item.get("user")
    login = user.get("login") if isinstance(user, Mapping) else None
    body = item.get("body")
    return {
        "id": item.get("node_id") or "",
        "author": {"login": login if isinstance(login, str) else ""},
        "authorAssociation": item.get("author_association") or "",
        "body": body if isinstance(body, str) else ("" if body is None else str(body)),
        "createdAt": item.get("created_at") or "",
        "url": item.get("html_url") or "",
    }


def comments(
    kind: str,
    number: int,
    *,
    repo: str | None = None,
    cwd: str | Path | None = None,
) -> list[dict[str, Any]]:
    """按页读取工单或合并请求的全部 REST 留言，保持原有先后顺序。"""
    if kind not in _REST_KINDS:
        raise GitHubError(f"invalid kind: {kind!r}", "invalid")
    collected: list[dict[str, Any]] = []
    page = 1
    while True:
        path = f"repos/{{owner}}/{{repo}}/issues/{number}/comments?per_page=100&page={page}"
        response = rest_get(path, repo=repo, cwd=cwd)
        try:
            items = json.loads(response.body)
        except (TypeError, ValueError) as exc:
            raise GitHubError("comments response is not valid JSON", "failed") from exc
        if not isinstance(items, list):
            raise GitHubError("comments response is not a JSON list", "failed")
        for item in items:
            if not isinstance(item, Mapping):
                raise GitHubError("comments entry is not a JSON object", "failed")
            collected.append(_comment_from_rest(item))
        if len(items) < 100:
            break
        page += 1
    return collected
