"""Layer-1 zero-cost lead drift metrics and threshold rules (#249).

Pure standard library, tier-2 domain module: no disk I/O, no subprocesses,
no wall-clock calls (callers always pass ``now``).
"""

from __future__ import annotations

import math
from collections.abc import Iterable, Mapping, Sequence
from datetime import datetime, timezone
from typing import Any

LEVEL_NORMAL = "normal"
LEVEL_AMBER = "amber"
LEVEL_RED = "red"
LEVEL_RANK = {LEVEL_NORMAL: 0, LEVEL_AMBER: 1, LEVEL_RED: 2}

AUTO_WAKE_IDLE_SECONDS = 20 * 60
DEFAULT_RECHECK_WINDOW_SECONDS = 10 * 60
CONSECUTIVE_FAIL_LIMIT = 3
EXPANSION_RATIO_THRESHOLD = 0.5
FIRST_ROUND_FAIL_RATE_THRESHOLD = 0.5
DEFAULT_MIN_FIRST_ROUND_SAMPLES = 2
DEFAULT_RECENT_WINDOW_SECONDS = 7 * 24 * 3600
STALE_PR_SECONDS = 90 * 60

ENDED_REQUEST_STATES = frozenset({"done", "declined", "handed_off"})

REASON_WAKE_UNRESPONSIVE = "wake_unresponsive"
REASON_CONSECUTIVE_FAIL = "consecutive_review_fail"
REASON_ISSUE_EXPANSION = "issue_expansion"
REASON_FIRST_ROUND_FAIL_RATE = "first_round_fail_rate"
REASON_STALE_PR = "stale_pr"
REASON_DIRECTION_DRIFT = "direction_drift"


