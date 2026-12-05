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

COORD_DIRS = (Path(".claude") / "coord", Path(".scratch") / "coord")
DISPATCH_PAUSED_FILE = "dispatch-paused.json"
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


def read_dispatch_paused(coord_dir: Path | str | None) -> dict[str, Any]:
    """Read <coord-dir>/dispatch-paused.json; fail closed when unreadable/invalid."""
    if coord_dir is None:
        return {
            "present": False,
            "paused": False,
            "pause_merge": False,
            "reason": "",
            "paused_at": None,
            "by": None,
            "error": None,
        }
    path = Path(coord_dir) / DISPATCH_PAUSED_FILE
    if not path.exists() and not path.is_symlink():
        return {
            "present": False,
            "paused": False,
            "pause_merge": False,
            "reason": "",
            "paused_at": None,
            "by": None,
            "error": None,
        }
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError, ValueError) as exc:
        return {
            "present": True,
            "paused": True,
            "pause_merge": True,
            "reason": f"{DISPATCH_PAUSED_FILE} invalid ({exc})",
            "paused_at": None,
            "by": None,
            "error": str(exc),
        }
    if not isinstance(data, dict):
        return {
            "present": True,
            "paused": True,
            "pause_merge": True,
            "reason": f"{DISPATCH_PAUSED_FILE} root must be an object",
            "paused_at": None,
            "by": None,
            "error": "root must be an object",
        }
    paused_raw = data.get("paused", False)
    pause_merge_raw = data.get("pause_merge", False)
    if not isinstance(paused_raw, bool):
        return {
            "present": True,
            "paused": True,
            "pause_merge": True,
            "reason": f"{DISPATCH_PAUSED_FILE} paused must be a boolean",
            "paused_at": None,
            "by": None,
            "error": "paused must be a boolean",
        }
    if not isinstance(pause_merge_raw, bool):
        return {
            "present": True,
            "paused": True,
            "pause_merge": True,
            "reason": f"{DISPATCH_PAUSED_FILE} pause_merge must be a boolean",
            "paused_at": None,
            "by": None,
            "error": "pause_merge must be a boolean",
        }
    reason = data.get("reason")
    return {
        "present": True,
        "paused": paused_raw,
        "pause_merge": pause_merge_raw,
        "reason": reason.strip() if isinstance(reason, str) else "",
        "paused_at": data.get("paused_at") if isinstance(data.get("paused_at"), str) else None,
        "by": data.get("by") if isinstance(data.get("by"), str) else None,
        "error": None,
    }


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


def _relay_has_unresumed_wake(relay: Mapping[str, Any], reason: str | None = None) -> str | None:
    """Return woken_at if relay's last wake is un-resumed (and optionally matches reason)."""
    stages = relay.get("stage_times")
    if not isinstance(stages, Mapping):
        return None
    wakes = stages.get("wakes")
    if not isinstance(wakes, list) or not wakes:
        return None
    last = wakes[-1]
    if not isinstance(last, Mapping):
        return None
    if last.get("resumed_at") is not None:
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


def _infer_waiting_from_relays(relays: Mapping[int, Mapping[str, Any]]) -> tuple[bool, str | None]:
    earliest: str | None = None
    blocked = False
    for relay in relays.values():
        if relay.get("step") != "woken":
            continue
        stages = relay.get("stage_times")
        wakes = stages.get("wakes") if isinstance(stages, Mapping) else None
        last = wakes[-1] if isinstance(wakes, list) and wakes and isinstance(wakes[-1], Mapping) else None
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
    if eff_waiting_blocked is None and eff_waiting_since is None and eff_relays:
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
