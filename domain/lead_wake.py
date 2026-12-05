"""Pure rules for single-backend lead waking, watchdog guard passes, and restart catch-up (#247).

Tier-2 domain module: standard library + tier-1/tier-2 only, no disk I/O,
no subprocesses, no network sockets, and no wall-clock calls (callers pass `now`).
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence, Set as AbstractSet
from datetime import datetime, timedelta, timezone
import hashlib
import json
import math
import re
from typing import Any

from common.names import _ROLE_TAGS, _parse_worker_name, is_lead_name
from domain.screen import parse_stall_screen
from orc.base.screen import (
    STATUS_BAR_COUNTDOWN_PATTERN,
    STATUS_BAR_CTX_PATTERN,
    STATUS_BAR_RESET_PATTERN,
)

BOARD_AUTO_PREFIX = "【看板自动消息】"

SIGNAL_WORKER_ALERT = "worker_alert"
SIGNAL_WORKER_STALL = "worker_stall"
SIGNAL_RELAY_EVENT = "relay_event"
SIGNAL_GITHUB_ISSUE = "github_issue"
SIGNAL_GUARD_ALERT = "guard_alert"

DEFAULT_HANDOVER_TTL_SECONDS = 5 * 60.0
STALL_THRESHOLD_SECONDS = 60 * 60.0
STALL_RECHECK_SECONDS = 5 * 60.0
NO_RELAY_STALL_SECONDS = 10 * 60.0
DEAD_RELAY_CONFIRM_SECONDS = 5 * 60.0
UNHANDLED_WAKE_SECONDS = 10 * 60.0
GITHUB_RECHECK_SECONDS = 5 * 60.0
MERGE_BATCH_SECONDS = 5.0
OUTAGE_GAP_SECONDS = 5 * 60.0
AUTO_RESTART_LIMIT = 2
AUTO_RESTART_WINDOW_SECONDS = 60 * 60.0
UNSURE_PILE_THRESHOLD = 10
LOAD_LIMIT = 40.0
FREE_MEMORY_FLOOR_PCT = 15.0
LOAD_ALERT_GAP_SECONDS = 60 * 60.0
LOAD_ALERT_KEEP = 50
BACKGROUND_STALL_SECONDS = 2 * 60 * 60.0

READY_LABEL = "ready-for-agent"
RED_MARKER_NAMES = ("main-red", "deploy-red")
CI_RED_SUFFIX = "-ci-red"
WORKER_LINE_PREFIXES = ("DONE", "BLOCKED", "REVIEW", "CHECK", "PLAN")
SENTENCE_CHARS = 80
LOG_TAIL_CHARS = 120
FULL_GATE_FINISHED = frozenset({"passed", "failed", "timed_out"})
FULL_GATE_FAILED_RESULTS = frozenset({"failed", "timed_out"})
COMMIT_PATTERN = re.compile(r"[0-9a-f]{40}")
RE_COMMIT_SHA = re.compile(r"[0-9a-f]{7,40}")
CONCLUSION_CLOCK_SKEW = timedelta(seconds=10)
_WAITING_STEP_ROLES = {
    "waiting_test_writer": {"test-writer"},
    "waiting_implementer": {"implement"},
    "waiting_fixer": {"fixer"},
    "waiting_review": {"review"},
    "implementer_done": {"review"},
    "waiting_merge_main": {"merge-main"},
}
_STALL_CONFIRM_KINDS = frozenset({"quota", "rate_limit", "repeat", "shell"})
_ANSI_ESCAPE_RE = re.compile(r"\x1B(?:[@-Z\\-_]|\[[0-?]*[ -/]*[@-~])")
_TIMER_DURATION_RE = re.compile(
    r"(?<![\w./-])(?:\d+d\s*)?(?:\d+h\s*)?(?:\d+m\s*)?\d+(?:\.\d+)?s(?![\w./-])"
    r"|(?<![\w./-])\d+d(?:\s*\d+h(?:\s*\d+m)?)?(?![\w./-])"
    r"|(?<![\w./-])\d+h(?:\s*\d+m)?(?![\w./-])"
    r"|(?<![\w./-])\d+m(?![\w./-])"
    r"|(?<![\w./-])\d+(?:\.\d+)?\s*(?:ms|msec|secs?|seconds?|mins?|minutes?|hrs?|hours?)\b",
    re.I,
)
_CLOCK_TIMER_RE = re.compile(r"(?<![\w./:-])\d{1,2}:\d{2}(?::\d{2})?(?:\.\d+)?(?![\w./:-])")
_CONTEXT_LEFT_RE = re.compile(r"\b\d+(?:\.\d+)?%\s*context\s+left\b", re.I)
_BRAILLE_SPIN_RE = re.compile(r"[\u2800-\u28ff]+")
_SPINNER_STAR_START_RE = re.compile(r"^(\s*)[✻✽✳✢✶]")
_HINT_FRAGMENT_RE = re.compile(
    r"(?:[•·]\s*)?(?:(?:\bctrl[+-]c\s*/\s*)?\besc\s+to\s+interrupt\b|\bctrl[+-]c\s+to\s+interrupt\b"
    r"|\bctrl[+-]b\s+to\s+(?:run\s+in\s+)?background\b|\bshift\+tab\b"
    r"|\bfor\s+shortcuts\b|\?\s+for\s+help\b|\besc\s+to\s+cancel\b)",
    re.I,
)
_EMPTY_PAREN_RE = re.compile(r"\([\s•·/,]*\)")
_STATUS_FRAGMENT_RE = re.compile(
    r"\b(?:ctx\b[^\n%]*%|\d+(?:\.\d+)?%\s*context\s+left|resets?\s+at\s+[^()\n•·]*|(?:5h|7d)\b[^\n%]*%)"
    r"|(?:\bin\s+\d+d\s+\d+h\b|\bin\s+\d+h\s+\d+m\b|\bin\s+\d+[dhms]\b)",
    re.I,
)
_ELAPSED_PAREN_RE = re.compile(
    r"\(\s*(?:(?:\d+[dhms]\s*)+|\d{1,2}:\d{2}(?::\d{2})?|elapsed[^)]*|•|·|/|,|\s)*\)",
    re.I,
)
_PAREN_CONTENT_RE = re.compile(r"\(([^()\n]*)\)")
_ELAPSED_SECONDS_RE = re.compile(
    r"(?<![\w./-])(?:(?:(?P<d>\d+)\s*d\s*)?(?:(?P<h>\d+)\s*h\s*)?(?:(?P<m>\d+)\s*m\s*)?(?P<s>\d+(?:\.\d+)?)\s*s\b"
    r"|(?P<h2>\d+)\s*h(?:\s*(?P<m2>\d+)\s*m)?\b"
    r"|(?P<m3>\d+)\s*m\b)",
    re.I,
)
_COMPLETED_OR_IDLE_LINE_RE = re.compile(
    r"^(?:OK|PASS|PASSED|FAIL|FAILED|ERROR|DONE|FINISHED|SUCCESS)\b"
    r"|\bRan\s+\d+\s+tests?\b"
    r"|\b\d+\s+(?:passed|failed|skipped|errors?)\b"
    r"|\b(?:build|tests?|run)\s+(?:completed|finished|succeeded|failed|aborted)\b"
    r"|\btest_\w+.*\.\.\.\s*(?:ok|PASS|PASSED|FAIL|FAILED|ERROR|SKIP(?:PED)?)\b"
    r"|^[✻✽✳✢✶•◦⏺●]\s+.*·\s*done\b"
    r"|^(?:\S+@\S+\s+|[~/]\S*\s*)?[%$#>❯›]\s*$",
    re.I,
)
_PROGRESS_FRACTION_RE = re.compile(r"\[\s*(\d+)\s*/\s*(\d+)\s*\]")
_PROGRESS_COUNT_RE = re.compile(
    r"(?<![/\d])(\d+)\s*/\s*(\d+)\s*(?:tests?|cases?|steps?|files?|通过|完成)\b",
    re.I,
)
_ACTIVE_PROGRESS_RE = re.compile(
    r"(?:^\s*(?:[•◦✻✽✳✢✶⏺●]\s+)?(?:Testing|Running(?:\s+\w+){0,2}\s+tests?|Building|Compiling)\b"
    r"|测试进度|正在(?:运行|测试|执行|检查|构建))",
    re.I,
)
_FALSE_ENV_VALUES = frozenset({"0", "false", "off", "no"})
_TRUE_ENV_VALUES = frozenset({"1", "true", "on", "yes", "all", "*"})


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch number, datetime, or ISO-8601 string into UTC epoch seconds."""
    if value is None or isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        num = float(value)
        return num if math.isfinite(num) else None
    if isinstance(value, datetime):
        dt = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    if isinstance(value, str):
        text = value.strip()
        if not text:
            return None
        if text.endswith(("Z", "z")):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
        except ValueError:
            return None
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return float(dt.timestamp())
    return None


def format_utc_z(ts: float) -> str:
    """Format UTC epoch seconds as `YYYY-MM-DDTHH:MM:SSZ`."""
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def first_line(value: Any) -> str:
    """Return the first non-empty stripped line of `value`, or empty string."""
    for line in str(value or "").splitlines():
        stripped = line.strip()
        if stripped:
            return stripped
    return ""


def last_line(*texts: str) -> str:
    """Return the last non-empty line from the first text that has one."""
    for text in texts:
        lines = [line.strip() for line in str(text or "").splitlines() if line.strip()]
        if lines:
            return lines[-1]
    return ""


def ensure_auto_prefix(text: str) -> str:
    """Ensure a board-generated wake message begins with BOARD_AUTO_PREFIX."""
    cleaned = str(text or "").strip()
    if not cleaned:
        return ""
    if cleaned.startswith(BOARD_AUTO_PREFIX):
        return cleaned
    return f"{BOARD_AUTO_PREFIX}{cleaned}"


def extract_issue_num(prefix: str, name: str) -> int | None:
    """Extract the issue number from `<prefix>-<letter><N>[suffix]` worker/relay names."""
    if not prefix or not name:
        return None
    match = re.match(rf"^{re.escape(prefix)}-[a-z]?([0-9]+)(?:[b-z])?$", str(name).strip())
    if match:
        try:
            return int(match.group(1))
        except ValueError:
            return None
    return None