def parse_timestamp(value: Any) -> float | None:
    """Parse an epoch number, datetime, or ISO 8601 string into UTC epoch seconds."""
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
    """Format UTC epoch seconds as ``YYYY-MM-DDTHH:MM:SSZ``."""
    return datetime.fromtimestamp(float(ts), timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _require_now(now: Any) -> float:
    ts = parse_timestamp(now)
    if ts is None:
        raise ValueError(f"invalid now timestamp: {now!r}")
    return ts


def evaluate_wait_wake(
    *,
    now: Any,
    waiting_blocked: bool | None = None,
    waiting_since: Any = None,
    last_response_at: Any = None,
    wake_sent_at: Any = None,
    wake_threshold_seconds: float = AUTO_WAKE_IDLE_SECONDS,
    recheck_window_seconds: float = DEFAULT_RECHECK_WINDOW_SECONDS,
) -> dict[str, Any]:
    """Compute auto-wake eligibility and post-wake red escalation for waiting blocks."""
    now_ts = _require_now(now)
    waiting_ts = parse_timestamp(waiting_since)
    last_resp_ts = parse_timestamp(last_response_at)
    wake_ts = parse_timestamp(wake_sent_at)

    if waiting_blocked is False:
        is_blocked = False
    elif waiting_blocked is True:
        is_blocked = True
    else:
        is_blocked = waiting_ts is not None

    if not is_blocked:
        return {
            "waiting_blocked": False,
            "idle_seconds": None,
            "auto_wake_due": False,
            "unresponsive_red": False,
            "wake_sent_at": format_utc_z(wake_ts) if wake_ts is not None else None,
            "since_wake_seconds": None,
            "fingerprint": None,
        }

    if wake_ts is None:
        if waiting_ts is not None and last_resp_ts is not None:
            unresponsive_since = max(waiting_ts, last_resp_ts)
        elif waiting_ts is not None:
            unresponsive_since = waiting_ts
        else:
            unresponsive_since = last_resp_ts

        idle_seconds = (
            max(0.0, now_ts - unresponsive_since)
            if unresponsive_since is not None
            else None
        )
        auto_wake_due = (
            idle_seconds is not None and idle_seconds >= wake_threshold_seconds
        )
        return {
            "waiting_blocked": True,
            "idle_seconds": idle_seconds,
            "auto_wake_due": auto_wake_due,
            "unresponsive_red": False,
            "wake_sent_at": None,
            "since_wake_seconds": None,
            "fingerprint": None,
        }

    since_wake = max(0.0, now_ts - wake_ts)
    responded_after_wake = last_resp_ts is not None and last_resp_ts > wake_ts
    unresponsive_red = (
        not responded_after_wake and since_wake >= recheck_window_seconds
    )
    wake_iso = format_utc_z(wake_ts)
    return {
        "waiting_blocked": True,
        "idle_seconds": since_wake if not responded_after_wake else 0.0,
        "auto_wake_due": False,
        "unresponsive_red": unresponsive_red,
        "wake_sent_at": wake_iso,
        "since_wake_seconds": since_wake,
        "fingerprint": f"wake:{wake_iso}",
    }


def _is_review_record(record: Mapping[str, Any]) -> bool:
    return "kind" not in record or record.get("kind") == "review"


def evaluate_review_stats(
    review_records: Sequence[Mapping[str, Any]] | None,
    *,
    now: Any,
    project: str | None = None,
    projects: Sequence[str] | None = None,
    consecutive_fail_limit: int = CONSECUTIVE_FAIL_LIMIT,
    recent_window_seconds: float | None = DEFAULT_RECENT_WINDOW_SECONDS,
    min_first_round_samples: int = DEFAULT_MIN_FIRST_ROUND_SAMPLES,
    first_round_fail_rate_threshold: float = FIRST_ROUND_FAIL_RATE_THRESHOLD,
) -> dict[str, Any]:
    """Compute consecutive review FAIL streak (red) and recent round==1 failure rate (amber)."""
    now_ts = _require_now(now)
    allowed_projects: set[str] | None = None
    if projects:
        allowed_projects = {str(p) for p in projects if p}
    elif project:
        allowed_projects = {str(project)}

    indexed: list[tuple[float, int, Mapping[str, Any], str]] = []
    for idx, rec in enumerate(review_records or ()):
        if not isinstance(rec, Mapping) or not _is_review_record(rec):
            continue
        if allowed_projects is not None and rec.get("project") not in allowed_projects:
            continue
        verdict = str(rec.get("verdict") or "").strip().upper()
        if verdict not in ("PASS", "FAIL"):
            continue
        ts = parse_timestamp(rec.get("timestamp"))
        indexed.append((ts if ts is not None else float("-inf"), idx, rec, verdict))

    indexed.sort(key=lambda item: (item[0], item[1]))

    consecutive_fails = 0
    latest_fail_rec: Mapping[str, Any] | None = None
    for _, _, rec, verdict in reversed(indexed):
        if verdict == "FAIL":
            consecutive_fails += 1
            if latest_fail_rec is None:
                latest_fail_rec = rec
        else:
            break

    cutoff = (now_ts - recent_window_seconds) if recent_window_seconds is not None else None
    r1_total = 0
    r1_failed = 0
    latest_r1_fail_rec: Mapping[str, Any] | None = None
    for ts_val, _, rec, verdict in indexed:
        rnd = rec.get("round")
        if isinstance(rnd, bool) or not isinstance(rnd, int) or rnd != 1:
            continue
        if cutoff is not None and ts_val < cutoff:
            continue
        r1_total += 1
        if verdict == "FAIL":
            r1_failed += 1
            latest_r1_fail_rec = rec

    r1_fail_rate = (r1_failed / r1_total) if r1_total > 0 else None
    if r1_total < min_first_round_samples:
        r1_rate_triggered = False
    elif first_round_fail_rate_threshold == 0.5:
        r1_rate_triggered = r1_failed * 2 > r1_total
    else:
        r1_rate_triggered = (r1_failed / r1_total) > first_round_fail_rate_threshold

    streak_fp: str | None = None
    if consecutive_fails >= consecutive_fail_limit and latest_fail_rec is not None:
        streak_fp = (
            f"streak:{consecutive_fails}:last:{latest_fail_rec.get('timestamp') or ''}:"
            f"{latest_fail_rec.get('issue') or ''}"
        )

    r1_fp: str | None = None
    if r1_rate_triggered:
        if latest_r1_fail_rec is not None and latest_r1_fail_rec.get("timestamp"):
            r1_fp = (
                f"r1fail:{latest_r1_fail_rec.get('timestamp')}:"
                f"{latest_r1_fail_rec.get('issue') or ''}"
            )
        else:
            r1_fp = f"r1fail:{r1_failed}/{r1_total}"

    return {
        "consecutive_fails": consecutive_fails,
        "consecutive_fail_triggered": consecutive_fails >= consecutive_fail_limit,
        "consecutive_fail_fingerprint": streak_fp,
        "first_round_total": r1_total,
        "first_round_failed": r1_failed,
        "first_round_fail_rate": r1_fail_rate,
        "first_round_fail_triggered": r1_rate_triggered,
        "first_round_fail_fingerprint": r1_fp,
    }


def _unique_issue_count(issues: Any) -> int:
    if not isinstance(issues, (list, tuple, set)):
        return 0
    return len({n for n in issues if type(n) is int and n >= 1})


def evaluate_issue_expansion(
    requests: Sequence[Mapping[str, Any]] | None,
    *,
    expansion_ratio_threshold: float = EXPANSION_RATIO_THRESHOLD,
) -> dict[str, Any]:
    """Detect active requests whose actual created issues exceed planned_count by > 50%."""
    expanded: list[dict[str, Any]] = []
    for row in requests or ():
        if not isinstance(row, Mapping):
            continue
        state = row.get("state")
        if state in ENDED_REQUEST_STATES:
            continue
        planned = row.get("planned_count")
        if isinstance(planned, bool) or not isinstance(planned, int) or planned < 1:
            continue
        raw_actual = row.get("actual_count")
        if raw_actual is not None and not isinstance(raw_actual, bool) and isinstance(raw_actual, int):
            actual = max(0, raw_actual)
        else:
            actual = _unique_issue_count(row.get("issues"))
        if expansion_ratio_threshold == 0.5:
            is_expanded = actual * 2 > planned * 3
        else:
            is_expanded = actual > planned * (1.0 + expansion_ratio_threshold)
        if is_expanded:
            expanded.append({
                "id": row.get("id"),
                "title": row.get("title"),
                "planned_count": planned,
                "actual_count": actual,
                "expansion_ratio": round((actual - planned) / planned, 4),
            })

    expanded.sort(key=lambda item: str(item.get("id") or ""))
    fingerprint = (
        ",".join(
            f"{item.get('id') or ''}:{item['planned_count']}:{item['actual_count']}"
            for item in expanded
        )
        if expanded
        else None
    )
    return {
        "expanded_requests": expanded,
        "triggered": bool(expanded),
        "fingerprint": fingerprint,
    }


def _pr_awaiting_approval(pr: Mapping[str, Any]) -> bool:
    if pr.get("awaiting_approval") is True:
        return True
    for key in ("wait_reason", "wake_reason", "reason"):
        if str(pr.get(key) or "").strip() == "awaiting-approval":
            return True
    labels = pr.get("labels")
    if isinstance(labels, (list, tuple, set)):
        for lbl in labels:
            name = lbl.get("name") if isinstance(lbl, Mapping) else lbl
            if str(name or "").strip() == "awaiting-approval":
                return True
    return False


def _pr_progress_ts(pr: Mapping[str, Any]) -> tuple[float | None, Any]:
    for key in ("last_progress_at", "updated_at", "updatedAt", "created_at", "createdAt"):
        raw = pr.get(key)
        ts = parse_timestamp(raw)
        if ts is not None:
            return ts, raw
    return None, None


def evaluate_stale_prs(
    open_prs: Sequence[Mapping[str, Any]] | None,
    *,
    now: Any,
    stale_seconds: float = STALE_PR_SECONDS,
) -> dict[str, Any]:
    """Find open PRs with no progress for > 90 minutes, excluding awaiting-approval."""
    now_ts = _require_now(now)
    stale: list[dict[str, Any]] = []
    for pr in open_prs or ():
        if not isinstance(pr, Mapping):
            continue
        state = pr.get("state")
        if state is not None and str(state).strip().upper() != "OPEN":
            continue
        if _pr_awaiting_approval(pr):
            continue
        ts, raw_ts = _pr_progress_ts(pr)
        if ts is None:
            continue
        age_seconds = max(0.0, now_ts - ts)
        if age_seconds > stale_seconds:
            stale.append({
                "number": pr.get("number"),
                "title": pr.get("title"),
                "age_seconds": int(age_seconds),
                "last_progress_at": format_utc_z(ts) if isinstance(raw_ts, (int, float)) else str(raw_ts),
            })

    stale.sort(key=lambda item: (item.get("number") is None, str(item.get("number") or "")))
    fingerprint = (
        "prs:" + ",".join(str(item.get("number")) for item in stale)
        if stale
        else None
    )
    return {
        "stale_prs": stale,
        "triggered": bool(stale),
        "fingerprint": fingerprint,
    }


def _normalize_ignored(ignored: Mapping[str, Any] | Iterable[str] | None) -> dict[str, dict[str, Any]]:
    if not ignored:
        return {}
    out: dict[str, dict[str, Any]] = {}
    if isinstance(ignored, Mapping):
        for key, meta in ignored.items():
            if not key:
                continue
            if isinstance(meta, Mapping):
                out[str(key)] = dict(meta)
            elif meta:
                out[str(key)] = {}
        return out
    for key in ignored:
        if key:
            out[str(key)] = {}
    return out


def reconcile_ignores(
    raw_reasons: Sequence[Mapping[str, Any]],
    ignored: Mapping[str, Any] | Iterable[str] | None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]], list[str], dict[str, dict[str, Any]]]:
    """Apply active ignores and identify recovered/changed keys that should reset."""
    normalized = _normalize_ignored(ignored)
    raw_by_key = {str(r["key"]): dict(r) for r in raw_reasons}

    reset_keys: list[str] = []
    active_ignored: dict[str, dict[str, Any]] = {}
    for key, meta in normalized.items():
        if key not in raw_by_key:
            reset_keys.append(key)
            continue
        recorded_fp = meta.get("fingerprint")
        current_fp = raw_by_key[key].get("fingerprint")
        if recorded_fp and current_fp and str(recorded_fp) != str(current_fp):
            reset_keys.append(key)
            continue
        active_ignored[key] = meta

    active_reasons: list[dict[str, Any]] = []
    suppressed_reasons: list[dict[str, Any]] = []
    for reason in raw_reasons:
        copy_reason = dict(reason)
        if copy_reason["key"] in active_ignored:
            suppressed_reasons.append(copy_reason)
        else:
            active_reasons.append(copy_reason)
    return active_reasons, suppressed_reasons, reset_keys, active_ignored


