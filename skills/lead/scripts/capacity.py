#!/usr/bin/env python3
"""Machine-wide cap on working lead workers: a dispatch past the cap waits in a queue (#808)."""
from __future__ import annotations

import contextlib
import fcntl
import json
import math
import os
import subprocess
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Iterator

# Roles that never wait for capacity or quota. Their workers still count while they run.
EXEMPT_ROLES = frozenset(("plan", "plan-review", "research", "prod-evidence"))
QUEUE_STALE_SECONDS = 600  # a waiting worker not seen for this long is forgotten
RESERVE_SECONDS = 120  # an admitted slot is held this long for the worker to show as working
LOCK_WAIT_SECONDS = 10
HERDR_TIMEOUT_SECONDS = 10
# GitHub's GraphQL quota (#891): `gh api rate_limit` costs no quota and is read on every dispatch.
GITHUB_QUOTA_WINDOW_SECONDS = 3600  # the GraphQL points reset hourly
GITHUB_QUOTA_MIN_ELAPSED_SECONDS = 300  # a fresh window is priced as if this much of it had passed
GITHUB_QUOTA_TIMEOUT_SECONDS = 10
# GraphQL points one lead worker uses in an hour: measured in #891, overridable as
# `github_quota_per_worker_hour` in roles.local.json.
DEFAULT_GITHUB_QUOTA_PER_WORKER_HOUR = 150.0