def is_ephemeral_terminal(name: str | None, labels: Mapping[str, Any] | None = None) -> bool:
    """True for one-off read-only/ephemeral terminals (e.g. #250 inspect runs) that never trigger worker exit alerts."""
    lbl = labels if isinstance(labels, Mapping) else {}
    if str(lbl.get("orc.ephemeral") or "").strip().lower() in ("1", "true", "yes"):
        return True
    purpose = str(lbl.get("orc.purpose") or "").strip().lower()
    if purpose in ("inspect", "monitor", "ephemeral", "probe"):
        return True
    raw_name = str(name or "").strip().lower()
    return raw_name.startswith(("inspect-", "ephemeral-", "probe-"))


def classify_terminal_role(
    name: str | None,
    prefix: str,
    labels: Mapping[str, Any] | None = None,
) -> dict[str, Any] | None:
    """Identify whether a terminal belongs to `prefix` as a worker or relay (excluding leads and ephemerals)."""
    clean_name = str(name or "").strip()
    if not clean_name or is_lead_name(clean_name) or is_ephemeral_terminal(clean_name, labels):
        return None

    lbl = labels if isinstance(labels, Mapping) else {}
    raw_role = str(lbl.get("orc.role") or "").strip()
    raw_issue = lbl.get("orc.issue")
    label_issue: int | None = None
    if isinstance(raw_issue, int) and not isinstance(raw_issue, bool) and raw_issue > 0:
        label_issue = raw_issue
    elif isinstance(raw_issue, str) and raw_issue.strip().isdigit():
        label_issue = int(raw_issue.strip())

    prefixed = bool(prefix and clean_name.startswith(f"{prefix}-"))
    if not prefixed and not raw_role and label_issue is None:
        return None

    parsed = _parse_worker_name(clean_name)
    if parsed is not None:
        iss_num, role, _letter = parsed
        tag = _ROLE_TAGS.get(role) or {}
        kind = "relay" if tag.get("kind") == "process" else "worker"
        return {
            "kind": kind,
            "role": role,
            "issue": label_issue if label_issue is not None else iss_num,
            "name": clean_name,
        }

    if raw_role:
        kind = "relay" if raw_role == "relay" else "worker"
        return {
            "kind": kind,
            "role": raw_role,
            "issue": label_issue if label_issue is not None else extract_issue_num(prefix, clean_name),
            "name": clean_name,
        }

    iss_num = label_issue if label_issue is not None else extract_issue_num(prefix, clean_name)
    if prefixed:
        return {"kind": "worker", "role": None, "issue": iss_num, "name": clean_name}
    return None


def resolve_takeover_enabled(
    project_keys: Sequence[str],
    *,
    db_flags: Mapping[str, bool] | None = None,
    coord_flag: bool | None = None,
    env_value: str | None = None,
) -> bool:
    """Resolve whether single-backend lead-wake takeover is active for a project."""
    if isinstance(env_value, str):
        stripped = env_value.strip()
        lowered = stripped.lower()
        if lowered in _FALSE_ENV_VALUES:
            return False
        if lowered in _TRUE_ENV_VALUES:
            return True
        if stripped:
            tokens = {part.strip() for part in stripped.split(",") if part.strip()}
            if any(key in tokens for key in project_keys if key):
                return True

    if isinstance(coord_flag, bool):
        return coord_flag

    if isinstance(db_flags, Mapping):
        for key in project_keys:
            if key and isinstance(db_flags.get(key), bool):
                return bool(db_flags[key])
        if isinstance(db_flags.get("*"), bool):
            return bool(db_flags["*"])

    return False


def _is_expected_exit(
    role_info: Mapping[str, Any],
    *,
    ev_type: str,
    exit_code: int | None,
    reason: str | None,
    relay_states: Mapping[int, Mapping[str, Any]],
    held: AbstractSet[int],
) -> bool:
    iss_num = role_info.get("issue")
    if iss_num is not None and iss_num in held:
        return True

    relay_state = relay_states.get(iss_num) if iss_num is not None else None
    step = str((relay_state or {}).get("step") or "").strip()

    if role_info.get("kind") == "relay":
        if step in ("merged", "woken"):
            return True
        if exit_code == 0 and step == "merged":
            return True
        return False

    # Worker exit
    if step == "merged":
        return True

    clean_reason = str(reason or "").strip().lower()
    if exit_code is not None and exit_code != 0:
        return False
    if clean_reason in ("signal", "killed", "error", "crash", "lost"):
        return False

    if ev_type == "removed" or clean_reason == "removed":
        return True

    # If the relay exists and is actively waiting on this worker's role, a 0 exit while still waiting is unexpected.
    if relay_state is not None:
        waiting_roles = _WAITING_STEP_ROLES.get(step)
        role = role_info.get("role")
        if waiting_roles and role in waiting_roles:
            return False
        return True

    # Ad-hoc worker (no relay) exiting cleanly with 0 is normal completion.
    return exit_code == 0


def evaluate_terminal_event(
    event: Mapping[str, Any],
    *,
    prefix: str,
    project_key: str,
    relay_states: Mapping[int, Mapping[str, Any]],
    held: AbstractSet[int] = frozenset(),
    handover_suppressed: bool = False,
    now: float,
) -> dict[str, Any] | None:
    """Evaluate one normalized terminal event for Signal 1 (blocked, error, unexpected exit)."""
    if not isinstance(event, Mapping):
        return None
    name = str(event.get("name") or "").strip()
    labels = event.get("labels") if isinstance(event.get("labels"), Mapping) else {}
    role_info = classify_terminal_role(name, prefix, labels)
    if role_info is None:
        return None

    ev_type = str(event.get("type") or "").strip().lower()
    status = str(event.get("status") or "").strip().lower()
    state = str(event.get("state") or "").strip().lower()
    reason = event.get("reason")
    exit_code = event.get("exit_code")
    ref = str(event.get("ref") or "").strip()
    turn = event.get("turn")
    seq = event.get("seq")
    changed_at = parse_timestamp(event.get("changed_at"))
    stamp = changed_at if changed_at is not None else now
    iss_num = role_info.get("issue")
    who = "接力" if role_info["kind"] == "relay" else "工人"
    issue_tag = f"（#{iss_num}）" if iss_num is not None else ""

    if ev_type == "blocked" or status == "blocked":
        detail = first_line(reason) or "停在确认/选择框"
        # Use turn (or occurrence stamp when turn unavailable) so consecutive distinct blocks each wake once.
        occur = f"turn:{turn}" if turn is not None else f"seq:{seq}" if seq is not None else f"at:{int(stamp)}"
        dedup_key = f"s1:blocked:{project_key}:{name}:{occur}"
        return {
            "signal": SIGNAL_WORKER_ALERT,
            "kind": f"{role_info['kind']}_blocked",
            "target": name,
            "issue": iss_num,
            "dedup_key": dedup_key,
            "text": ensure_auto_prefix(
                f"{who} {name}{issue_tag} 卡在阻塞状态（{detail}），请检查并处理。"
            ),
            "at": stamp,
        }

    if ev_type == "error" or status == "error":
        detail = first_line(reason) or "运行报错"
        occur = f"turn:{turn}" if turn is not None else f"seq:{seq}" if seq is not None else f"at:{int(stamp)}"
        dedup_key = f"s1:error:{project_key}:{name}:{occur}"
        return {
            "signal": SIGNAL_WORKER_ALERT,
            "kind": f"{role_info['kind']}_error",
            "target": name,
            "issue": iss_num,
            "dedup_key": dedup_key,
            "text": ensure_auto_prefix(
                f"{who} {name}{issue_tag} 报错（{detail}），请检查并处理。"
            ),
            "at": stamp,
        }

    if ev_type in ("exit", "removed", "lost") or state in ("finished", "removed"):
        if handover_suppressed:
            return None
        if _is_expected_exit(
            role_info,
            ev_type=ev_type,
            exit_code=exit_code if isinstance(exit_code, int) and not isinstance(exit_code, bool) else None,
            reason=str(reason) if reason is not None else None,
            relay_states=relay_states,
            held=held,
        ):
            return None
        exit_part = f"exit={exit_code}" if isinstance(exit_code, int) and not isinstance(exit_code, bool) else (
            first_line(reason) or ev_type
        )
        dedup_key = f"s1:exit:{project_key}:{name}:{ref or 'noref'}"
        return {
            "signal": SIGNAL_WORKER_ALERT,
            "kind": f"{role_info['kind']}_unexpected_exit",
            "target": name,
            "issue": iss_num,
            "dedup_key": dedup_key,
            "text": ensure_auto_prefix(
                f"{who} {name}{issue_tag} 未预期退出（{exit_part}），请检查接力或工作目录状态。"
            ),
            "at": stamp,
        }

    return None


