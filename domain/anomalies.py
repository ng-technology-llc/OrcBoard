"""Anomaly detection and watchdog reporting."""

import re

from common.timefmt import _parse_ts, _utc_z
from domain.workers import (
    BACKGROUND_WAIT_SECONDS,
    NO_TOOL_SECONDS,
    STOPPED_SECONDS,
    waiting_background,
)

def _span(seconds):
    minutes = int(seconds // 60)
    if minutes < 60:
        return f"{minutes} 分钟"
    return f"{minutes // 60} 小时" + (f" {minutes % 60} 分钟" if minutes % 60 else "")


def progress_anomaly(progress, waiting_background=0):
    """(anomaly, level, detail, kind) for a working agent that is not moving, or None.
    kind is the anomaly_kind code the page judges by; the anomaly text is only for people to read.
    progress: Progress.state from its transcript, plus "dead" (its process is gone) and "screen" (parse_stall_screen).
    waiting_background: its subagents and Monitors still out; a turn that ended while they run is not stopped (#431)."""
    progress = progress or {}
    screen = progress.get("screen") or {}
    idle, waiting, pending, ended = (progress.get(k) for k in ("idle", "waiting", "pending", "ended"))
    if progress.get("dead"):
        return "已停止", "bad", "进程已退出，Herdr 仍报告为工作中", "stopped"
    if screen.get("kind") == "rate_limit":
        return "接口限流 429，无进展", "bad", f"{_span(idle or 0)}无工具调用", "rate_limit"
    if ended is not None and ended >= STOPPED_SECONDS and not waiting_background:
        return "已停止", "bad", f"本轮已于 {_span(ended)}前结束，Herdr 仍报告为工作中", "stopped"
    if screen.get("kind") == "shell":
        return "已停止", "bad", "屏幕已回到 shell 提示符", "stopped"
    waited = waiting if waiting is not None else screen.get("seconds") if screen.get("kind") == "background" else None
    if waited is not None and waited >= BACKGROUND_WAIT_SECONDS:
        return f"等待后台命令 {_span(waited)}", "warn", "", "waiting_background"
    if pending is not None:
        if pending >= BACKGROUND_WAIT_SECONDS:
            return f"等待命令 {_span(pending)}", "warn", "", "waiting_command"
        return None
    if waiting is None and idle is not None and idle >= NO_TOOL_SECONDS:
        if screen.get("kind") == "repeat":
            return "输出重复，无工具调用", "bad", f"{_span(idle)}无工具调用", "repeat"
        return f"{_span(idle)}无工具调用", "bad" if idle >= 3600 else "warn", "", "no_tool_call"
    return None


def _anomaly_key(row):
    """What makes a row's anomaly the same one round after round (#619): the row it sits on and its anomaly_kind.
    The words are not the key: they carry counts and minutes that change while the anomaly stays."""
    kind = row.get("anomaly_kind") or re.sub(r"\d+", "N", str(row.get("anomaly")))
    if row.get("type") == "item":
        number, repo = row.get("number"), row.get("repo")
        return f"item:{repo}#{number}:{kind}" if number and repo else f"item:{row.get('id')}:{kind}"
    if row.get("type") == "run":
        return f"run:{row.get('id')}:{kind}"
    return f"agent:{row.get('pane')}:{kind}"


def _problem_key(text):
    """The same lead health problem (lead_health.health) while its counts, issue list or error words change (#619)."""
    head = str(text).split("：", 1)[0]
    return re.sub(r"\d+", "N", head)


def stamp_anomaly_since(projects, tracker, now, settled):
    """Put on every anomaly the board shows the moment it first appeared (#619), as UTC ...Z.

    A row, worker or lead with an `anomaly` gets `anomaly_since`; the lead's health gets `problems_since`
    ({problem text: moment}). The moments live in the tracker and so in the state file: they survive a restart.
    settled: the facts are complete, so an anomaly missing from this round is gone (Tracker.first_seen)."""
    marks, problems = [], []
    for p in projects:
        lead = p.get("lead") if isinstance(p.get("lead"), dict) else None  # copy-ok: 接口字段
        for row in [*(p.get("rows") or ()), *(p.get("all_agents") or ()), *([lead] if lead else ())]:
            if not isinstance(row, dict):
                continue
            if row.get("anomaly"):
                marks.append((row, f"{p['id']}|{_anomaly_key(row)}"))
            else:
                row.pop("anomaly_since", None)
        health = lead.get("health") if lead else None
        if isinstance(health, dict) and isinstance(health.get("problems"), list):
            health["problems_since"] = {}
            for text in health["problems"]:
                problems.append((health["problems_since"], str(text), f"{p['id']}|problem:{_problem_key(text)}"))
    first = tracker.first_seen({key for _, key in marks} | {key for _, _, key in problems}, now, settled)
    for row, key in marks:
        row["anomaly_since"] = _utc_z(first[key])
    for since, text, key in problems:
        since[text] = _utc_z(first[key])


WATCHDOG_GAP_SECONDS = 300
WATCHDOG_REPORTED_SECONDS = 30 * 60


def watchdog_view(found, now, has_live_work):
    """What the board shows of a project's watchdog (看门程序, #395, #789). found is the watcher's
    {"running": bool, "watch": contents of watch.json or None} for the project. The state is running while its
    process runs; running with "between_rounds": true when the process is absent but last scan is within
    WATCHDOG_GAP_SECONDS; reported when it stopped after a problem it reported (reported not empty, last scan within
    WATCHDOG_REPORTED_SECONDS); otherwise stopped. found["unknown"] means the process read failed (#510): the state
    then is the last complete reading, marked "unknown": true, or "unknown" itself when there was none yet."""
    found = found or {}
    watch = found.get("watch") if isinstance(found.get("watch"), dict) else {}
    scanned_at = watch.get("updated_at") if isinstance(watch.get("updated_at"), str) else None
    scanned = _parse_ts(scanned_at)
    reported_raw = watch.get("reported")
    reported = [str(text) for text in reported_raw.values()] if isinstance(reported_raw, dict) else []
    between_rounds = False
    single_backend = bool(found.get("single_backend"))
    if single_backend:
        state = "running"
    elif found.get("running") is None and found.get("unknown"):
        state = "unknown"
    elif found.get("running"):
        state = "running"
    elif scanned is not None and now - scanned <= WATCHDOG_GAP_SECONDS:
        state = "running"
        between_rounds = True
    elif reported and scanned is not None and now - scanned <= WATCHDOG_REPORTED_SECONDS:
        state = "reported"
    else:
        state = "stopped"
    view = {"state": state, "last_scan_at": scanned_at, "reported": reported, "has_live_work": bool(has_live_work)}
    if between_rounds and not single_backend:
        view["between_rounds"] = True
    if found.get("unknown") and not single_backend:
        view["unknown"] = True
    return view
