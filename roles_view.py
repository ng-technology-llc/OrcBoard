"""后台读领队技能角色模型表模块（roles_view.py）。

读取领队技能合成后的真实生效角色模型表（roles.py show --json 和 history --json）。
只读、按需读取、自带独立小锁与缓存、不进入 Poller 轮询循环。
"""

from __future__ import annotations

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

import readonly

logger = logging.getLogger("orcboard.roles_view")

DEFAULT_ROLES_PY = "~/.claude/skills/lead/scripts/roles.py"  # copy-ok: 路径名
DEFAULT_ROLES_BASE = "~/.claude/skills/lead/roles.json"  # copy-ok: 路径名
DEFAULT_ROLES_LOCAL = "~/.config/lead/roles.local.json"  # copy-ok: 路径名

ROLE_NAMES = (
    "lead",  # copy-ok: 角色名
    "implement",
    "review",
    "test-writer",
    "fixer",
    "merge-main",
    "plan",
    "plan-review",
    "judge",
    "research",
    "prod-evidence",
    "relay",
)

_lock = threading.Lock()
_cached_data: dict[str, Any] | None = None
_last_read_time: float = 0.0
_last_fail_time: float = 0.0
_last_error_reason: str | None = None
_last_base_stat: tuple[int, int] | None = None
_last_local_stat: tuple[int, int] | None = None
_force_reload: bool = False

HISTORY_LIMIT = 20


def _now() -> float:
    return time.time()


def get_roles_script() -> Path:
    env = os.environ.get("ORCBOARD_ROLES_PY")
    return Path(env).expanduser() if env else Path(DEFAULT_ROLES_PY).expanduser()


def _get_base_path() -> Path:
    env = os.environ.get("ORCBOARD_ROLES")
    return Path(env).expanduser() if env else Path(DEFAULT_ROLES_BASE).expanduser()


def _get_local_path() -> Path:
    env = os.environ.get("LEAD_ROLES_LOCAL")
    return Path(env).expanduser() if env else Path(DEFAULT_ROLES_LOCAL).expanduser()


