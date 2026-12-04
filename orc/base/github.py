"""底座的 GitHub 口子：全产品唯一起 gh 的地方（#68）。"""

from __future__ import annotations

import json
import math
import re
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
    返回真就以原参数重试，直到不再限额或回调返回假。接力的回调写法：在 `on_rate_limit` 里调
    `wait_for_quota(max_wait=…, timeout=None)`；抛 `GitHubError` 就返回假（读不到重置时间不再重试）；
    返回假（未等到重置）就由调用方决定唤醒领队或再等一轮；返回真就返回真。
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


def quota(resource: str = "graphql", *, timeout: float | None = GH_TIMEOUT) -> Quota:
    """读取指定资源的当前额度（不消耗额度）。"""
    res = call(["api", "rate_limit"], timeout=timeout)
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