def state_dir() -> Path:
    env_dir = os.environ.get("LEAD_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "state" / "lead"


def queue_file() -> Path:
    return state_dir() / "dispatch-queue.json"


def lock_file() -> Path:
    return state_dir() / "dispatch-queue.lock"


def project_of(name: str) -> str:
    return name.split("-", 1)[0]


def read_agents() -> list[dict[str, Any]] | None:
    """Agents from `herdr agent list`. None means herdr could not be read, which is not "no workers"."""
    try:
        res = subprocess.run(
            ["herdr", "agent", "list"],
            capture_output=True,
            text=True,
            timeout=HERDR_TIMEOUT_SECONDS,
        )
        if res.returncode != 0:
            return None
        data = json.loads(res.stdout)
    except (OSError, subprocess.SubprocessError, ValueError):
        return None
    if isinstance(data, dict):
        result = data.get("result") if isinstance(data.get("result"), dict) else data
        data = result.get("agents", [])
    if not isinstance(data, list):
        return None
    return [item for item in data if isinstance(item, dict)]


def working_workers(agents: list[dict[str, Any]]) -> set[str]:
    """Named workers that are working. The lead's own sessions (lead-*) do not count."""
    names: set[str] = set()
    for item in agents:
        name = item.get("name")
        if not isinstance(name, str) or not name or name.startswith("lead-"):
            continue
        if item.get("agent_status") == "working":
            names.add(name)
    return names


def _is_number(value: Any) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def load_queue() -> dict[str, dict[str, Any]]:
    """The queue record. A missing or unreadable-as-JSON record counts as empty."""
    try:
        data = json.loads(queue_file().read_text(encoding="utf-8"))
    except FileNotFoundError:
        data = {}
    except ValueError:
        data = {}
    if not isinstance(data, dict):
        data = {}
    waiting: dict[str, dict[str, Any]] = {}
    raw_waiting = data.get("waiting")
    for name, entry in (raw_waiting if isinstance(raw_waiting, dict) else {}).items():
        if not isinstance(name, str) or not isinstance(entry, dict):
            continue
        if not (_is_number(entry.get("enqueued_at")) and _is_number(entry.get("last_seen"))):
            continue
        waiting[name] = {
            "role": entry.get("role") if isinstance(entry.get("role"), str) else "",
            "enqueued_at": float(entry["enqueued_at"]),
            "last_seen": float(entry["last_seen"]),
        }
    admitted: dict[str, float] = {}
    raw_admitted = data.get("admitted")
    for name, admitted_at in (raw_admitted if isinstance(raw_admitted, dict) else {}).items():
        if isinstance(name, str) and _is_number(admitted_at):
            admitted[name] = float(admitted_at)
    return {"waiting": waiting, "admitted": admitted}


def save_queue(data: dict[str, dict[str, Any]]) -> None:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd, temp_name = tempfile.mkstemp(dir=directory, prefix=".dispatch-queue-", suffix=".tmp")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        os.chmod(temp_name, 0o600)
        os.replace(temp_name, queue_file())
    except BaseException:
        with contextlib.suppress(OSError):
            os.unlink(temp_name)
        raise


@contextlib.contextmanager
def queue_lock() -> Iterator[None]:
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    fd = os.open(lock_file(), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        deadline = time.monotonic() + LOCK_WAIT_SECONDS
        while True:
            try:
                fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                break
            except BlockingIOError:
                if time.monotonic() >= deadline:
                    raise TimeoutError("dispatch queue lock is held by another dispatch")
                time.sleep(0.05)
        yield
    finally:
        os.close(fd)


def _project_loads(working: set[str], admitted: dict[str, float]) -> dict[str, int]:
    loads: dict[str, int] = {}
    for name in [*working, *admitted]:
        project = project_of(name)
        loads[project] = loads.get(project, 0) + 1
    return loads


def _waited_minutes(now: float, enqueued_at: float) -> int:
    return int(max(0.0, now - enqueued_at) // 60)


def _load_average() -> float:
    try:
        return os.getloadavg()[0]
    except OSError:
        return 0.0


def read_github_quota() -> tuple[dict[str, float] | None, str]:
    """GitHub's GraphQL quota now: (quota, "") or (None, reason) when it cannot be read.

    Keys: remaining, limit, used, reset (epoch seconds). Nothing is cached, so each
    dispatch sees the quota as it is now.
    """
    try:
        res = subprocess.run(
            ["gh", "api", "rate_limit"],
            capture_output=True,
            text=True,
            timeout=GITHUB_QUOTA_TIMEOUT_SECONDS,
        )
    except (OSError, subprocess.SubprocessError) as error:
        return None, f"gh: {error}"
    if res.returncode != 0:
        return None, f"gh exit {res.returncode}"
    values: dict[str, float] = {}
    try:
        graphql = json.loads(res.stdout)["resources"]["graphql"]
        for key in ("remaining", "limit", "used", "reset"):
            value = graphql[key]
            if not _is_number(value) or value < 0:
                return None, "rate_limit output has no usable graphql " + key
            values[key] = float(value)
    except (KeyError, TypeError, ValueError):
        return None, "rate_limit output is not the expected shape"
    if values["limit"] <= 0:
        return None, "rate_limit graphql limit is zero"
    return values, ""


def quota_budget(
    quota: dict[str, float], per_worker: float, now: float, admitted: int
) -> tuple[int, float]:
    """How many more workers the GitHub quota can start, and what the next one needs (#891).

    Expected use before reset = the window's use so far per second, times the seconds
    left until reset. Each admitted worker not yet showing as working also reserves
    one worker-hour. Returns (slots, need): slots may be zero or negative.
    """
    seconds_left = min(max(quota["reset"] - now, 0.0), float(GITHUB_QUOTA_WINDOW_SECONDS))
    elapsed = min(
        max(GITHUB_QUOTA_WINDOW_SECONDS - seconds_left, float(GITHUB_QUOTA_MIN_ELAPSED_SECONDS)),
        float(GITHUB_QUOTA_WINDOW_SECONDS),
    )
    expected = quota["used"] / elapsed * seconds_left
    spare = quota["remaining"] - expected
    slots = math.floor(spare / per_worker) - admitted
    return slots, expected + per_worker


def _reset_text(reset: float) -> str:
    return datetime.fromtimestamp(reset, timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def github_status(
    per_worker: float, now: float | None = None, admitted: int = 0
) -> str:
    """One line for `roles.py capacity`: the quota now, read fresh (#891)."""
    now = time.time() if now is None else now
    quota, reason = read_github_quota()
    if quota is None:
        return f"github: unknown ({reason})"
    _slots, need = quota_budget(quota, per_worker, now, admitted)
    return (
        f"github: remaining={int(quota['remaining'])}/{int(quota['limit'])} "
        f"resets={_reset_text(quota['reset'])} need={math.ceil(need)}"
    )


def admit(
    name: str,
    role: str,
    cap: int | None,
    now: float | None = None,
    queue: bool = True,
    per_worker: float = DEFAULT_GITHUB_QUOTA_PER_WORKER_HOUR,
) -> tuple[bool, str]:
    """Decide whether one dispatch may start now.

    A dispatch starts only when it is within the worker cap (`cap`, None for no cap)
    and within the GitHub quota (#891). Waiting dispatches are ranked as before and
    start in that order, so a batch never starts together past the quota.

    Returns (True, note) when the dispatch starts; note is "" or a line for stderr.
    Returns (False, line) when it must wait: `line` begins "busy: capacity" when the
    cap is full, else "busy: github-quota" when the quota is short. With queue=False
    (a relay's first implementer, counted but never made to wait), the worker is
    recorded as admitted anyway: over the cap it returns (False, line); over the quota
    it returns (True, "quota: ...") so the caller only logs the line.
    """
    if role in EXEMPT_ROLES:
        return True, ""
    now = time.time() if now is None else now
    agents: list[dict[str, Any]] | None = None
    if cap is not None:
        agents = read_agents()
        if agents is None:
            return True, "capacity: unknown (herdr agent list failed), admitting"
    working = set() if agents is None else working_workers(agents)
    quota, quota_reason = read_github_quota()
    try:
        with queue_lock():
            data = load_queue()
            waiting = data["waiting"]
            admitted = data["admitted"]
            for key in list(waiting):
                if now - waiting[key]["last_seen"] > QUEUE_STALE_SECONDS or key in working:
                    del waiting[key]
            for key in list(admitted):
                if now - admitted[key] > RESERVE_SECONDS or key in working:
                    del admitted[key]
            if name in admitted:
                save_queue(data)
                return True, ""

            entry = waiting.get(name)
            enqueued_at = entry["enqueued_at"] if entry else now
            waiting[name] = {
                "role": role,
                "enqueued_at": enqueued_at,
                "last_seen": now,
            }
            loads = _project_loads(working, admitted)
            order = sorted(
                waiting,
                key=lambda key: (loads.get(project_of(key), 0), waiting[key]["enqueued_at"], key),
            )
            rank = order.index(name)
            occupied = len(working) + len(admitted)
            cap_ok = cap is None or rank < cap - occupied
            quota_ok = True
            quota_detail = ""
            if quota is None:
                quota_note = f"quota: unknown ({quota_reason}), admitting"
            else:
                quota_note = ""
                slots, need = quota_budget(quota, per_worker, now, len(admitted))
                quota_ok = rank < slots
                quota_detail = (
                    f"remaining={int(quota['remaining'])} need={math.ceil(need)} "
                    f"resets={_reset_text(quota['reset'])}"
                )
            waited = _waited_minutes(now, enqueued_at)
            project = project_of(name)
            if not cap_ok:
                line = (
                    f"busy: capacity working={occupied}/{cap} rank={rank + 1}/{len(waiting)} "
                    f"project={project} waited={waited}m load={_load_average():.1f}"
                )
            else:
                line = (
                    f"busy: github-quota {quota_detail} rank={rank + 1}/{len(waiting)} "
                    f"project={project} waited={waited}m"
                )
            may_start = cap_ok and quota_ok
            if may_start or not queue:
                del waiting[name]
                admitted[name] = now
                save_queue(data)
                if may_start:
                    return True, quota_note
                if not cap_ok:
                    return False, line
                # Counted, not queued (relay with --name/--pane): only a stderr line.
                return True, f"quota: over budget ({quota_detail}), not queued"
            save_queue(data)
            return False, line
    except OSError as error:
        return True, f"capacity: unknown ({error}), admitting"


def snapshot(now: float | None = None) -> dict[str, Any]:
    """Read-only view for `roles.py capacity`: nothing is written or pruned."""
    now = time.time() if now is None else now
    agents = read_agents()
    working = None if agents is None else working_workers(agents)
    live = working or set()
    data = load_queue()
    waiting = {
        name: entry
        for name, entry in data["waiting"].items()
        if now - entry["last_seen"] <= QUEUE_STALE_SECONDS and name not in live
    }
    admitted = {
        name: admitted_at
        for name, admitted_at in data["admitted"].items()
        if now - admitted_at <= RESERVE_SECONDS and name not in live
    }
    loads = _project_loads(live, admitted)
    order = sorted(
        waiting,
        key=lambda key: (loads.get(project_of(key), 0), waiting[key]["enqueued_at"], key),
    )
    return {
        "working": None if working is None else len(working),
        "admitted": len(admitted),
        "waiting": [
            {
                "name": key,
                "role": waiting[key]["role"],
                "project": project_of(key),
                "waited": _waited_minutes(now, waiting[key]["enqueued_at"]),
            }
            for key in order
        ],
    }
