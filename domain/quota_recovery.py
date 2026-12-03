"""Pure decision logic for whether a quota-limited session has recovered."""

import math

import common.timefmt

GRACE_SECONDS = 120
BACKOFF_BASE_SECONDS = 1800
BACKOFF_MAX_SECONDS = 14400
_MAX_BACKOFF_SHIFT = 4  # 1800 * 2^4 = 28800 > 14400

_WINDOW_LABELS = {
    "five_hour": " 5 小时",
    "seven_day": "每周",
}


def _finite_number(val) -> float | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    num = float(val)
    return num if math.isfinite(num) else None


def _safe_clock(epoch: float, now: float) -> str | None:
    try:
        return common.timefmt.clock_text(epoch, now)
    except (OSError, OverflowError, ValueError):
        return None


def _result(verdict: str, by: str | None, reason: str) -> dict:
    return {"verdict": verdict, "by": by, "reason": reason}


def _backoff_seconds(restops: int) -> int:
    if restops <= 0:
        return 0
    shift = min(restops - 1, _MAX_BACKOFF_SHIFT)
    return min(BACKOFF_BASE_SECONDS << shift, BACKOFF_MAX_SECONDS)


def _window_desc(window_kind: str | None) -> str:
    if window_kind in _WINDOW_LABELS:
        return _WINDOW_LABELS[window_kind]
    if not window_kind:
        return "用量"
    return "对应窗口"


def _account_tag(account: dict) -> str:
    number = account.get("number")
    if not isinstance(number, bool) and isinstance(number, int):
        return f"{number} 号"
    return "当前账号"


def _inspect_reading(stop: dict, usage) -> tuple[dict | None, list[dict] | None, str]:
    """Check whether Claude's /api/usage reading is trustworthy and select watched windows."""
    if not isinstance(usage, dict):
        return None, None, "没有用量读数"
    tools = usage.get("tools")
    if not isinstance(tools, list):
        return None, None, "没有用量读数"
    claude_tools = [t for t in tools if isinstance(t, dict) and t.get("id") == "claude"]
    if len(claude_tools) != 1:
        return None, None, "没有 Claude 用量数据"
    claude = claude_tools[0]
    if claude.get("error"):
        return None, None, "Claude 用量读取失败"

    accounts = claude.get("accounts")
    if not isinstance(accounts, list):
        return None, None, "没有 Claude 账号读数"
    active_accounts = [a for a in accounts if isinstance(a, dict) and bool(a.get("active"))]
    if not active_accounts:
        return None, None, "没有使用中的 Claude 账号"
    if len(active_accounts) > 1:
        return None, None, "存在多个使用中的 Claude 账号"

    account = active_accounts[0]
    if account.get("stale"):
        return None, None, "当前账号读数已过期"
    if account.get("problem"):
        return None, None, "当前账号用量读取异常"

    stop_at = _finite_number(stop.get("at"))
    seen_at = _finite_number(account.get("seen_at"))
    if stop_at is None:
        return None, None, "停顿缺少发生时间"
    if seen_at is None:
        return None, None, "当前账号读数缺少采集时间"
    if seen_at <= stop_at:
        return None, None, "当前账号读数早于停顿时间"

    windows = account.get("windows")
    if not isinstance(windows, list):
        return None, None, "当前账号缺少额度窗口"
    window_kind = stop.get("window")
    if not isinstance(window_kind, str):
        window_kind = None
    watched = [
        w for w in windows
        if isinstance(w, dict)
        and isinstance(w.get("key"), str)
        and not w["key"].startswith("scoped:")
        and (not window_kind or w["key"] == window_kind)
    ]
    if not watched or any(_finite_number(w.get("used_pct")) is None for w in watched):
        return None, None, "当前账号缺少对应额度窗口"

    return account, watched, ""


def decide(stop: dict | None, usage: dict | None, now: float, restops: int = 0) -> dict:
    """Decide whether a quota-limited session has recovered from /api/usage readings or reset_at."""
    stop_dict = stop if isinstance(stop, dict) else {}
    now_num = _finite_number(now)
    if now_num is None:
        return _result("unknown", None, "当前时间无效，无法判断额度状态")

    reset_at = _finite_number(stop_dict.get("reset_at"))
    window_kind = stop_dict.get("window") if isinstance(stop_dict.get("window"), str) else None

    account, watched, untrusted_reason = _inspect_reading(stop_dict, usage)

    reading_wait_reason = None
    if account is not None and watched is not None:
        stop_at = _finite_number(stop_dict.get("at")) or 0.0
        restops_val = _finite_number(restops)
        restops_count = max(0, int(restops_val)) if restops_val is not None else 0
        backoff_until = stop_at + _backoff_seconds(restops_count)
        tag = _account_tag(account)
        win_desc = _window_desc(window_kind)

        if restops_count > 0 and now_num < backoff_until:
            clock = _safe_clock(backoff_until, now_num)
            reading_wait_reason = (
                f"最近唤醒后再次停顿，{clock} 后再查看读数"
                if clock
                else "最近唤醒后再次停顿，等待退避结束"
            )
        else:
            limited_until = _finite_number(account.get("limited_until"))
            if any((_finite_number(w.get("used_pct")) or 0.0) >= 100 for w in watched):
                reading_wait_reason = f"{tag}{win_desc}读数仍为 100%"
            elif limited_until is not None and limited_until >= now_num:
                clock = _safe_clock(limited_until, now_num)
                reading_wait_reason = f"{tag}仍在限流期（至 {clock}）" if clock else f"{tag}仍在限流期"
            else:
                return _result("recovered", "reading", f"{tag}{win_desc}读数已恢复")

    if reset_at is not None and now_num >= reset_at + GRACE_SECONDS:
        clock = _safe_clock(reset_at, now_num)
        reason = f"已到提示恢复时间 {clock} 后 2 分钟" if clock else "已到提示的恢复时间"
        return _result("recovered", "reset_time", reason)

    if reading_wait_reason is not None:
        return _result("wait", None, reading_wait_reason)

    if reset_at is not None:
        clock = _safe_clock(reset_at, now_num)
        if clock:
            return _result("wait", None, f"{untrusted_reason}，等待恢复时间 {clock} 后 2 分钟")
        return _result("wait", None, f"{untrusted_reason}，等待提示的恢复时间")

    return _result("unknown", None, f"{untrusted_reason}，且停顿未附带恢复时间")
