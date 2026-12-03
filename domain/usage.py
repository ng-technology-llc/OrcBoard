"""Pure projection from cswap and agy-swap JSON outputs to /api/usage payloads."""

from datetime import datetime
import math
import re

import redaction

_AGY_WINDOWS = (
    ("gemini-5h", "5 小时", "Gemini"),
    ("gemini-weekly", "每周", "Gemini"),
    ("3p-5h", "5 小时", "Claude/GPT"),
    ("3p-weekly", "每周", "Claude/GPT"),
)
# agy-swap limitedPools 的池名 → 窗口组名（与 _AGY_WINDOWS 的组名一致）
_AGY_POOL_GROUPS = (("gemini", "Gemini"), ("3p", "Claude/GPT"))
_PROBLEM_KEEP_RE = re.compile(r"[^A-Za-z0-9_.-]")
_TOOL_COMMANDS = {"claude": "cswap", "agy": "agy-swap"}


def _clean_text(text: str) -> str:
    return redaction.redact(text).replace("@", "[已隐去]")


def _parse_iso_unix(val) -> float | None:
    if not isinstance(val, str):
        return None
    text = val.strip()
    if not text or ("T" not in text and "t" not in text):
        return None
    try:
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        dt = datetime.fromisoformat(text)
    except ValueError:
        return None
    if dt.tzinfo is None:
        return None
    return dt.timestamp()


def _clamp_pct(val) -> float | int | None:
    if isinstance(val, bool) or not isinstance(val, (int, float)):
        return None
    if not math.isfinite(val):
        return None
    if val < 0:
        return 0
    if val > 100:
        return 100
    return val


def _account_email(acc: dict) -> str | None:
    email = acc.get("email")
    if isinstance(email, str) and email.strip():
        return email
    return None


def _account_label(acc: dict, number: int, email: str | None = None) -> str:
    alias_raw = acc.get("alias")
    alias: str | None = None
    if isinstance(alias_raw, str):
        stripped = alias_raw.strip()
        if stripped and "@" not in stripped and stripped != email:
            cleaned = _clean_text(stripped)
            if cleaned:
                alias = cleaned
    if alias and email:
        return f"{alias} · {email}"
    if email:
        return email
    if alias:
        return alias
    return f"账号 {number}"


def _format_problem(usage_error) -> str | None:
    if not isinstance(usage_error, str) or not usage_error.strip():
        return None
    # Redact emails/secrets before character filtering so local/domain letters never leak.
    redacted = redaction.redact(usage_error)
    kept = _PROBLEM_KEEP_RE.sub("", redacted)[:40]
    if not kept:
        return "最近一次读取失败"
    return f"最近一次读取失败（{kept}）"


def _format_tool_error(tool_cmd: str, err_val) -> str:
    if isinstance(err_val, dict):
        msg = err_val.get("message")
        if not isinstance(msg, str) or not msg.strip():
            msg = err_val.get("code")
        if not isinstance(msg, str):
            msg = str(err_val)
    else:
        msg = str(err_val)
    cleaned = _clean_text(msg.strip())[:80]
    return f"{tool_cmd} 报错：{cleaned}"


def _claude_windows(acc: dict) -> tuple[list[dict], bool]:
    usage = acc.get("usage")
    used_last_good = False
    if not isinstance(usage, dict):
        last_good = acc.get("lastGoodUsage")
        if isinstance(last_good, dict):
            usage = last_good
            used_last_good = True
        else:
            return [], False

    windows: list[dict] = []
    seen_keys: set[str] = set()

    five_hour = usage.get("fiveHour")
    if isinstance(five_hour, dict):
        pct = _clamp_pct(five_hour.get("pct"))
        if pct is not None:
            seen_keys.add("five_hour")
            windows.append({
                "key": "five_hour",
                "label": "5 小时",
                "group": None,
                "used_pct": pct,
                "resets_at": _parse_iso_unix(five_hour.get("resetsAt")),
            })

    seven_day = usage.get("sevenDay")
    if isinstance(seven_day, dict):
        pct = _clamp_pct(seven_day.get("pct"))
        if pct is not None:
            seen_keys.add("seven_day")
            windows.append({
                "key": "seven_day",
                "label": "每周",
                "group": None,
                "used_pct": pct,
                "resets_at": _parse_iso_unix(seven_day.get("resetsAt")),
            })

    scoped = usage.get("scoped")
    if isinstance(scoped, list):
        for item in scoped:
            if not isinstance(item, dict):
                continue
            name = item.get("name")
            if not isinstance(name, str):
                continue
            clean_name = _clean_text(name.strip())
            if not clean_name:
                continue
            key = f"scoped:{clean_name}"
            if key in seen_keys:
                continue
            pct = _clamp_pct(item.get("pct"))
            if pct is None:
                continue
            seen_keys.add(key)
            windows.append({
                "key": key,
                "label": f"{clean_name} 每周",
                "group": None,
                "used_pct": pct,
                "resets_at": _parse_iso_unix(item.get("resetsAt")),
            })

    return windows, used_last_good