def _stat_file(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
        return (st.st_mtime_ns, st.st_size)
    except OSError:
        return None


def _format_time_iso(ts: float) -> str:
    dt = datetime.fromtimestamp(ts, tz=timezone.utc)
    return dt.isoformat()


def _parse_history_time(at_str: str | None) -> str | None:
    if not at_str or not isinstance(at_str, str):
        return None
    m = re.match(r"^(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(?:\.(\d+))?Z?$", at_str)
    if m:
        year, month, day, hour, minute, second = m.groups()[:6]
        return f"{year}-{month}-{day}T{hour}:{minute}:{second}Z"
    return at_str


def _history_at_iso(at_str: str | None) -> str | None:
    """改动记录 history[].at 转 ISO；last_modified 仍走 _parse_history_time，保持原样（#2440）。"""
    if not at_str or not isinstance(at_str, str):
        return None
    # roles.py 记的时刻形如 20260103T100000000000Z：秒后直接接 6 位微秒，没有小数点
    m = re.fullmatch(r"(\d{4})(\d{2})(\d{2})T(\d{2})(\d{2})(\d{2})(?:\.?(\d+))?Z?", at_str)
    if m:
        year, month, day, hour, minute, second = m.groups()[:6]
        return f"{year}-{month}-{day}T{hour}:{minute}:{second}Z"
    return at_str


def _format_single_config(cfg: dict[str, Any], agents: dict[str, Any]) -> dict[str, Any]:
    model = cfg.get("model")
    effort = cfg.get("effort")
    source = cfg.get("source", "default")
    kind = cfg.get("kind")
    fallback_raw = cfg.get("fallback") or []
    fallback = []
    for fb in fallback_raw:
        ag = agents.get(fb, {}) if isinstance(agents, dict) else {}
        fb_model = ag.get("model", fb)
        fb_effort = ag.get("effort")
        fallback.append({
            "name": fb,
            "model": fb_model,
            "effort": fb_effort,
        })
    res: dict[str, Any] = {
        "model": model,
        "effort": effort,
        "fallback": fallback,
        "source": source,
    }
    if kind:
        res["kind"] = kind
    use = cfg.get("use")
    if isinstance(use, str) and use:
        res["agent"] = use
    return res


def _model_options(raw_roles: dict[str, Any], raw_agents: dict[str, Any]) -> dict[str, list[str]]:
    """可选模型按 agent 的 kind 分组：该 kind 所有 agent 的模型，加上用该 kind agent 的角色行和 by_risk 档的模型。

    去掉 none 和空值，去重，按字母排。页面只从这里给模型下拉，不另写名单（#2440）。
    """
    groups: dict[str, set[str]] = {}

    def add(kind: Any, model: Any) -> None:
        if not isinstance(kind, str) or not kind:
            return
        bucket = groups.setdefault(kind, set())
        if isinstance(model, str) and model and model != "none":
            bucket.add(model)

    for agent in raw_agents.values():
        if isinstance(agent, dict):
            add(agent.get("kind"), agent.get("model"))

    def add_row(row: Any) -> None:
        if not isinstance(row, dict):
            return
        agent = raw_agents.get(row.get("use"))
        kind = agent.get("kind") if isinstance(agent, dict) else row.get("kind")
        if not isinstance(row.get("model"), str) or row.get("model") in ("", "none"):
            return
        add(kind, row.get("model"))

    for cfg in raw_roles.values():
        add_row(cfg)
        by_risk = cfg.get("by_risk") if isinstance(cfg, dict) else None
        if isinstance(by_risk, dict):
            for tier in by_risk.values():
                add_row(tier)
    return {kind: sorted(models) for kind, models in sorted(groups.items())}


def _history_entries(history_data: list[Any]) -> list[dict[str, Any]]:
    """改动记录只留 at（换成 ISO）和 command，新的在前，最多 HISTORY_LIMIT 条。"""
    entries: list[dict[str, Any]] = []
    for item in history_data if isinstance(history_data, list) else []:
        if not isinstance(item, dict):
            continue
        command = item.get("command")
        entries.append({
            "at": _history_at_iso(item.get("at")),
            "command": command if isinstance(command, str) else "",
        })
        if len(entries) >= HISTORY_LIMIT:
            break
    return entries


def _format_snapshot(show_data: dict[str, Any], history_data: list[Any], read_ts: float) -> dict[str, Any]:
    raw_roles = show_data.get("roles") or {}
    raw_agents = show_data.get("agents") or {}
    if not isinstance(raw_agents, dict):
        raw_agents = {}
    sources = show_data.get("sources") or {}

    formatted_roles: dict[str, Any] = {}
    for role_name in ROLE_NAMES:
        if role_name not in raw_roles:
            continue
        cfg = raw_roles[role_name]
        if not isinstance(cfg, dict):
            continue
        formatted = _format_single_config(cfg, raw_agents)
        formatted["name"] = role_name
        by_risk_raw = cfg.get("by_risk")
        if isinstance(by_risk_raw, dict):
            by_risk: dict[str, Any] = {}
            for risk in ("high", "normal", "low"):
                if risk in by_risk_raw and isinstance(by_risk_raw[risk], dict):
                    by_risk[risk] = _format_single_config(by_risk_raw[risk], raw_agents)
            formatted["by_risk"] = by_risk
        formatted_roles[role_name] = formatted

    # 最新一次修改时刻
    last_mod = None
    if isinstance(history_data, list) and history_data:
        first = history_data[0]
        if isinstance(first, dict):
            last_mod = _parse_history_time(first.get("at"))

    return {
        "roles": formatted_roles,
        "mode": show_data.get("mode", "default"),
        "mode_source": sources.get("mode", "default"),
        "max_working_workers": show_data.get("max_working_workers", 72),
        "max_working_workers_source": sources.get("max_working_workers", "default"),
        "sha256": show_data.get("sha256"),
        "fetched_at": _format_time_iso(read_ts),
        "last_modified": last_mod,
        "agents": raw_agents,
        "model_options": _model_options(raw_roles if isinstance(raw_roles, dict) else {}, raw_agents),
        "history": _history_entries(history_data),
    }


def _run_script() -> tuple[dict[str, Any] | None, list[Any] | None, str | None]:
    """执行 roles.py show 和 history，返回 (show_data, history_data, error_reason)。"""
    script = get_roles_script()
    if not script.is_file():
        return None, None, "没有找到领队技能"  # copy-ok: 人话失败原因

    cmd_show = [sys.executable, str(script), "show", "--json"]
    cmd_history = [sys.executable, str(script), "history", "--json", "--limit", "20"]

    # 检查只读白名单
    try:
        readonly.check_exec(cmd_show)
        readonly.check_exec(cmd_history)
    except readonly.ReadOnlyRefused as exc:
        logger.warning("roles.py readonly check refused: %s", exc)
        return None, None, "领队技能返回的内容看不懂"  # copy-ok: 人话失败原因

    # 1. 运行 show --json
    try:
        proc_show = subprocess.run(
            cmd_show,
            capture_output=True,
            text=True,
            timeout=10,
        )
    except subprocess.TimeoutExpired:
        logger.warning("roles.py show timeout after 10s")
        return None, None, "领队技能 10 秒没有回应"  # copy-ok: 人话失败原因
    except OSError as exc:
        logger.warning("roles.py show OSError: %s", exc)
        return None, None, "没有找到领队技能"  # copy-ok: 人话失败原因

    if proc_show.returncode == 4:
        logger.warning("roles.py show failed with code 4: %s", proc_show.stderr.strip())
        return None, None, "领队技能的表有错，领队需要先修好"  # copy-ok: 人话失败原因
    elif proc_show.returncode != 0:
        logger.warning("roles.py show exit %s: %s", proc_show.returncode, proc_show.stderr.strip())
        return None, None, "领队技能返回的内容看不懂"  # copy-ok: 人话失败原因

    try:
        show_data = json.loads(proc_show.stdout)
    except Exception as exc:
        logger.warning("roles.py show output not JSON: %s", exc)
        return None, None, "领队技能返回的内容看不懂"  # copy-ok: 人话失败原因

    if not isinstance(show_data, dict) or "roles" not in show_data or "agents" not in show_data:
        logger.warning("roles.py show output missing roles or agents")
        return None, None, "领队技能返回的内容看不懂"  # copy-ok: 人话失败原因

    # 2. 运行 history --json
    history_data: list[Any] = []
    try:
        proc_hist = subprocess.run(
            cmd_history,
            capture_output=True,
            text=True,
            timeout=10,
        )
        if proc_hist.returncode == 0:
            parsed = json.loads(proc_hist.stdout)
            if isinstance(parsed, list):
                history_data = parsed
    except Exception as exc:
        logger.warning("roles.py history failed (non-fatal): %s", exc)

    return show_data, history_data, None


def snapshot() -> dict[str, Any]:
    """返回整理后的角色模型表快照。"""
    global _cached_data, _last_read_time, _last_fail_time, _last_error_reason
    global _last_base_stat, _last_local_stat, _force_reload

    now = _now()
    base_path = _get_base_path()
    local_path = _get_local_path()

    with _lock:
        cur_base_stat = _stat_file(base_path)
        cur_local_stat = _stat_file(local_path)

        need_reload = False
        if _cached_data is None or _force_reload:
            need_reload = True
        elif cur_base_stat != _last_base_stat:
            need_reload = True
        elif cur_local_stat != _last_local_stat:
            need_reload = True
        elif now - _last_read_time >= 600:
            need_reload = True

        # 如果处于失败冷却期（30秒内），直接返回
        if need_reload and _last_fail_time > 0 and (now - _last_fail_time < 30):
            need_reload = False

        if not need_reload:
            if _cached_data is not None:
                res = dict(_cached_data)
                if _last_error_reason:
                    res["error"] = _last_error_reason
                return res
            return {"error": _last_error_reason or "没有找到领队技能"}  # copy-ok: 人话失败原因

        # 执行读取
        show_data, history_data, error_reason = _run_script()
        now_after = _now()

        if error_reason is not None:
            _last_fail_time = now_after
            _last_error_reason = error_reason
            if _cached_data is not None:
                res = dict(_cached_data)
                res["error"] = error_reason
                return res
            return {"error": error_reason}

        # 成功
        _last_fail_time = 0.0
        _last_error_reason = None
        _last_read_time = now_after
        _last_base_stat = cur_base_stat
        _last_local_stat = cur_local_stat
        _force_reload = False
        _cached_data = _format_snapshot(show_data, history_data, now_after)
        return dict(_cached_data)


def invalidate() -> None:
    """表刚被写过（POST /api/roles）：下一次 snapshot() 一定重读，不看表文件的 stat、不等失败冷却。

    旧快照留着：重读失败时照旧带 error 回旧表。
    """
    global _force_reload, _last_fail_time
    with _lock:
        _force_reload = True
        _last_fail_time = 0.0


def reset_cache_for_test() -> None:
    """仅供测试重置模块状态。"""
    global _cached_data, _last_read_time, _last_fail_time, _last_error_reason
    global _last_base_stat, _last_local_stat, _force_reload
    with _lock:
        _force_reload = False
        _cached_data = None
        _last_read_time = 0.0
        _last_fail_time = 0.0
        _last_error_reason = None
        _last_base_stat = None
        _last_local_stat = None