def diff_snapshot_alerts(
    prev_agents: Mapping[str, Mapping[str, Any]],
    curr_agents: Mapping[str, Mapping[str, Any]],
    *,
    prefix: str,
    project_key: str,
    relay_states: Mapping[int, Mapping[str, Any]],
    held: AbstractSet[int] = frozenset(),
    handover_suppressed: bool = False,
    now: float,
) -> list[dict[str, Any]]:
    """Detect Signal 1 alerts by comparing two snapshots (for herdr fallback and reconnect reconciliation)."""
    alerts: list[dict[str, Any]] = []
    for key, curr in sorted(curr_agents.items()):
        prev = prev_agents.get(key) or {}
        curr_status = str(curr.get("agent_status") or curr.get("status") or "").strip().lower()
        prev_status = str(prev.get("agent_status") or prev.get("status") or "").strip().lower()
        if curr_status in ("blocked", "error") and curr_status != prev_status:
            curr_turn = curr.get("turn") if curr.get("turn") is not None else curr.get("completion_seq")
            item = evaluate_terminal_event(
                {
                    "type": curr_status,
                    "ref": curr.get("pane_id") or key,
                    "name": curr.get("name") or curr.get("label"),
                    "status": curr_status,
                    "turn": curr_turn,
                    "labels": curr.get("labels") or {},
                    "changed_at": now,
                },
                prefix=prefix,
                project_key=project_key,
                relay_states=relay_states,
                held=held,
                handover_suppressed=handover_suppressed,
                now=now,
            )
            if item is not None:
                alerts.append(item)

    if not handover_suppressed:
        for key, prev in sorted(prev_agents.items()):
            if key in curr_agents:
                continue
            prev_status = str(prev.get("agent_status") or prev.get("status") or "").strip().lower()
            if prev_status not in ("working", "blocked", "idle", "done", "error"):
                continue
            prev_name = str(prev.get("name") or prev.get("label") or "").strip()
            prev_labels = prev.get("labels") if isinstance(prev.get("labels"), Mapping) else {}
            role_info = classify_terminal_role(prev_name, prefix, prev_labels)
            if role_info is not None and role_info["kind"] == "worker":
                iss_num = role_info.get("issue")
                if (iss_num is None or iss_num not in relay_states) and prev_status in ("idle", "done"):
                    continue
            item = evaluate_terminal_event(
                {
                    "type": "exit",
                    "ref": prev.get("pane_id") or key,
                    "name": prev_name,
                    "state": "finished",
                    "reason": "vanished",
                    "labels": prev_labels,
                    "changed_at": now,
                },
                prefix=prefix,
                project_key=project_key,
                relay_states=relay_states,
                held=held,
                handover_suppressed=False,
                now=now,
            )
            if item is not None:
                alerts.append(item)
    return alerts


def update_working_tracker(
    state_map: Mapping[str, Mapping[str, Any]] | None,
    agents: Sequence[Mapping[str, Any]],
    *,
    prefix: str,
    now: float,
    recent_activity_at: Mapping[str, float] | None = None,
    stall_threshold: float = STALL_THRESHOLD_SECONDS,
    recheck_seconds: float = STALL_RECHECK_SECONDS,
) -> tuple[dict[str, dict[str, Any]], list[dict[str, Any]]]:
    """Update working-worker activity tracking and pick workers due for a Signal 2 screen read."""
    next_state: dict[str, dict[str, Any]] = {}
    need_screen: list[dict[str, Any]] = []
    prev_map = state_map if isinstance(state_map, Mapping) else {}
    activity_map = recent_activity_at if isinstance(recent_activity_at, Mapping) else {}

    for ag in agents:
        if not isinstance(ag, Mapping):
            continue
        name = str(ag.get("name") or ag.get("label") or "").strip()
        labels = ag.get("labels") if isinstance(ag.get("labels"), Mapping) else {}
        role_info = classify_terminal_role(name, prefix, labels)
        if role_info is None or role_info["kind"] != "worker":
            continue
        pane = str(ag.get("pane_id") or ag.get("ref") or name).strip()
        if not pane:
            continue
        status = str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
        turn = ag.get("turn") if ag.get("turn") is not None else ag.get("completion_seq")
        agent_kind = str(ag.get("agent") or ag.get("kind") or "claude").strip().lower() or "claude"
        prev = dict(prev_map.get(pane) or {})

        if status != "working":
            next_state[pane] = {
                "pane": pane,
                "name": name,
                "agent_kind": agent_kind,
                "issue": role_info.get("issue"),
                "status": status,
                "turn": turn,
                "last_change_at": now,
                "stall_reported": False,
                "stall_checked_at": None,
                "screen_hash": None,
                "pending_alert": None,
            }
            continue

        prev_status = prev.get("status")
        prev_turn = prev.get("turn")
        last_change = float(prev.get("last_change_at") or now)
        stall_reported = bool(prev.get("stall_reported"))
        stall_checked_at = prev.get("stall_checked_at")
        screen_hash = prev.get("screen_hash")
        pending_alert = prev.get("pending_alert") if isinstance(prev.get("pending_alert"), Mapping) else None

        ext_activity = activity_map.get(pane)
        progressed = (
            prev_status != "working"
            or (turn is not None and prev_turn is not None and turn != prev_turn)
            or (isinstance(ext_activity, (int, float)) and float(ext_activity) > last_change)
        )
        if progressed:
            last_change = max(now, float(ext_activity)) if isinstance(ext_activity, (int, float)) else now
            stall_reported = False
            stall_checked_at = None
            screen_hash = None
            pending_alert = None

        entry = {
            "pane": pane,
            "name": name,
            "agent_kind": agent_kind,
            "issue": role_info.get("issue"),
            "status": status,
            "turn": turn,
            "last_change_at": last_change,
            "stall_reported": stall_reported,
            "stall_checked_at": stall_checked_at,
            "screen_hash": screen_hash,
            "pending_alert": dict(pending_alert) if pending_alert else None,
        }
        next_state[pane] = entry

        if not stall_reported and not entry["pending_alert"] and (now - last_change) >= stall_threshold:
            if stall_checked_at is None or (now - float(stall_checked_at)) >= recheck_seconds:
                need_screen.append(entry)

    return next_state, need_screen


def _max_elapsed_seconds(line: str) -> float:
    """Largest elapsed timer (seconds) inside parentheticals on a trailing line."""
    best = 0.0
    for paren in _PAREN_CONTENT_RE.finditer(line):
        inner = paren.group(1)
        if re.search(r"\b(?:5h|7d|resets?)\b", inner, re.I):
            continue
        for m in _ELAPSED_SECONDS_RE.finditer(inner):
            if m.group("s") is not None:
                sec = (
                    int(m.group("d") or 0) * 86400
                    + int(m.group("h") or 0) * 3600
                    + int(m.group("m") or 0) * 60
                    + float(m.group("s"))
                )
            elif m.group("h2") is not None:
                sec = int(m.group("h2")) * 3600 + int(m.group("m2") or 0) * 60
            else:
                sec = int(m.group("m3") or 0) * 60
            if sec > best:
                best = sec
    return best


def _clean_progress_line(raw: str) -> str:
    line = _ANSI_ESCAPE_RE.sub("", raw)
    line = _STATUS_FRAGMENT_RE.sub(" ", line)
    line = _HINT_FRAGMENT_RE.sub(" ", line)
    line = _ELAPSED_PAREN_RE.sub(" ", line)
    return line.strip(" \t•·/|─━═-_")


def _has_active_progress_marker(line: str) -> bool:
    for m in _PROGRESS_FRACTION_RE.finditer(line):
        done, total = int(m.group(1)), int(m.group(2))
        if total > 0 and done < total:
            return True
    for m in _PROGRESS_COUNT_RE.finditer(line):
        done, total = int(m.group(1)), int(m.group(2))
        if total > 0 and done < total:
            return True
    return bool(_ACTIVE_PROGRESS_RE.search(line))


def screen_progress_fingerprint(text: str) -> str:
    """Digest of `text` ignoring status bars, interrupt hints, spinner glyphs, and ticking timers."""
    clean = _ANSI_ESCAPE_RE.sub("", str(text or ""))
    normalized: list[str] = []
    for line in clean.splitlines():
        line = STATUS_BAR_CTX_PATTERN.sub("ctx", line)
        line = _CONTEXT_LEFT_RE.sub("context left", line)
        line = STATUS_BAR_COUNTDOWN_PATTERN.sub("", line)
        line = STATUS_BAR_RESET_PATTERN.sub("", line)
        line = _BRAILLE_SPIN_RE.sub("<SPIN>", line)
        line = _SPINNER_STAR_START_RE.sub(r"\1<SPIN>", line)
        line = _HINT_FRAGMENT_RE.sub("", line)
        line = _TIMER_DURATION_RE.sub("", line)
        line = _CLOCK_TIMER_RE.sub("", line)
        line = _ELAPSED_PAREN_RE.sub("", line)
        line = _EMPTY_PAREN_RE.sub("", line)
        line = re.sub(r"\s+", " ", line).strip(" \t•·/|")
        if line:
            normalized.append(line)
    return hashlib.sha256("\n".join(normalized).encode("utf-8")).hexdigest()


def screen_shows_progress(
    screen_text: str | None,
    *,
    stall_threshold: float = STALL_THRESHOLD_SECONDS,
) -> bool:
    """True when the trailing active screen region shows ongoing work (not hints, timers, or past output)."""
    text = _ANSI_ESCAPE_RE.sub("", str(screen_text or ""))
    if not text.strip():
        return False
    raw_lines = [line.strip() for line in text.splitlines() if line.strip()]
    for line in raw_lines[-5:]:
        if _max_elapsed_seconds(line) >= float(stall_threshold):
            return False
    cleaned_lines = [cleaned for line in raw_lines if (cleaned := _clean_progress_line(line))]
    if not cleaned_lines:
        return False
    for line in reversed(cleaned_lines[-10:]):
        if _COMPLETED_OR_IDLE_LINE_RE.search(line):
            return False
        if _has_active_progress_marker(line):
            return True
    return False


def confirm_working_stall(
    entry: Mapping[str, Any],
    screen_text: str | None,
    screen_hash: str | None,
    *,
    project_key: str,
    now: float,
    stall_threshold: float = STALL_THRESHOLD_SECONDS,
) -> tuple[dict[str, Any], dict[str, Any] | None]:
    """Decide after reading a worker's screen once whether it is truly stalled (Signal 2)."""
    updated = dict(entry)
    updated["stall_checked_at"] = now
    if screen_text is None:
        return updated, None

    effective_hash = screen_progress_fingerprint(screen_text) if screen_text else screen_hash
    agent_kind = str(updated.get("agent_kind") or "claude")
    stall_info = parse_stall_screen(agent_kind, screen_text, now)
    stall_kind = (stall_info or {}).get("kind")

    if stall_kind in _STALL_CONFIRM_KINDS:
        updated["stall_reported"] = True
        updated["screen_hash"] = effective_hash
        return updated, _build_stall_alert(updated, project_key=project_key, reason=stall_kind, now=now)

    prev_hash = updated.get("screen_hash")
    if stall_kind == "background":
        bg_sec = float((stall_info or {}).get("seconds") or 0.0)
        if bg_sec >= stall_threshold or (
            prev_hash is not None and effective_hash is not None and effective_hash == prev_hash
        ):
            updated["stall_reported"] = True
            updated["screen_hash"] = effective_hash
            return updated, _build_stall_alert(updated, project_key=project_key, reason="background", now=now)
        updated["last_change_at"] = now
        updated["stall_reported"] = False
        updated["screen_hash"] = effective_hash
        return updated, None

    if prev_hash is not None and effective_hash is not None and effective_hash != prev_hash:
        # Screen moved beyond ticking timers/hints since the last read: worker is making progress.
        updated["last_change_at"] = now
        updated["stall_reported"] = False
        updated["screen_hash"] = effective_hash
        return updated, None

    if prev_hash is None and screen_shows_progress(screen_text, stall_threshold=stall_threshold):
        updated["last_change_at"] = now
        updated["stall_reported"] = False
        updated["screen_hash"] = effective_hash
        return updated, None

    # No contradictory progress observed -> confirm stall once for this interval.
    updated["stall_reported"] = True
    updated["screen_hash"] = effective_hash
    return updated, _build_stall_alert(
        updated,
        project_key=project_key,
        reason=stall_kind or "no_progress",
        now=now,
    )