def _max_level(reasons: Sequence[Mapping[str, Any]]) -> str:
    best = LEVEL_NORMAL
    for r in reasons:
        lvl = str(r.get("level") or LEVEL_NORMAL)
        if LEVEL_RANK.get(lvl, 0) > LEVEL_RANK.get(best, 0):
            best = lvl
    return best


def evaluate(
    metrics: Mapping[str, Any] | None = None,
    *,
    now: Any = None,
    project: str | None = None,
    projects: Sequence[str] | None = None,
    review_records: Sequence[Mapping[str, Any]] | None = None,
    requests: Sequence[Mapping[str, Any]] | None = None,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    waiting_blocked: bool | None = None,
    waiting_since: Any = None,
    last_response_at: Any = None,
    wake_sent_at: Any = None,
    dispatch_paused: Mapping[str, Any] | None = None,
    ignored: Mapping[str, Any] | Iterable[str] | None = None,
    inspect_verdict: Mapping[str, Any] | None = None,
    extra_reasons: Sequence[Mapping[str, Any]] | None = None,
    wake_threshold_seconds: float = AUTO_WAKE_IDLE_SECONDS,
    recheck_window_seconds: float = DEFAULT_RECHECK_WINDOW_SECONDS,
    consecutive_fail_limit: int = CONSECUTIVE_FAIL_LIMIT,
    recent_window_seconds: float | None = DEFAULT_RECENT_WINDOW_SECONDS,
    min_first_round_samples: int = DEFAULT_MIN_FIRST_ROUND_SAMPLES,
    first_round_fail_rate_threshold: float = FIRST_ROUND_FAIL_RATE_THRESHOLD,
    expansion_ratio_threshold: float = EXPANSION_RATIO_THRESHOLD,
    stale_pr_seconds: float = STALE_PR_SECONDS,
) -> dict[str, Any]:
    """Evaluate all layer-1 hard metrics and return red/amber/normal status + auto_wake_due."""
    data = metrics or {}
    now_ts = _require_now(now if now is not None else data.get("now"))

    eff_project = project if project is not None else data.get("project")
    eff_projects = projects
    if eff_projects is None and data.get("prefix"):
        eff_projects = [p for p in (eff_project, data.get("prefix")) if p]

    eff_reviews = review_records if review_records is not None else data.get("review_records")
    eff_requests = requests if requests is not None else data.get("requests")
    eff_prs = open_prs if open_prs is not None else data.get("open_prs")
    eff_waiting_blocked = waiting_blocked if waiting_blocked is not None else data.get("waiting_blocked")
    eff_waiting_since = waiting_since if waiting_since is not None else data.get("waiting_since")
    eff_last_resp = last_response_at if last_response_at is not None else data.get("last_response_at")
    eff_wake_sent = wake_sent_at if wake_sent_at is not None else data.get("wake_sent_at")
    eff_pause = dispatch_paused if dispatch_paused is not None else (data.get("dispatch_paused") or {})

    wait_res = evaluate_wait_wake(
        now=now_ts,
        waiting_blocked=eff_waiting_blocked,
        waiting_since=eff_waiting_since,
        last_response_at=eff_last_resp,
        wake_sent_at=eff_wake_sent,
        wake_threshold_seconds=wake_threshold_seconds,
        recheck_window_seconds=recheck_window_seconds,
    )
    review_res = evaluate_review_stats(
        eff_reviews,
        now=now_ts,
        project=eff_project,
        projects=eff_projects,
        consecutive_fail_limit=consecutive_fail_limit,
        recent_window_seconds=recent_window_seconds,
        min_first_round_samples=min_first_round_samples,
        first_round_fail_rate_threshold=first_round_fail_rate_threshold,
    )
    expansion_res = evaluate_issue_expansion(
        eff_requests,
        expansion_ratio_threshold=expansion_ratio_threshold,
    )
    stale_res = evaluate_stale_prs(
        eff_prs,
        now=now_ts,
        stale_seconds=stale_pr_seconds,
    )

    raw_reasons: list[dict[str, Any]] = []
    if wait_res["unresponsive_red"]:
        raw_reasons.append({
            "key": REASON_WAKE_UNRESPONSIVE,
            "level": LEVEL_RED,
            "message": "已发出唤醒通知，复查期后领队仍未响应",
            "detail": {
                "wake_sent_at": wait_res["wake_sent_at"],
                "since_wake_seconds": int(wait_res["since_wake_seconds"] or 0),
            },
            "fingerprint": wait_res["fingerprint"],
        })

    if review_res["consecutive_fail_triggered"]:
        streak = review_res["consecutive_fails"]
        raw_reasons.append({
            "key": REASON_CONSECUTIVE_FAIL,
            "level": LEVEL_RED,
            "message": f"连续 {streak} 轮评审未通过",
            "detail": {"consecutive_fails": streak},
            "fingerprint": review_res["consecutive_fail_fingerprint"],
        })

    if expansion_res["triggered"]:
        first = expansion_res["expanded_requests"][0]
        raw_reasons.append({
            "key": REASON_ISSUE_EXPANSION,
            "level": LEVEL_AMBER,
            "message": (
                f"工单数量超过计划 {first['planned_count']} 个的 50% 以上"
                f"（当前 {first['actual_count']} 个）"
            ),
            "detail": {"expanded_requests": expansion_res["expanded_requests"]},
            "fingerprint": expansion_res["fingerprint"],
        })

    if review_res["first_round_fail_triggered"]:
        total = review_res["first_round_total"]
        failed = review_res["first_round_failed"]
        pct = round((failed / total) * 100)
        raw_reasons.append({
            "key": REASON_FIRST_ROUND_FAIL_RATE,
            "level": LEVEL_AMBER,
            "message": f"近期首轮评审失败率 {pct}%（{failed}/{total}）",
            "detail": {
                "first_round_total": total,
                "first_round_failed": failed,
                "first_round_fail_rate": review_res["first_round_fail_rate"],
            },
            "fingerprint": review_res["first_round_fail_fingerprint"],
        })

    if stale_res["triggered"]:
        prs = stale_res["stale_prs"]
        raw_reasons.append({
            "key": REASON_STALE_PR,
            "level": LEVEL_AMBER,
            "message": f"有 {len(prs)} 个开放 PR 超过 90 分钟无进度推进",
            "detail": {"stale_prs": prs},
            "fingerprint": stale_res["fingerprint"],
        })

    if isinstance(inspect_verdict, Mapping):
        verdict_level = str(inspect_verdict.get("level") or "").strip().lower()
        if verdict_level in (LEVEL_AMBER, LEVEL_RED):
            detail: dict[str, Any] = {
                "inspect_reasons": list(inspect_verdict.get("reasons") or ()),
            }
            if inspect_verdict.get("last_inspect_at"):
                detail["last_inspect_at"] = inspect_verdict["last_inspect_at"]
            raw_reasons.append({
                "key": REASON_DIRECTION_DRIFT,
                "level": verdict_level,
                "message": str(inspect_verdict.get("summary") or "异构巡检判出方向偏离"),
                "detail": detail,
                "fingerprint": inspect_verdict.get("fingerprint"),
            })

    for extra in extra_reasons or ():
        if isinstance(extra, Mapping) and extra.get("key"):
            raw_reasons.append(dict(extra))

    active_reasons, suppressed_reasons, reset_ignored_keys, active_ignored = reconcile_ignores(
        raw_reasons, ignored
    )
    raw_level = _max_level(raw_reasons)
    level = _max_level(active_reasons)

    return {
        "project": eff_project,
        "level": level,
        "raw_level": raw_level,
        "auto_wake_due": wait_res["auto_wake_due"],
        "reasons": active_reasons,
        "raw_reasons": raw_reasons,
        "suppressed_reasons": suppressed_reasons,
        "reset_ignored_keys": reset_ignored_keys,
        "active_ignored": active_ignored,
        "dispatch_paused": bool(eff_pause.get("paused")),
        "merge_paused": bool(eff_pause.get("pause_merge")),
        "pause_reason": str(eff_pause.get("reason") or ""),
        "checked_at": format_utc_z(now_ts),
        "metrics": {
            "waiting_blocked": wait_res["waiting_blocked"],
            "waiting_idle_seconds": wait_res["idle_seconds"],
            "wake_sent_at": wait_res["wake_sent_at"],
            "consecutive_review_fails": review_res["consecutive_fails"],
            "first_round_total": review_res["first_round_total"],
            "first_round_failed": review_res["first_round_failed"],
            "first_round_fail_rate": review_res["first_round_fail_rate"],
            "expanded_requests": expansion_res["expanded_requests"],
            "stale_prs": stale_res["stale_prs"],
            "decisions_count": int(data.get("decisions_count") or 0),
        },
    }
