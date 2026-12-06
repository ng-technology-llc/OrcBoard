"""Collect layer-1 lead monitor inputs from local state and coord files (#249).

Tier-3 collector module: reads review-stats.jsonl (via LEAD_STATE_DIR override,
matching skills/lead/scripts/stats.py), requests.json, decisions.md,
dispatch-paused.json, and optional relay files. Never writes files and never
invokes gh/hc/herdr subprocesses.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from collect import relays as collect_relays
from common.dispatch_pause import read_dispatch_paused
from domain import lead_monitor as domain_lm

COORD_DIRS = (Path(".claude") / "coord", Path(".scratch") / "coord")
REQUESTS_FILE = "requests.json"
DECISIONS_FILE = "decisions.md"
REVIEW_STATS_FILE = "review-stats.jsonl"
RELAY_FILE_RE = re.compile(r"relay-(\d+)\.json")


def get_lead_state_dir(lead_state_dir: Path | str | None = None) -> Path:
    """Resolve lead state dir strictly matching skills/lead/scripts/stats.py:22-26."""
    if lead_state_dir is not None:
        return Path(lead_state_dir).expanduser()
    env_dir = os.environ.get("LEAD_STATE_DIR")
    if env_dir:
        return Path(env_dir).expanduser()
    return Path.home() / ".local" / "state" / "lead"


def get_review_stats_file(lead_state_dir: Path | str | None = None) -> Path:
    """Return path to review-stats.jsonl under LEAD_STATE_DIR or default state dir."""
    return get_lead_state_dir(lead_state_dir) / REVIEW_STATS_FILE


def load_review_stats(
    lead_state_dir: Path | str | None = None,
    *,
    project: str | None = None,
    projects: Sequence[str] | None = None,
) -> list[dict[str, Any]]:
    """Load review-stats.jsonl entries, optionally filtered to matching project names."""
    stats_file = get_review_stats_file(lead_state_dir)
    if not stats_file.is_file():
        return []

    allowed: set[str] | None = None
    if projects:
        allowed = {str(p) for p in projects if p}
    elif project:
        allowed = {str(project)}

    records: list[dict[str, Any]] = []
    try:
        text = stats_file.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return []

    for line in text.splitlines():
        stripped = line.strip()
        if not stripped:
            continue
        try:
            data = json.loads(stripped)
        except ValueError:
            continue
        if not isinstance(data, dict):
            continue
        if allowed is not None and data.get("project") not in allowed:
            continue
        records.append(data)
    return records


def resolve_coord_dir(
    *,
    coord_dir: Path | str | None = None,
    repo_dir: Path | str | None = None,
) -> Path | None:
    """Resolve coordination directory from explicit path or repository root."""
    if coord_dir is not None:
        return Path(coord_dir)
    if repo_dir is None:
        return None
    root = Path(repo_dir)
    for rel in COORD_DIRS:
        candidate = root / rel
        if candidate.is_dir():
            return candidate
    return root / COORD_DIRS[-1]


def read_requests(coord_dir: Path | str | None) -> dict[str, Any]:
    """Read requests.json from coord_dir, preserving planned_count and issues."""
    if coord_dir is None:
        return {"present": False, "error": None, "requests": []}
    path = Path(coord_dir) / REQUESTS_FILE
    if not path.is_file():
        return {"present": False, "error": None, "requests": []}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {"present": True, "error": str(exc), "requests": []}
    if not isinstance(data, dict) or not isinstance(data.get("requests"), list):
        return {"present": True, "error": "invalid requests.json structure", "requests": []}

    rows: list[dict[str, Any]] = []
    for item in data["requests"]:
        if not isinstance(item, dict):
            continue
        raw_issues = item.get("issues")
        issues = (
            [n for n in raw_issues if type(n) is int and n >= 1]
            if isinstance(raw_issues, list)
            else []
        )
        planned = item.get("planned_count")
        valid_planned = (
            planned
            if (not isinstance(planned, bool) and isinstance(planned, int) and planned >= 1)
            else None
        )
        rows.append({
            "id": item.get("id"),
            "state": item.get("state"),
            "issues": issues,
            "planned_count": valid_planned,
            "title": item.get("title") if isinstance(item.get("title"), str) else None,
            "updated_at": item.get("updated_at") if isinstance(item.get("updated_at"), str) else None,
            "waiting_on": item.get("waiting_on") if isinstance(item.get("waiting_on"), dict) else None,
        })
    return {"present": True, "error": None, "requests": rows}


def read_decisions(coord_dir: Path | str | None) -> dict[str, Any]:
    """Read bullet decision lines from decisions.md."""
    if coord_dir is None:
        return {"present": False, "error": None, "decisions": [], "count": 0}
    path = Path(coord_dir) / DECISIONS_FILE
    if not path.is_file():
        return {"present": False, "error": None, "decisions": [], "count": 0}
    try:
        text = path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError) as exc:
        return {"present": True, "error": str(exc), "decisions": [], "count": 0}
    bullets = [line.rstrip() for line in text.splitlines() if line.startswith("- ")]
    return {"present": True, "error": None, "decisions": bullets, "count": len(bullets)}


def read_open_relays(coord_dir: Path | str | None) -> dict[int, dict[str, Any]]:
    """Read non-merged relay-<N>.json records from coord_dir."""
    if coord_dir is None:
        return {}
    cdir = Path(coord_dir)
    if not cdir.is_dir():
        return {}
    found: dict[int, dict[str, Any]] = {}
    for path in sorted(cdir.glob("relay-*.json")):
        match = RELAY_FILE_RE.fullmatch(path.name)
        if not match:
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, ValueError):
            continue
        if not isinstance(data, dict) or data.get("step") == "merged":
            continue
        found[int(match.group(1))] = data
    return found


def _relay_last_wake(relay: Mapping[str, Any]) -> Mapping[str, Any] | None:
    """Return the most recent wake record from `relay["wake"]` or `stage_times.wakes`."""
    if not isinstance(relay, Mapping):
        return None
    wake = relay.get("wake")
    if isinstance(wake, Mapping):
        return wake
    stages = relay.get("stage_times")
    if not isinstance(stages, Mapping):
        return None
    wakes = stages.get("wakes")
    if not isinstance(wakes, list) or not wakes:
        return None
    last = wakes[-1]
    return last if isinstance(last, Mapping) else None


def _relay_has_unresumed_wake(relay: Mapping[str, Any], reason: str | None = None) -> str | None:
    """Return woken_at if relay's last wake is un-resumed (and optionally matches reason)."""
    last = _relay_last_wake(relay)
    if last is None or last.get("resumed_at") is not None:
        return None
    last_reason = last.get("reason")
    if reason is not None and last_reason != reason:
        return None
    woken_at = last.get("woken_at")
    return str(woken_at) if isinstance(woken_at, str) and woken_at else None