def _agy_windows(acc: dict) -> list[dict]:
    usage = acc.get("usage")
    if not isinstance(usage, dict):
        return []
    windows: list[dict] = []
    for key, label, group in _AGY_WINDOWS:
        raw = usage.get(key)
        if not isinstance(raw, dict):
            continue
        pct = _clamp_pct(raw.get("usedPct"))
        if pct is None:
            continue
        windows.append({
            "key": key,
            "label": label,
            "group": group,
            "used_pct": pct,
            "resets_at": _parse_iso_unix(raw.get("resetsAt")),
        })
    return windows


def _agy_group_limits(acc: dict) -> dict[str, float]:
    """agy-swap limitedPools → {组名: 限流截止 Unix 秒}，只列被限的组。"""
    pools = acc.get("limitedPools")
    if not isinstance(pools, dict):
        return {}
    limits: dict[str, float] = {}
    for pool, group in _AGY_POOL_GROUPS:
        raw = pools.get(pool)
        if not isinstance(raw, dict):
            continue
        until = _parse_iso_unix(raw.get("until"))
        if until is not None:
            limits[group] = until
    return limits


def project(tool: str, data, now: float) -> tuple[list[dict], str | None]:
    """Project raw JSON from cswap ('claude') or agy-swap ('agy') into /api/usage accounts."""
    if tool not in _TOOL_COMMANDS:
        raise ValueError(f"unknown tool {tool!r}")
    tool_cmd = _TOOL_COMMANDS[tool]

    if not isinstance(data, dict):
        return [], "输出格式不支持（顶层不是对象）"

    version = data.get("schemaVersion")
    if isinstance(version, bool) or version != 1:
        ver_text = _clean_text(str(version))[:40]
        return [], f"输出格式不支持（schemaVersion {ver_text}）"

    if data.get("error") is not None:
        return [], _format_tool_error(tool_cmd, data["error"])

    raw_accounts = data.get("accounts")
    if not isinstance(raw_accounts, list):
        return [], "输出格式不支持（缺少 accounts 列表）"

    in_use_counts: dict[int, int] = {}
    if tool == "agy":
        instances = data.get("runningInstances")
        if isinstance(instances, list):
            for inst in instances:
                if not isinstance(inst, dict):
                    continue
                acct_num = inst.get("accountNumber")
                if not isinstance(acct_num, bool) and isinstance(acct_num, int):
                    in_use_counts[acct_num] = in_use_counts.get(acct_num, 0) + 1

    accounts: list[dict] = []
    seen_numbers: set[int] = set()
    for acc in raw_accounts:
        if not isinstance(acc, dict):
            continue
        number = acc.get("number")
        if isinstance(number, bool) or not isinstance(number, int):
            continue
        if number in seen_numbers:
            continue
        seen_numbers.add(number)

        if tool == "claude":
            windows, used_last_good = _claude_windows(acc)
            plan_obj = acc.get("plan")
            raw_plan = plan_obj.get("label") if isinstance(plan_obj, dict) else None
            plan = _clean_text(raw_plan.strip()) if isinstance(raw_plan, str) and raw_plan.strip() else None
            age = acc.get("lastGoodAgeSeconds") if acc.get("usage") is None else acc.get("usageAgeSeconds")
            if age is None and acc.get("usage") is not None:
                age = acc.get("lastGoodAgeSeconds")
            windows_in_use = 0
            group_limits: dict[str, float] = {}
        else:
            windows = _agy_windows(acc)
            used_last_good = False
            plan = None
            age = acc.get("usageAgeSeconds")
            windows_in_use = in_use_counts.get(number, 0)
            group_limits = _agy_group_limits(acc)

        seen_at = None
        if not isinstance(age, bool) and isinstance(age, (int, float)) and math.isfinite(age):
            seen_at = now - age

        problem = _format_problem(acc.get("usageError"))
        stale = bool(
            used_last_good
            or acc.get("usageStatus") != "ok"
            or problem is not None
        )

        email = _account_email(acc)
        accounts.append({
            "number": number,
            "label": _account_label(acc, number, email),
            "email": email,
            "plan": plan,
            "active": bool(acc.get("active")),
            "windows_in_use": windows_in_use,
            "seen_at": seen_at,
            "stale": stale,
            "problem": problem,
            "disabled": bool(acc.get("disabled")) or bool(acc.get("quarantined")),
            "limited_until": _parse_iso_unix(acc.get("limitedUntil")),
            "group_limited_until": group_limits,
            "windows": windows,
        })

    accounts.sort(key=lambda a: a["number"])
    return accounts, None