def _build_stall_alert(
    entry: Mapping[str, Any],
    *,
    project_key: str,
    reason: str,
    now: float,
) -> dict[str, Any]:
    name = str(entry.get("name") or entry.get("pane") or "")
    iss_num = entry.get("issue")
    since = float(entry.get("last_change_at") or now)
    minutes = max(1, int((now - since) // 60))
    issue_tag = f"（#{iss_num}）" if iss_num is not None else ""
    reason_words = {
        "quota": "额度已用完",
        "rate_limit": "接口限流 429",
        "repeat": "输出重复无进展",
        "shell": "已退回 shell 提示符",
        "background": "等待后台命令超时",
        "no_progress": "状态/轮次无变化且读屏未见推进",
    }.get(reason, reason)
    dedup_key = f"s2:stall:{project_key}:{name}:{int(since)}"
    return {
        "signal": SIGNAL_WORKER_STALL,
        "kind": "working_stalled",
        "target": name,
        "issue": iss_num,
        "dedup_key": dedup_key,
        "text": ensure_auto_prefix(
            f"工人 {name}{issue_tag} 处于 working 已持续 {minutes} 分钟未推进，读屏确认：{reason_words}。请检查。"
        ),
        "at": now,
    }


def last_wake_record(state: Mapping[str, Any]) -> dict[str, Any] | None:
    """Newest entry of `stage_times.wakes`, or None."""
    stage_times = state.get("stage_times")
    wakes = stage_times.get("wakes") if isinstance(stage_times, Mapping) else None
    if not isinstance(wakes, list) or not wakes or not isinstance(wakes[-1], Mapping):
        return None
    return dict(wakes[-1])


def relay_woken_at(state: Mapping[str, Any]) -> float | None:
    """Last wake timestamp of a relay whose step is `woken`."""
    if str(state.get("step") or "").strip() != "woken":
        return None
    last = last_wake_record(state)
    if last is None:
        return None
    return parse_timestamp(last.get("woken_at"))


def extract_wake_detail(log_text: str, reason: str) -> str:
    """Extract detail from a relay log's last `WAKE EMITTED: wake: <reason>` line."""
    marker = f"WAKE EMITTED: wake: {reason}"
    for line in reversed(str(log_text or "").splitlines()):
        if marker in line:
            return line.split(marker, 1)[1].strip()
    return ""


def parse_red_marker(name: str, raw_text: str | None) -> tuple[str, str, str] | None:
    """Parse a red marker (`main-red`, `deploy-red`, `*-ci-red`) into `(mark, summary, conclusion)`."""
    if raw_text is None:
        return None
    text = str(raw_text)
    try:
        data = json.loads(text)
    except ValueError:
        data = None
    if isinstance(data, dict):
        sha = str(data.get("last_sha") or data.get("sha") or "").strip()
        failure = first_line(data.get("failure") or data.get("conclusion") or data.get("reason"))
        branch = str(data.get("branch") or "").strip()
        url = str(data.get("url") or "").strip()
        summary = f"{sha[:9]} {failure}".strip()
        mark = sha or hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
        parts = [p for p in (branch, sha[:9] if sha else "", failure, url) if p]
        detail = " · ".join(parts) if parts else summary
        return mark, summary, detail
    head = first_line(text)
    mark = hashlib.sha256(text.encode("utf-8")).hexdigest()[:16]
    return mark, head, head


def red_wake_text(name: str, summary: str) -> str:
    """Format a red marker summary matching watch.py conventions."""
    if name.endswith(CI_RED_SUFFIX) and name != "main-ci-red":
        summary = f"{name[: -len(CI_RED_SUFFIX)]} 红 {summary}".strip()
    return f"wake: {name} {summary}".rstrip()


def evaluate_relay_and_red_events(
    relay_states: Mapping[int, Mapping[str, Any]],
    *,
    project_key: str,
    relay_logs: Mapping[int, str] | None = None,
    red_markers: Mapping[str, str] | None = None,
    held: AbstractSet[int] = frozenset(),
    prev_cursor: Mapping[str, Any] | None = None,
    now: float,
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    """Evaluate Signal 3 events (`woken`, `merged`, `main-red`/`deploy-red`/`*-ci-red`) with persisted cursors."""
    cursor = prev_cursor if isinstance(prev_cursor, Mapping) else {}
    baseline = not all(k in cursor for k in ("seen_wakes", "seen_merged", "seen_red"))
    prev_wakes = dict(cursor.get("seen_wakes") or {}) if isinstance(cursor.get("seen_wakes"), Mapping) else {}
    prev_merged = dict(cursor.get("seen_merged") or {}) if isinstance(cursor.get("seen_merged"), Mapping) else {}
    prev_red = dict(cursor.get("seen_red") or {}) if isinstance(cursor.get("seen_red"), Mapping) else {}
    prev_red_epochs = dict(cursor.get("red_epochs") or {}) if isinstance(cursor.get("red_epochs"), Mapping) else {}

    wakes: dict[str, Any] = dict(prev_wakes)
    merged: dict[str, Any] = dict(prev_merged)
    red: dict[str, Any] = {}
    red_epochs: dict[str, int] = {
        str(k): int(v)
        for k, v in prev_red_epochs.items()
        if isinstance(v, int) and not isinstance(v, bool) and v >= 0
    }
    logs = relay_logs or {}
    events: list[dict[str, Any]] = []

    for iss_num, st in sorted(relay_states.items()):
        key = str(iss_num)
        is_held = iss_num in held
        last = last_wake_record(st)
        woken_at = last.get("woken_at") if last else None
        if isinstance(woken_at, str) and woken_at:
            wakes[key] = woken_at
            if not baseline and prev_wakes.get(key) != woken_at and not is_held and not last.get("resumed_at"):
                reason = str(last.get("reason") or "")
                detail = extract_wake_detail(logs.get(iss_num, ""), reason)
                line = f"wake: #{iss_num} {reason} {detail}".rstrip()
                events.append({
                    "signal": SIGNAL_RELAY_EVENT,
                    "event_kind": "wake_event",
                    "target": f"relay-{iss_num}",
                    "issue": iss_num,
                    "dedup_key": f"s3:wake:{project_key}:{iss_num}:{woken_at}",
                    "line": line,
                    "reason": reason,
                    "detail": detail,
                    "text": ensure_auto_prefix(f"接力唤醒（#{iss_num}）：{line}"),
                    "at": now,
                })

        if str(st.get("step") or "").strip() == "merged":
            sha = str(st.get("merged_sha") or "").strip()
            mark = sha or "merged"
            merged[key] = mark
            if not baseline and prev_merged.get(key) != mark and not is_held:
                short_sha = sha[:9] if sha else ""
                line = f"merged: #{iss_num} {short_sha}".rstrip()
                events.append({
                    "signal": SIGNAL_RELAY_EVENT,
                    "event_kind": "merged_event",
                    "target": f"relay-{iss_num}",
                    "issue": iss_num,
                    "sha": sha,
                    "dedup_key": f"s3:merged:{project_key}:{iss_num}:{mark}",
                    "line": line,
                    "text": ensure_auto_prefix(f"接力已合入：{line}"),
                    "at": now,
                })

    for name in sorted(red_markers or ()):
        parsed = parse_red_marker(name, (red_markers or {}).get(name))
        if parsed is None:
            continue
        mark, summary, detail = parsed
        red[name] = mark
        if not baseline and prev_red.get(name) != mark:
            epoch = red_epochs.get(name, 0) + 1
            red_epochs[name] = epoch
            line = red_wake_text(name, summary)
            events.append({
                "signal": SIGNAL_RELAY_EVENT,
                "event_kind": "red_event",
                "target": name,
                "issue": None,
                "red_mark": mark,
                "red_epoch": epoch,
                "dedup_key": f"s3:red:{project_key}:{name}:{mark}:{epoch}",
                "line": line,
                "detail": detail,
                "text": ensure_auto_prefix(f"红标告警（{name}）：{detail or line}"),
                "at": now,
            })

    new_cursor = {"seen_wakes": wakes, "seen_merged": merged, "seen_red": red, "red_epochs": red_epochs}
    return events, new_cursor


def advance_merge_batch(
    pending_batch: Mapping[str, Any] | None,
    events: Sequence[Mapping[str, Any]],
    *,
    project_key: str,
    now: float,
    window_seconds: float = MERGE_BATCH_SECONDS,
) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    """Coalesce `merged_event` items over `window_seconds`; flush immediately on deadline or non-merge events."""
    batch_items = list((pending_batch or {}).get("items") or ())
    deadline = (pending_batch or {}).get("deadline")

    new_merges: list[dict[str, Any]] = []
    other_events: list[dict[str, Any]] = []
    for ev in events:
        if ev.get("event_kind") == "merged_event":
            new_merges.append(dict(ev))
        else:
            other_events.append(dict(ev))

    seen_keys = {item.get("dedup_key") for item in batch_items if item.get("dedup_key")}
    for m in new_merges:
        dk = m.get("dedup_key")
        if dk and dk in seen_keys:
            continue
        if dk:
            seen_keys.add(dk)
        batch_items.append(m)
        if deadline is None:
            deadline = now + max(0.0, float(window_seconds))

    if not batch_items:
        return None, other_events

    should_flush = bool(other_events) or window_seconds <= 0 or (deadline is not None and now >= float(deadline))
    if not should_flush:
        return {"items": batch_items, "deadline": float(deadline)}, []

    if len(batch_items) == 1:
        merged_msg = batch_items[0]
    else:
        lines = [str(item.get("line") or f"#{item.get('issue')}") for item in batch_items]
        keys = [str(item.get("dedup_key") or item.get("issue")) for item in batch_items]
        digest = hashlib.sha256("\0".join(sorted(keys)).encode("utf-8")).hexdigest()[:12]
        merged_msg = {
            "signal": SIGNAL_RELAY_EVENT,
            "event_kind": "merged_batch",
            "target": "relays",
            "issue": batch_items[-1].get("issue"),
            "issues": [item.get("issue") for item in batch_items if item.get("issue") is not None],
            "dedup_key": f"s3:merged-batch:{project_key}:{digest}",
            "lines": lines,
            "text": ensure_auto_prefix(f"接力批合入汇总（共 {len(batch_items)} 单）：" + "；".join(lines)),
            "at": now,
        }
    return None, [merged_msg, *other_events]


def extract_label_names(issue: Mapping[str, Any]) -> list[str]:
    """Extract sorted unique label names from a GitHub REST or conditional_get issue item."""
    raw = issue.get("label_names")
    if not isinstance(raw, (list, tuple)):
        raw = issue.get("labels") or ()
    seen: list[str] = []
    for entry in raw:
        name = entry.get("name") if isinstance(entry, Mapping) else entry
        if isinstance(name, str) and name.strip() and name.strip() not in seen:
            seen.append(name.strip())
    return sorted(seen)


def evaluate_github_changes(
    items: Sequence[Mapping[str, Any]],
    *,
    repo: str,
    project_key: str,
    prev_seen: Mapping[str, Any] | None,
    baseline: bool = False,
    title_fn=None,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]]]:
    """Evaluate Signal 4 (new open issues and newly added `ready-for-agent` labels) from GitHub items."""
    is_baseline = bool(baseline and prev_seen is None)
    seen_out: dict[str, dict[str, Any]] = {}
    if isinstance(prev_seen, Mapping):
        for k, v in prev_seen.items():
            if isinstance(v, Mapping) and isinstance(v.get("labels"), list):
                entry: dict[str, Any] = {
                    "labels": sorted(str(x) for x in v["labels"]),
                    "updated_at": v.get("updated_at"),
                }
                if "masked" in v:
                    entry["masked"] = bool(v["masked"])
                if isinstance(v.get("privacy_verdict"), str):
                    entry["privacy_verdict"] = v["privacy_verdict"]
                if isinstance(v.get("verdict_epoch"), int) and not isinstance(v.get("verdict_epoch"), bool):
                    entry["verdict_epoch"] = v["verdict_epoch"]
                seen_out[str(k)] = entry
            elif isinstance(v, str):
                seen_out[str(k)] = {"labels": [], "updated_at": v, "_legacy_str": True}

    alerts: list[dict[str, Any]] = []
    open_items = [
        item for item in (items or ())
        if isinstance(item, Mapping)
        and not item.get("is_pull")
        and not item.get("pull_request")
        and str(item.get("state") or "open").strip().lower() == "open"
        and isinstance(item.get("number"), int)
        and not isinstance(item.get("number"), bool)
    ]
    open_items.sort(key=lambda it: int(it["number"]))

    for iss in open_items:
        num = int(iss["number"])
        num_str = str(num)
        labels = extract_label_names(iss)
        updated_at = str(iss.get("updated_at") or iss.get("updatedAt") or "")
        prev = seen_out.get(num_str)
        raw_title = str(iss.get("title") or "").strip()

        if is_baseline:
            seen_out[num_str] = {"labels": labels, "updated_at": updated_at}
            continue

        def _resolve_title() -> tuple[str, str, bool, str]:
            if not callable(title_fn):
                return raw_title, "", False, "clean"
            res = title_fn(iss, labels)
            if isinstance(res, tuple):
                t = str(res[0])
                note = str(res[1] or "").strip() if len(res) > 1 else ""
                is_clean = bool(res[2]) if len(res) > 2 else (not bool(note) and t != "***")
                masked = (not is_clean) or bool(note)
                verdict = "clean" if not masked else (note or "masked")
                return t, note, masked, verdict
            return str(res), "", False, "clean"

        label_text = ",".join(labels)

        def _seen_record(masked_flag: bool, verdict_val: str, epoch_val: int) -> dict[str, Any]:
            return {
                "labels": labels,
                "updated_at": updated_at,
                "masked": masked_flag,
                "privacy_verdict": verdict_val,
                "verdict_epoch": epoch_val,
            }

        def _make_gh_alert(
            kind: str,
            dedup_key: str,
            shown_title: str,
            privacy_note: str,
            text: str,
            seen_entry: dict[str, Any],
        ) -> dict[str, Any]:
            note_part = f" {privacy_note}" if privacy_note else ""
            return {
                "signal": SIGNAL_GITHUB_ISSUE,
                "kind": kind,
                "issue": num,
                "repo": repo,
                "labels": labels,
                "dedup_key": dedup_key,
                "line": f"new: #{num} {shown_title} labels={label_text}{note_part}".strip(),
                "text": ensure_auto_prefix(text),
                "record_in_seen": True,
                "seen_entry": seen_entry,
            }

        if prev is None:
            shown_title, privacy_note, is_masked, verdict = _resolve_title()
            seen_entry = _seen_record(is_masked, verdict, 0)
            text_note = f"；{privacy_note}" if privacy_note else ""
            alerts.append(_make_gh_alert(
                "new_issue",
                f"s4:new:{repo}:{num}",
                shown_title,
                privacy_note,
                f"发现新议题 #{num}「{shown_title}」（标签：{label_text or '无'}{text_note}），请查看处理。",
                seen_entry,
            ))
            seen_out[num_str] = seen_entry
        elif not prev.get("_legacy_str"):
            prev_labels = set(prev.get("labels") or ())
            was_masked = bool(prev.get("masked"))
            prev_verdict = str(prev.get("privacy_verdict") or ("masked" if was_masked else "clean"))
            prev_epoch = int(prev.get("verdict_epoch") or 0)
            ready_added = READY_LABEL in labels and READY_LABEL not in prev_labels

            if ready_added:
                shown_title, privacy_note, is_masked, verdict = _resolve_title()
                verdict_epoch = prev_epoch + 1 if (was_masked and verdict != prev_verdict) else prev_epoch
                seen_entry = _seen_record(is_masked, verdict, verdict_epoch)
                text_note = f"（{privacy_note}）" if privacy_note else ""
                alerts.append(_make_gh_alert(
                    "label_ready",
                    f"s4:ready:{repo}:{num}:{updated_at or label_text}",
                    shown_title,
                    privacy_note,
                    f"议题 #{num}「{shown_title}」新增 {READY_LABEL} 标签{text_note}，请评估派单。",
                    seen_entry,
                ))
                seen_out[num_str] = seen_entry
            elif was_masked:
                shown_title, privacy_note, is_masked, verdict = _resolve_title()
                if verdict != prev_verdict:
                    verdict_epoch = prev_epoch + 1
                    seen_entry = _seen_record(is_masked, verdict, verdict_epoch)
                    text_note = f"；{privacy_note}" if privacy_note else ""
                    if not is_masked:
                        msg = f"议题 #{num} 标题隐私复核通过：「{shown_title}」（标签：{label_text or '无'}），请查看处理。"
                    else:
                        msg = f"议题 #{num}「{shown_title}」隐私扫描结论更新（标签：{label_text or '无'}{text_note}），请查看处理。"
                    alerts.append(_make_gh_alert(
                        "privacy_verdict_changed",
                        f"s4:privacy:{repo}:{num}:{verdict_epoch}:{verdict}",
                        shown_title,
                        privacy_note,
                        msg,
                        seen_entry,
                    ))
                    seen_out[num_str] = seen_entry
                else:
                    seen_out[num_str] = _seen_record(was_masked, prev_verdict, prev_epoch)
            else:
                seen_out[num_str] = _seen_record(False, prev_verdict, prev_epoch)
        else:
            seen_out[num_str] = {"labels": labels, "updated_at": updated_at}

    return alerts, seen_out


def evaluate_holds(
    holds: Mapping[str, Mapping[str, Any]],
    *,
    relay_states: Mapping[int, Mapping[str, Any]],
    issue_closed_fn,
    now: float,
) -> tuple[list[tuple[str, str, str]], frozenset[int], dict[str, Any] | None]:
    """Release holds whose `until_merged` issues landed or `until` passed (watch.py hold_pass)."""
    if not holds:
        return [], frozenset(), None

    def landed(issue: int) -> bool:
        if str((relay_states.get(issue) or {}).get("merged_sha") or "").strip():
            return True
        return bool(issue_closed_fn(issue))

    remaining: dict[str, Any] = {str(k): dict(v) for k, v in holds.items()}
    items: list[tuple[str, str, str]] = []
    held: set[int] = set()
    released = False

    for key in sorted(remaining, key=int):
        hold = remaining[key]
        number = int(key)
        reason = first_line(hold.get("reason")) or "没有原因"
        merged = [
            n for n in (hold.get("until_merged") or ())
            if isinstance(n, int) and not isinstance(n, bool)
        ]
        until = parse_timestamp(hold.get("until"))
        if (merged and all(landed(n) for n in merged)) or (until is not None and now >= until):
            items.append((f"relay-{number}", "hold_released", f"挂起条件已满足（{reason}），可重启"))
            del remaining[key]
            released = True
        else:
            held.add(number)

    return items, frozenset(held), (remaining if released else None)


def recent_restarts(entries: Any, now: float) -> list[dict[str, Any]]:
    """Automatic restarts within AUTO_RESTART_WINDOW_SECONDS."""
    if not isinstance(entries, list):
        return []
    kept: list[dict[str, Any]] = []
    for entry in entries:
        if not isinstance(entry, Mapping):
            continue
        at = parse_timestamp(entry.get("at"))
        if at is not None and (now - at) <= AUTO_RESTART_WINDOW_SECONDS:
            kept.append(dict(entry))
    return kept


def plan_dead_relays(
    relay_states: Mapping[int, Mapping[str, Any]],
    *,
    alive_fn,
    issue_state_fn,
    log_tail_fn,
    prev_state: Mapping[str, Any] | None,
    held: AbstractSet[int],
    now: float,
    min_confirm_seconds: float = DEAD_RELAY_CONFIRM_SECONDS,
) -> tuple[list[tuple[str, str, str]], list[int], dict[str, Any]]:
    """Plan relay auto-restarts or stuck alerts after two stopped sightings spaced >= `min_confirm_seconds`."""
    prev = prev_state if isinstance(prev_state, Mapping) else {}
    now_iso = format_utc_z(now)
    prev_dead = prev.get("dead_seen") if isinstance(prev.get("dead_seen"), Mapping) else {}
    closed = dict(prev.get("closed_issues") or {}) if isinstance(prev.get("closed_issues"), Mapping) else {}
    prev_history = prev.get("auto_restarts") if isinstance(prev.get("auto_restarts"), Mapping) else {}
    history: dict[str, list[dict[str, Any]]] = {}
    for key, entries in prev_history.items():
        kept = recent_restarts(entries, now)
        if kept:
            history[str(key)] = kept

    dead_seen: dict[str, str] = {}
    stuck: list[tuple[str, str, str]] = []
    to_restart: list[int] = []

    for iss_num, st in sorted(relay_states.items()):
        step = str(st.get("step") or "").strip()
        if step in ("merged", "woken") or iss_num in held:
            continue
        state_pid = st.get("pid") if isinstance(st.get("pid"), int) and not isinstance(st.get("pid"), bool) else None
        if alive_fn(iss_num, state_pid):
            continue
        key = str(iss_num)
        if key in closed:
            continue

        first_seen = prev_dead.get(key)
        if not isinstance(first_seen, str) or not first_seen:
            dead_seen[key] = now_iso
            continue
        first_ts = parse_timestamp(first_seen)
        if first_ts is None:
            dead_seen[key] = now_iso
            continue
        dead_seen[key] = first_seen
        if (now - first_ts) < float(min_confirm_seconds):
            continue

        gh_state = issue_state_fn(iss_num)
        if gh_state is None:
            continue
        if gh_state == "closed":
            closed[key] = now_iso
            dead_seen.pop(key, None)
            continue

        recent = history.get(key, [])
        if len(recent) >= AUTO_RESTART_LIMIT:
            tail = log_tail_fn(iss_num)
            last_res = str(recent[-1].get("result") or "")
            stuck.append((
                f"relay-{iss_num}",
                "relay_stopped",
                f"relay 已停，自动重启 {len(recent)} 次仍停（最后一次：{last_res}；relay-{iss_num}.log 末行：{tail}）",
            ))
            continue
        to_restart.append(iss_num)

    return stuck, to_restart, {
        "dead_seen": dead_seen,
        "closed_issues": closed,
        "auto_restarts": history,
    }


def apply_restart_result(
    relay_state_out: dict[str, Any],
    iss_num: int,
    *,
    code: int,
    result: str,
    log_tail: str,
    now: float,
) -> tuple[str, str, str] | None:
    """Record a `relay-restart` outcome and return a stuck alert tuple if restart failed."""
    key = str(iss_num)
    now_iso = format_utc_z(now)
    history = relay_state_out.setdefault("auto_restarts", {})
    dead_seen = relay_state_out.setdefault("dead_seen", {})
    attempts = [*history.get(key, ()), {"at": now_iso, "result": result}]
    history[key] = attempts
    dead_seen.pop(key, None)
    if code != 0 or str(result).startswith("failed:"):
        msg = (
            f"relay 已停，自动重启 {len(attempts)} 次仍停"
            f"（最后一次：{result}；relay-{iss_num}.log 末行：{log_tail}）"
        )
        return (f"relay-{iss_num}", "relay_stopped", msg)
    return None


def _comment_first_line(comment: Mapping[str, Any]) -> str:
    body = comment.get("body")
    if not isinstance(body, str):
        return ""
    lines = body.strip().splitlines()
    return lines[0].strip() if lines else ""


def comment_key(comment: Mapping[str, Any]) -> str:
    cid = comment.get("id")
    if cid:
        return str(cid)
    body = comment.get("body")
    return "body:" + (body.strip() if isinstance(body, str) else "")


def conclusion_is_qualified(body: str) -> bool:
    lines = str(body or "").strip().splitlines()
    if not lines:
        return False
    first = lines[0].strip()
    if first.startswith("BLOCKED"):
        return True
    parts = first.split()
    return len(parts) >= 2 and parts[0] == "DONE" and RE_COMMIT_SHA.fullmatch(parts[1]) is not None


def _sha_matches(sha: str | None, head: str) -> bool | None:
    if sha is None:
        return None
    if sha == head:
        return True
    if 7 <= len(sha) < 40 and head.startswith(sha):
        return True
    return False


def _to_comment_dt(value: Any, comment_time_fn=None) -> datetime | None:
    if comment_time_fn is not None:
        res = comment_time_fn(value)
        if isinstance(res, datetime):
            return res
    if isinstance(value, datetime):
        return value if value.tzinfo else value.replace(tzinfo=timezone.utc)
    ts = parse_timestamp(value)
    if ts is None:
        return None
    return datetime.fromtimestamp(ts, tz=timezone.utc)


def conclusion_inputs(
    state: Mapping[str, Any],
    issue_comments: Sequence[Mapping[str, Any]],
    pr_comments: Sequence[Mapping[str, Any]],
    *,
    comment_time_fn=None,
) -> dict[str, Any]:
    """Pure equivalent of relay.conclusion_inputs for unhandled-wake inspection."""
    del pr_comments
    wake_ids = {
        str(i) for ids in (state.get("wake_comment_ids") or {}).values() for i in (ids or ())
    }
    wake_bodies = {
        b for bodies in (state.get("wake_comment_bodies") or {}).values() for b in (bodies or ())
    }
    wake_times = [
        t
        for t in (_to_comment_dt(v, comment_time_fn) for v in (state.get("wake_comment_at") or {}).values())
        if t is not None
    ]
    last_wake_comment = max(wake_times) if wake_times else None

    failure_times: list[datetime] = []
    for wake in (state.get("stage_times") or {}).get("wakes") or ():
        if isinstance(wake, Mapping) and wake.get("reason") == "checks-failed":
            woken = _to_comment_dt(wake.get("woken_at"), comment_time_fn)
            if woken is not None:
                failure_times.append(woken + CONCLUSION_CLOCK_SKEW)

    handled: set[str] = set()
    for c in issue_comments:
        if not _comment_first_line(c).startswith("BLOCKED"):
            continue
        cid = c.get("id")
        body = c.get("body", "").strip() if isinstance(c.get("body"), str) else ""
        created = _to_comment_dt(c.get("createdAt"), comment_time_fn)
        if (
            (cid and str(cid) in wake_ids)
            or (not cid and body and body in wake_bodies)
            or (created is not None and last_wake_comment is not None and created <= last_wake_comment)
        ):
            handled.add(comment_key(c))
        elif created is not None:
            failure_times.append(created)
    return {"failure_times": failure_times, "handled_ids": handled}


def conclusion_order(
    issue_comments: Sequence[Mapping[str, Any]],
    pr_comments: Sequence[Mapping[str, Any]],
    head: str,
    failure_times: Any,
    handled_ids: Any = (),
    branch_updates: Any = (),
    *,
    comment_time_fn=None,
) -> dict[str, Any]:
    """Pure equivalent of relay.conclusion_order for unhandled-wake inspection."""
    handled = set(handled_ids or ())
    chain_heads = [head]
    for _ in range(len(branch_updates or ())):
        grew = False
        for update in branch_updates or ():
            if not isinstance(update, Mapping):
                continue
            src, dst = str(update.get("from") or ""), str(update.get("to") or "")
            if (
                src
                and dst
                and any(_sha_matches(dst, known) is True for known in chain_heads)
                and not any(_sha_matches(src, known) is True for known in chain_heads)
            ):
                chain_heads.append(src)
                grew = True
        if not grew:
            break

    fails = [t for t in (failure_times or ()) if isinstance(t, datetime)]
    for c in pr_comments:
        if _comment_first_line(c).startswith("REVIEW FAIL"):
            created = _to_comment_dt(c.get("createdAt"), comment_time_fn)
            if created is not None:
                fails.append(created)
    latest_fail = max(fails) if fails else None

    latest_done: tuple[int, Mapping[str, Any]] | None = None
    for index, c in enumerate(issue_comments):
        parts = _comment_first_line(c).split()
        if len(parts) < 2 or parts[0] != "DONE" or not conclusion_is_qualified(" ".join(parts[:2])):
            continue
        if not any(_sha_matches(parts[1], known) is True for known in chain_heads):
            continue
        if latest_fail is not None:
            created = _to_comment_dt(c.get("createdAt"), comment_time_fn)
            if created is not None and created <= latest_fail:
                continue
        latest_done = (index, c)

    latest_blocked: Mapping[str, Any] | None = None
    for index, c in enumerate(issue_comments):
        if not _comment_first_line(c).startswith("BLOCKED") or comment_key(c) in handled:
            continue
        if latest_done is not None:
            done_index, done = latest_done
            done_time = _to_comment_dt(done.get("createdAt"), comment_time_fn)
            blocked_time = _to_comment_dt(c.get("createdAt"), comment_time_fn)
            if done_time is not None and blocked_time is not None and done_time != blocked_time:
                if blocked_time < done_time:
                    continue
            elif index < done_index:
                continue
        latest_blocked = c

    if latest_blocked is not None:
        blocked_time = _to_comment_dt(latest_blocked.get("createdAt"), comment_time_fn)
        later_fail = latest_fail is not None and blocked_time is not None and latest_fail > blocked_time
        kind = "review_fail" if later_fail else "blocked"
    elif latest_done is not None:
        kind = "done"
    elif latest_fail is not None:
        kind = "review_fail"
    else:
        kind = "none"
    return {
        "latest_done": latest_done[1] if latest_done else None,
        "latest_blocked": latest_blocked,
        "latest_fail": latest_fail,
        "last_kind": kind,
    }


def judge_wake(
    state: Mapping[str, Any],
    comments: Sequence[Mapping[str, Any]],
    pr_comments: Sequence[Mapping[str, Any]],
    head: str,
    pr: int | None,
    woken_at: float,
    *,
    conclusion_order_fn,
    conclusion_inputs_fn,
    comment_time_fn,
) -> dict[str, Any]:
    """Summarize issue/PR status after a relay wake without owning GitHub calls."""
    lead = False
    blocked = ""
    for comment in comments:
        line = first_line(comment.get("body"))
        if line.startswith("BLOCKED"):
            blocked = line
        created = comment_time_fn(comment.get("createdAt"))
        created_ts = created.timestamp() if isinstance(created, datetime) else parse_timestamp(created)
        if created_ts is not None and created_ts > woken_at and line and not line.startswith(WORKER_LINE_PREFIXES):
            lead = True
    fail = ""
    for comment in pr_comments:
        line = first_line(comment.get("body"))
        if line.startswith("REVIEW FAIL"):
            fail = line
    inputs = conclusion_inputs_fn(state, comments, pr_comments)
    order = conclusion_order_fn(
        comments, pr_comments, head, inputs["failure_times"], inputs["handled_ids"]
    )
    done = order["latest_done"]
    done_sha = first_line(done.get("body")).split()[1][:8] if done else ""
    return {
        "lead": lead,
        "last_kind": order["last_kind"],
        "done_sha": done_sha,
        "pr": pr,
        "blocked": blocked[:SENTENCE_CHARS],
        "fail": fail[:SENTENCE_CHARS],
    }


def wake_sentence(reason: str, facts: Mapping[str, Any], detail: str) -> str:
    """Format the category sentence for an unhandled wake (watch.py wake_sentence)."""
    if facts.get("last_kind") == "done" and facts.get("done_sha"):
        return f"可重启：最后一条是 DONE {facts['done_sha']}（= PR #{facts.get('pr')} 头）"
    if reason == "blocked" and facts.get("blocked"):
        return f"BLOCKED 未答：{facts['blocked']}"
    if reason == "review-failed" and facts.get("fail"):
        return f"REVIEW FAIL 未修：{facts['fail']}"
    return f"{reason} 未处理：{detail[:SENTENCE_CHARS] or '日志里没有叫醒详情'}"


def evaluate_unhandled_wakes(
    relay_states: Mapping[int, Mapping[str, Any]],
    *,
    held: AbstractSet[int],
    working_issues: AbstractSet[int],
    facts_fn,
    detail_fn,
    now: float,
    threshold_seconds: float = UNHANDLED_WAKE_SECONDS,
) -> list[dict[str, Any]]:
    """Evaluate 10-minute unhandled relay wakes (watch.py unhandled_wake_candidates)."""
    out: list[dict[str, Any]] = []
    for iss_num in sorted(relay_states):
        st = relay_states[iss_num]
        if str(st.get("step") or "").strip() == "merged" or iss_num in held:
            continue
        last_wake = last_wake_record(st)
        if not last_wake or last_wake.get("resumed_at"):
            continue
        reason = str(last_wake.get("reason") or "")
        if reason == "awaiting-approval":
            continue
        woken_at_raw = last_wake.get("woken_at")
        woken_at = parse_timestamp(woken_at_raw)
        if woken_at is None:
            continue
        elapsed = now - woken_at
        if elapsed < threshold_seconds or iss_num in working_issues:
            continue
        facts = facts_fn(iss_num, st, woken_at)
        if facts is not None and facts.get("lead"):
            continue
        if facts is None:
            message = f"叫醒 {int(elapsed // 60)} 分钟没人处理"
        else:
            detail = detail_fn(iss_num, reason)
            message = wake_sentence(reason, facts, detail)
        out.append({
            "target": f"relay-{iss_num}",
            "kind": "unhandled_wake",
            "issue": iss_num,
            "woken_at": str(woken_at_raw),
            "message": message,
        })
    return out


def evaluate_unsure_pile(summary: Mapping[str, Any] | None) -> list[tuple[str, str, str]]:
    """Report unsure-summary.json when count > UNSURE_PILE_THRESHOLD (watch.py unsure_pile_pass)."""
    if not isinstance(summary, Mapping):
        return []
    count = summary.get("count")
    dirs = summary.get("dirs")
    if isinstance(count, bool) or not isinstance(count, int) or count <= UNSURE_PILE_THRESHOLD:
        return []
    if not isinstance(dirs, list):
        return []
    names = sorted(str(name) for name in dirs)
    digest = hashlib.sha256("\0".join(names).encode("utf-8")).hexdigest()[:12]
    line = first_line(summary.get("line")) or f"unsure-summary: 已关单 {count} 个"
    return [(f"unsure-pile:{digest}", "unsure_pile", line)]


def parse_memory_pressure(text: str) -> float | None:
    """Free memory percentage from macOS `memory_pressure -Q` output."""
    match = re.search(r"System-wide memory free percentage:\s*([0-9.]+)%", text or "")
    return float(match.group(1)) if match else None


def parse_meminfo(text: str) -> float | None:
    """MemAvailable as a percentage of MemTotal from Linux `/proc/meminfo`."""
    values: dict[str, int] = {}
    for line in str(text or "").splitlines():
        key, _, rest = line.partition(":")
        fields = rest.split()
        if key in ("MemTotal", "MemAvailable") and fields and fields[0].isdigit():
            values[key] = int(fields[0])
    total = values.get("MemTotal")
    available = values.get("MemAvailable")
    if not total or available is None:
        return None
    return round(available / total * 100, 1)


def format_load_alert_message(
    load: tuple[float, float] | None,
    free_pct: float | None,
    queue: tuple[int, float] | None,
    top: Sequence[str] | None,
) -> str:
    """Format machine overload alert text (watch.py load_alert_message)."""
    def _num(value: float | None) -> str:
        return "读不到" if value is None else f"{value:.1f}"

    one, five = load if load is not None else (None, None)
    queue_part = f"检查队列在跑 {queue[0]} 个、估计 {queue[1]:g} 核" if queue is not None else "检查队列读不到"
    top_part = "、".join(top) if top else "读不到"
    parts = [
        f"5 分钟平均负载 {_num(five)}，1 分钟 {_num(one)}",
        f"空闲内存 {'读不到' if free_pct is None else f'{free_pct:g}%'}",
        queue_part,
        f"最占 CPU：{top_part}",
    ]
    return "本机负载过高：" + "；".join(parts) + "。"


def evaluate_load_alert(
    prev_state: Mapping[str, Any] | None,
    *,
    load: tuple[float, float] | None,
    free_pct: float | None,
    queue_info_fn,
    top_procs_fn,
    coord_dir: str,
    now: float,
) -> tuple[list[tuple[str, str, str]], dict[str, Any], bool]:
    """Evaluate machine overload with 60-minute episode suppression (watch.py load_alert_pass)."""
    state = dict(prev_state) if isinstance(prev_state, Mapping) else {}
    before = json.dumps(state, sort_keys=True)
    over = (
        (load is not None and load[1] > LOAD_LIMIT)
        or (free_pct is not None and free_pct < FREE_MEMORY_FLOOR_PCT)
    )
    items: list[tuple[str, str, str]] = []
    if not over:
        if state.get("active"):
            state["active"] = False
            state["reported"] = False
    else:
        if not state.get("active"):
            state["active"] = True
            state["reported"] = False
        reports = [dict(entry) for entry in (state.get("reports") or ()) if isinstance(entry, Mapping)]
        last_at = parse_timestamp(reports[-1].get("at")) if reports else None
        gap_passed = last_at is None or (now - last_at) >= LOAD_ALERT_GAP_SECONDS
        if not state.get("reported") and gap_passed:
            message = format_load_alert_message(load, free_pct, queue_info_fn(), top_procs_fn())
            items.append(("machine-load", "machine-load", message))
            state["reported"] = True
            reports.append({
                "at": format_utc_z(now),
                "load1": None if load is None else round(load[0], 2),
                "load5": None if load is None else round(load[1], 2),
                "free_pct": free_pct,
                "coord_dir": coord_dir,
            })
            state["reports"] = reports[-LOAD_ALERT_KEEP:]
    changed = json.dumps(state, sort_keys=True) != before
    return items, state, changed


def evaluate_background_sync(
    *,
    full_gate_data: Mapping[str, Any] | None,
    verified_data: Mapping[str, Any] | None,
    origin_main: str | None,
    origin_main_ts: float | None,
    commit_in_repo_fn,
    is_ancestor_fn,
    now: float,
) -> list[tuple[str, str, str]]:
    """Pure rules for watch.py `background_pass`: `full-gate:`, `background-stall:`, `timed-check:`."""
    if not origin_main or not COMMIT_PATTERN.fullmatch(origin_main):
        return []

    items: list[tuple[str, str, str]] = []
    full = full_gate_data if isinstance(full_gate_data, Mapping) else {}
    records = [rec for rec in (full.get("current"), full.get("previous")) if isinstance(rec, Mapping)]
    seen: set[tuple[str, str]] = set()
    for rec in records:
        sha = str(rec.get("commit") or "")
        state = str(rec.get("state") or "")
        if state in ("", "running") or not COMMIT_PATTERN.fullmatch(sha):
            continue
        if not commit_in_repo_fn(sha):
            continue
        layers_raw = rec.get("layers")
        layers = [layer for layer in layers_raw if isinstance(layer, Mapping)] if isinstance(layers_raw, list) else []
        layer_failed = any(str(layer.get("result") or "") in FULL_GATE_FAILED_RESULTS for layer in layers)
        if state == "interrupted" or (state == "failed" and not layers):
            kind, label = "not_started", "后台全量没跑起来"
        elif state in FULL_GATE_FAILED_RESULTS or layer_failed:
            kind, label = "failed", "后台全量失败"
        else:
            continue
        if (sha, kind) in seen:
            continue
        seen.add((sha, kind))
        reason = first_line(rec.get("reason")) or "没有原因"
        log_path = str(rec.get("log") or "") or "未记录"
        items.append((
            f"full-gate:{sha}",
            kind,
            f"{label}：提交 {sha[:8]}，{reason}（日志 {log_path}）",
        ))

    finished = next((rec for rec in records if str(rec.get("state") or "") in FULL_GATE_FINISHED), None)
    covered = any(
        str(rec.get("commit") or "") == origin_main
        and str(rec.get("state") or "") in (FULL_GATE_FINISHED | {"running"})
        for rec in records
    )
    if finished is not None and not covered:
        finished_sha = str(finished.get("commit") or "")
        if (
            COMMIT_PATTERN.fullmatch(finished_sha)
            and commit_in_repo_fn(finished_sha)
            and not is_ancestor_fn(origin_main, finished_sha)
            and origin_main_ts is not None
        ):
            age = now - float(origin_main_ts)
            if age > BACKGROUND_STALL_SECONDS:
                items.append((
                    f"background-stall:{origin_main}",
                    "stalled",
                    f"后台同步停住：全量停在 {finished_sha[:8]}，main 最新提交 {origin_main[:8]} "
                    f"已 {age / 3600:.1f} 小时没有全量检查（看 python3 tools/sync_sources.py --status 和日志）",
                ))

    verified = verified_data if isinstance(verified_data, Mapping) else {}
    verified_sha = str(verified.get("commit") or "")
    verified_failed = str(verified.get("result") or "") == "failed" or verified.get("timed_out") is True
    if (
        verified_failed
        and COMMIT_PATTERN.fullmatch(verified_sha)
        and commit_in_repo_fn(verified_sha)
        and is_ancestor_fn(verified_sha, origin_main)
    ):
        tail = last_line(str(verified.get("output_tail") or "")) or "没有输出"
        items.append((
            f"timed-check:{verified_sha}",
            "timed_check_failed",
            f"后台定时检查失败，同步停住：提交 {verified_sha[:8]}，{tail}"
            "（看 python3 tools/sync_sources.py --status）",
        ))
    return items


def evaluate_project_gates(
    sources: Mapping[str, Any] | None,
    *,
    matches_checkout_fn,
    commit_in_repo_fn,
) -> list[tuple[str, str, str]]:
    """Pure rules for watch.py `project_gate_pass`: `project-gate:`."""
    if not isinstance(sources, Mapping):
        return []
    items: list[tuple[str, str, str]] = []
    seen: set[str] = set()
    for entry in sources.values():
        if not isinstance(entry, Mapping):
            continue
        local = entry.get("local")
        if not isinstance(local, str) or not local or not matches_checkout_fn(local):
            continue
        failed = entry.get("failed")
        if not isinstance(failed, Mapping):
            continue
        sha = str(failed.get("commit") or "")
        if not COMMIT_PATTERN.fullmatch(sha) or sha in seen or not commit_in_repo_fn(sha):
            continue
        seen.add(sha)
        reason = first_line(failed.get("reason")) or "没有原因"
        log_path = str(failed.get("log") or "") or "未记录"
        delivered = str(entry.get("delivered_commit") or "")
        if COMMIT_PATTERN.fullmatch(delivered):
            tail = f"没有送出，仍是 {delivered[:8]}（日志 {log_path}）"
        else:
            tail = f"没有送出（日志 {log_path}），这台机器还没送过新来源的版本"
        items.append((
            f"project-gate:{sha}",
            "smoke_failed",
            f"领队技能上机冒烟没过：提交 {sha[:8]}，{reason}，{tail}",
        ))
    return items


def evaluate_idle_blocked_workers(
    prev_state: Mapping[str, Any] | None,
    agents: Sequence[Mapping[str, Any]],
    *,
    prefix: str,
    project_key: str,
    relay_states: Mapping[int, Mapping[str, Any]],
    held: AbstractSet[int],
    alive_fn,
    read_screen_fn,
    screen_hash_fn,
    now: float,
    threshold_seconds: float = NO_RELAY_STALL_SECONDS,
) -> tuple[list[dict[str, Any]], dict[str, dict[str, Any]], dict[str, str]]:
    """Detect idle/done/blocked workers unchanged >= 10m without a living relay (watch.py scan_once)."""
    prev = prev_state if isinstance(prev_state, Mapping) else {}
    prev_workers = prev.get("workers") if isinstance(prev.get("workers"), Mapping) else {}
    prev_reported = prev.get("reported") if isinstance(prev.get("reported"), Mapping) else {}

    now_iso = format_utc_z(now)
    new_workers: dict[str, dict[str, Any]] = {}
    retained_reported: dict[str, str] = {}
    candidates: list[dict[str, Any]] = []

    workers: list[tuple[str, Mapping[str, Any], dict[str, Any]]] = []
    for ag in agents:
        if not isinstance(ag, Mapping):
            continue
        name = str(ag.get("name") or ag.get("label") or "").strip()
        labels = ag.get("labels") if isinstance(ag.get("labels"), Mapping) else {}
        role_info = classify_terminal_role(name, prefix, labels)
        if role_info is None or role_info["kind"] != "worker":
            continue
        workers.append((name, ag, role_info))
    workers.sort(key=lambda item: item[0])

    for name, ag, role_info in workers:
        pane_id = str(ag.get("pane_id") or ag.get("ref") or "").strip()
        status = str(ag.get("agent_status") or ag.get("status") or "").strip().lower()
        turn = ag.get("turn") if ag.get("turn") is not None else ag.get("completion_seq")

        if status not in ("idle", "done", "blocked"):
            new_workers[name] = {
                "status": status,
                "turn": turn,
                "last_changed_at": now_iso,
                "screen_hash": None,
            }
            continue

        iss_num = role_info.get("issue")
        woken_at = None
        if iss_num is not None and iss_num in relay_states:
            woken_at = relay_woken_at(relay_states[iss_num])

        prev_w = prev_workers.get(name)
        worker_unseen = name not in prev_workers
        if (
            isinstance(prev_w, Mapping)
            and prev_w.get("status") in ("idle", "done", "blocked")
            and prev_w.get("turn") == turn
            and prev_w.get("last_changed_at")
        ):
            last_changed_at = str(prev_w["last_changed_at"])
            prev_hash = prev_w.get("screen_hash")
        else:
            if worker_unseen and woken_at is not None and status in ("idle", "done"):
                last_changed_at = format_utc_z(woken_at)
            else:
                last_changed_at = now_iso
            prev_hash = None

        lc_ts = parse_timestamp(last_changed_at)
        if lc_ts is None:
            lc_ts = now
            last_changed_at = now_iso
        due = (now - lc_ts) >= float(threshold_seconds)

        content_hash = prev_hash
        if (prev_hash is None or due) and pane_id and callable(read_screen_fn):
            screen_text = read_screen_fn(pane_id)
            if screen_text is not None:
                new_hash = screen_hash_fn(screen_text)
                if prev_hash is not None and new_hash != prev_hash:
                    last_changed_at = now_iso
                    lc_ts = now
                content_hash = new_hash

        new_workers[name] = {
            "status": status,
            "turn": turn,
            "last_changed_at": last_changed_at,
            "screen_hash": content_hash,
        }

        if iss_num in held:
            continue
        unchanged_sec = now - lc_ts
        if unchanged_sec < float(threshold_seconds):
            continue

        has_living_relay = False
        relay_known = iss_num is not None and iss_num in relay_states
        if relay_known:
            relay_state = relay_states[iss_num]
            relay_step = str(relay_state.get("step") or "").strip()
            state_pid = (
                relay_state.get("pid")
                if isinstance(relay_state.get("pid"), int) and not isinstance(relay_state.get("pid"), bool)
                else None
            )
            if relay_step != "merged" and alive_fn(iss_num, state_pid):
                has_living_relay = True

        quiet_since_wake = False
        if status != "blocked" and woken_at is not None:
            quiet_since_wake = True if worker_unseen else (lc_ts <= woken_at)

        if not quiet_since_wake and not has_living_relay and (status == "blocked" or relay_known):
            n_min = int(unchanged_sec // 60)
            if status == "blocked":
                kind = "blocked_no_relay"
                message = f"卡在确认框 {n_min} 分钟，没有 relay 管"
            else:
                kind = "idle_no_relay"
                message = f"空闲 {n_min} 分钟，没有 relay 管"
            rep_key = f"{name}::{kind}"
            if rep_key in prev_reported:
                retained_reported[rep_key] = str(prev_reported[rep_key])
            else:
                candidates.append({
                    "target": name,
                    "kind": kind,
                    "issue": iss_num,
                    "message": message,
                    "since": lc_ts,
                    "report_key": rep_key,
                    "dedup_key": f"guard:{project_key}:{name}:{kind}:{int(lc_ts)}",
                })

    return candidates, new_workers, retained_reported


def evaluate_outage_gap(
    prev_heartbeat: float | None,
    now: float,
    *,
    threshold_seconds: float = OUTAGE_GAP_SECONDS,
) -> tuple[bool, float | None]:
    """Return `(is_outage, gap_seconds)` for systemd downtime > `threshold_seconds`."""
    if prev_heartbeat is None:
        return False, None
    gap = float(now) - float(prev_heartbeat)
    if gap > float(threshold_seconds):
        return True, gap
    return False, gap


def format_guard_wake_text(target: str, kind: str, message: str) -> str:
    """Format a guard alert item into a lead-wake prompt."""
    if target.startswith(("full-gate:", "background-stall:", "timed-check:", "project-gate:")):
        return ensure_auto_prefix(f"{target} {message}")
    if kind == "unsure_pile":
        return ensure_auto_prefix(f"清理积压提醒（{target}）：{message}")
    if kind == "hold_released":
        return ensure_auto_prefix(f"{target} {message}")
    if kind == "machine-load":
        return ensure_auto_prefix(message)
    return ensure_auto_prefix(f"{target} {message}")


def format_outage_push_message(gap_seconds: float, caught_up_count: int) -> tuple[str, str]:
    """Format privacy-safe title and body for >5min downtime catch-up phone push."""
    minutes = max(1, int(gap_seconds // 60))
    title = "看板重启补齐提醒"
    body = f"停机 {minutes} 分钟后已恢复，补抓并唤醒 {caught_up_count} 条变更"
    return title, body