def _linked_issue_numbers(pr: Mapping[str, Any]) -> list[int]:
    nums: list[int] = []
    if type(pr.get("issue")) is int and pr["issue"] >= 1:
        nums.append(pr["issue"])
    closes = pr.get("closes")
    if isinstance(closes, (list, tuple)):
        for n in closes:
            if type(n) is int and n >= 1 and n not in nums:
                nums.append(n)
    branch = pr.get("headRefName") or pr.get("head_ref") or ""
    if isinstance(branch, str):
        m = re.search(r"issue-(\d+)", branch)
        if m:
            n = int(m.group(1))
            if n not in nums:
                nums.append(n)
    return nums


def _enrich_open_prs(
    open_prs: Sequence[Mapping[str, Any]] | None,
    relays: Mapping[int, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    enriched: list[dict[str, Any]] = []
    for pr in open_prs or ():
        if not isinstance(pr, Mapping):
            continue
        item = dict(pr)
        if not item.get("awaiting_approval"):
            for issue_num in _linked_issue_numbers(item):
                relay = relays.get(issue_num)
                if relay and _relay_has_unresumed_wake(relay, reason="awaiting-approval") is not None:
                    item["awaiting_approval"] = True
                    item.setdefault("wait_reason", "awaiting-approval")
                    break
        enriched.append(item)
    return enriched


def _has_open_requests(requests: Sequence[Mapping[str, Any]] | None) -> bool:
    """Return True if at least one request is not in an ended state."""
    return any(
        isinstance(row, Mapping) and row.get("state") not in domain_lm.ENDED_REQUEST_STATES
        for row in (requests or ())
    )


def _has_active_non_woken_relay(relays: Mapping[int, Mapping[str, Any]]) -> bool:
    """Return True if any non-woken, non-merged relay holds capacity_wait or a live process."""
    for relay in relays.values():
        if not isinstance(relay, Mapping):
            continue
        step = relay.get("step")
        if step in ("merged", "woken"):
            continue
        if relay.get("capacity_wait"):
            return True
        pid = relay.get("pid")
        if isinstance(pid, int) and not isinstance(pid, bool) and collect_relays.alive(pid):
            return True
    return False


def _has_awaiting_approval_relay(relays: Mapping[int, Mapping[str, Any]]) -> bool:
    """Return True if any open relay has an un-resumed `awaiting-approval` wake."""
    return any(
        _relay_has_unresumed_wake(relay, reason="awaiting-approval") is not None
        for relay in relays.values()
        if isinstance(relay, Mapping)
    )


def _infer_waiting_from_relays(relays: Mapping[int, Mapping[str, Any]]) -> tuple[bool, str | None]:
    earliest: str | None = None
    blocked = False
    for relay in relays.values():
        if not isinstance(relay, Mapping) or relay.get("step") != "woken":
            continue
        last = _relay_last_wake(relay)
        if last is None or last.get("resumed_at") is not None:
            continue
        if last.get("reason") == "awaiting-approval":
            continue
        blocked = True
        woken_at = last.get("woken_at")
        if isinstance(woken_at, str) and woken_at:
            if earliest is None or woken_at < earliest:
                earliest = woken_at
    return blocked, earliest


def collect_project_metrics(
    *,
    project: str,
    coord_dir: Path | str | None = None,
    repo_dir: Path | str | None = None,
    prefix: str | None = None,
    lead_state_dir: Path | str | None = None,
    open_prs: Sequence[Mapping[str, Any]] | None = None,
    relays: Mapping[int, Mapping[str, Any]] | None = None,
    waiting_blocked: bool | None = None,
    waiting_since: Any = None,
    last_response_at: Any = None,
    wake_sent_at: Any = None,
    lead_wait_eligible: bool | None = None,
    lead_idle_since: Any = None,
) -> dict[str, Any]:
    """Collect layer-1 inputs for one project without calling gh/hc/herdr."""
    resolved_coord = resolve_coord_dir(coord_dir=coord_dir, repo_dir=repo_dir)
    project_names = [p for p in dict.fromkeys([project, prefix]) if p]

    review_records = load_review_stats(lead_state_dir, projects=project_names)
    req_info = read_requests(resolved_coord)
    dec_info = read_decisions(resolved_coord)
    pause_info = read_dispatch_paused(resolved_coord)
    eff_relays = dict(relays) if relays is not None else read_open_relays(resolved_coord)

    eff_prs = _enrich_open_prs(open_prs, eff_relays)
    eff_waiting_blocked = waiting_blocked
    eff_waiting_since = waiting_since
    if eff_waiting_blocked is False:
        eff_waiting_since = None
    elif eff_waiting_blocked is None:
        if lead_wait_eligible is False:
            eff_waiting_blocked = False
            eff_waiting_since = None
        elif lead_wait_eligible is True:
            if not _has_open_requests(req_info["requests"]):
                eff_waiting_blocked = False
                eff_waiting_since = None
            elif _has_active_non_woken_relay(eff_relays):
                eff_waiting_blocked = False
                eff_waiting_since = None
            else:
                inferred_blocked, inferred_since = _infer_waiting_from_relays(eff_relays)
                awaiting_app = _has_awaiting_approval_relay(eff_relays) or any(
                    bool(pr.get("awaiting_approval")) for pr in eff_prs
                )
                if awaiting_app and not inferred_blocked:
                    eff_waiting_blocked = False
                    eff_waiting_since = None
                else:
                    candidates: list[tuple[float, str]] = []
                    for raw_ts in (lead_idle_since, inferred_since):
                        parsed = domain_lm.parse_timestamp(raw_ts)
                        if parsed is not None:
                            candidates.append((parsed, domain_lm.format_utc_z(parsed)))
                    if candidates:
                        candidates.sort(key=lambda item: item[0])
                        eff_waiting_blocked = True
                        eff_waiting_since = candidates[0][1]
                    else:
                        eff_waiting_blocked = False
                        eff_waiting_since = None
        elif eff_waiting_since is None and eff_relays:
            inferred_blocked, inferred_since = _infer_waiting_from_relays(eff_relays)
            if inferred_blocked:
                eff_waiting_blocked = True
                eff_waiting_since = inferred_since

    return {
        "project": project,
        "prefix": prefix,
        "coord_dir": str(resolved_coord) if resolved_coord is not None else None,
        "review_records": review_records,
        "requests": req_info["requests"],
        "requests_present": req_info["present"],
        "requests_error": req_info["error"],
        "decisions": dec_info["decisions"],
        "decisions_present": dec_info["present"],
        "decisions_count": dec_info["count"],
        "dispatch_paused": pause_info,
        "open_prs": eff_prs,
        "waiting_blocked": eff_waiting_blocked,
        "waiting_since": eff_waiting_since,
        "last_response_at": last_response_at,
        "wake_sent_at": wake_sent_at,
    }
