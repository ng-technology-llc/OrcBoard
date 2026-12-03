#!/usr/bin/env python3
"""Read the read-only CI incident lights before a rerun (#1520).

The CI incident light service publishes which self-hosted CI machines, pools
and the GitHub App quota are in trouble right now. A check that went red
because a host ran out of CPU or memory, a runner went offline, or the App
quota ran out will only go red again when rerun, and takes a machine again. rerun.py and the
relay's automatic rerun ask this module first.

The endpoint's address comes from a local config file, never from the code:
`~/.config/lead/ci-signal.json` (or the file `LEAD_CI_SIGNAL_CONFIG` names)
holding `{"url": "..."}`; `file://` urls work too. No config file means no
signal: every rerun goes ahead.

Only these fields are kept: top level `signalAt`, `lights`, `hosts`; per light
`scope`, `kind`, `since`. `scope` is `pool:<runs-on label>`, `host:<machine>`
or `app`; names (in a scope, a `hosts` key or a host's runner-name prefix) are
`[A-Za-z0-9._-]{1,40}`; `kind` is one of KINDS. Anything else is treated as
absent and never printed or passed on. A read that fails, cannot be parsed, or
whose `signalAt` is missing or older than 15 minutes is no signal: every rerun
goes ahead, and the callers print UNREADABLE_LINE. Freshness is judged by
`signalAt`, not `checkedAt` (a round that fails to read moves
`checkedAt` on, `signalAt` stays at the last round that read everything).

Each successful read is written to the incident history
`state_dir()/ci-signal-history.json` (shared by every project on this machine,
kept 14 days) so #1521 can ask afterwards whether a job's run time overlapped
an incident: `in_incident(scope, start, end)`.

    cisignal.py      # one line per host, lit pool, the other pools, and app
"""
from __future__ import annotations

import fcntl
import json
import os
import re
import sys
import time
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterable

CONFIG_ENV = "LEAD_CI_SIGNAL_CONFIG"
HISTORY_FILE = "ci-signal-history.json"
HISTORY_LOCK = "ci-signal-history.lock"
UNREADABLE_LINE = "事故信号读不到，按无事故处理"
NO_INCIDENT = "无事故"
OTHER_POOLS_LINE = "其余池：无事故"

KINDS = frozenset({"offline", "vcpu-wait", "memory-wait", "swap", "oom", "app-quota"})
NAME = re.compile(r"[A-Za-z0-9._-]{1,40}")
# A job counts as failed when `gh run rerun --failed` would run it again.
FAILED_CONCLUSIONS = frozenset({"failure", "timed_out", "cancelled", "startup_failure"})

STALE_AFTER = timedelta(minutes=15)
CACHE_SECONDS = 60.0
FETCH_TIMEOUT = 10.0
# The endpoint sits behind Cloudflare, which refuses the default "Python-urllib/3.x"
# User-Agent with 403 (#2145). Name only the tool and its version.
USER_AGENT = "lead-cisignal/1"
# The lights' debounce (#1520): offline and quota lights
# come on only after 2 rounds (10 minutes) in a row, so an incident starts
# about 10 minutes before the light's `since`.
INCIDENT_LEAD_IN = timedelta(minutes=10)
# A light read again within 15 minutes was watched all along; a longer gap
# between `last_seen` and `to` is no evidence, so the incident ends at `last_seen`.
WATCHED_GAP = timedelta(minutes=15)
KEEP_HISTORY = timedelta(days=14)

Signal = dict[str, Any]

# (monotonic time of the read, the filtered answer or None)
_cache: tuple[float, Signal | None] | None = None


# --- paths ------------------------------------------------------------------


def config_path() -> Path:
    env_path = os.environ.get(CONFIG_ENV)
    if env_path:
        return Path(env_path)
    return Path.home() / ".config" / "lead" / "ci-signal.json"


def configured() -> bool:
    """True when this machine has a config file, so a failed read is worth a line."""
    return config_path().is_file()


def state_dir() -> Path:
    env_dir = os.environ.get("LEAD_STATE_DIR")
    if env_dir:
        return Path(env_dir)
    return Path.home() / ".local" / "state" / "lead"


def history_path() -> Path:
    return state_dir() / HISTORY_FILE


# --- times ------------------------------------------------------------------


def parse_time(value: Any) -> datetime | None:
    """An ISO 8601 time (with `Z` or an offset; none means UTC), or a datetime."""
    if isinstance(value, datetime):
        moment = value
    elif isinstance(value, str) and value:
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
    else:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


def format_time(moment: datetime) -> str:
    """The endpoint's own way of writing a time: UTC, milliseconds, `Z`."""
    moment = moment.astimezone(timezone.utc)
    return moment.strftime("%Y-%m-%dT%H:%M:%S.") + f"{moment.microsecond // 1000:03d}Z"


# --- reading the endpoint ---------------------------------------------------


def _valid_scope(scope: Any) -> bool:
    if scope == "app":
        return True
    if not isinstance(scope, str):
        return False
    kind, sep, name = scope.partition(":")
    return bool(sep) and kind in ("pool", "host") and NAME.fullmatch(name) is not None


def _filter(doc: Any) -> Signal | None:
    """Keep only the whitelisted fields; None when the answer is not a usable signal."""
    if not isinstance(doc, dict):
        return None
    signal_at = parse_time(doc.get("signalAt"))
    if signal_at is None:
        return None
    lights: list[dict[str, Any]] = []
    seen: set[tuple[str, str, Any]] = set()
    raw_lights = doc.get("lights")
    for item in raw_lights if isinstance(raw_lights, list) else []:
        if not isinstance(item, dict):
            continue
        scope, kind = item.get("scope"), item.get("kind")
        if not _valid_scope(scope) or not isinstance(kind, str) or kind not in KINDS:
            continue
        since = parse_time(item.get("since"))
        light = {"scope": scope, "kind": kind, "since": format_time(since) if since else None}
        key = (scope, kind, light["since"])
        if key not in seen:
            seen.add(key)
            lights.append(light)
    hosts: dict[str, list[str]] = {}
    raw_hosts = doc.get("hosts")
    for name, prefixes in (raw_hosts.items() if isinstance(raw_hosts, dict) else []):
        if not isinstance(name, str) or NAME.fullmatch(name) is None or not isinstance(prefixes, list):
            continue
        hosts[name] = [p for p in prefixes if isinstance(p, str) and NAME.fullmatch(p) is not None]
    return {"signalAt": format_time(signal_at), "lights": lights, "hosts": hosts}


def _fetch() -> Signal | None:
    """One read of the endpoint the config names, filtered; None when it cannot be used."""
    try:
        config = json.loads(config_path().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None
    url = config.get("url") if isinstance(config, dict) else None
    if not isinstance(url, str) or not url.startswith(("https://", "http://", "file://")):
        return None
    try:
        request = urllib.request.Request(
            url, headers={"Accept": "application/json", "User-Agent": USER_AGENT}
        )
        with urllib.request.urlopen(request, timeout=FETCH_TIMEOUT) as response:
            body = response.read(1_000_000)
        doc = json.loads(body.decode("utf-8"))
    except Exception:  # any failure to read or parse is "no signal"
        return None
    return _filter(doc)


def clear_cache() -> None:
    global _cache
    _cache = None


def _is_fresh(signal: Signal, now: datetime) -> bool:
    signal_at = parse_time(signal.get("signalAt"))
    return signal_at is not None and now - signal_at <= STALE_AFTER


def read_signal(now: datetime | None = None) -> Signal | None:
    """The current lights, or None when there is no usable signal.

    A read is reused for CACHE_SECONDS within this process. Freshness is judged
    at `now` (the moment of use), not when the read was cached. A fresh read is
    written to the incident history.
    """
    global _cache
    moment = parse_time(now) if now is not None else datetime.now(timezone.utc)
    if moment is None:
        moment = datetime.now(timezone.utc)
    if _cache is not None and time.monotonic() - _cache[0] < CACHE_SECONDS:
        signal = _cache[1]
    else:
        signal = _fetch()
        _cache = (time.monotonic(), signal)
        if signal is not None and _is_fresh(signal, moment):
            try:
                record_history(signal)
            except OSError:
                pass
    if signal is None or not _is_fresh(signal, moment):
        return None
    return json.loads(json.dumps(signal))


# --- matching failed jobs to lights -----------------------------------------


def host_of(runner_name: Any, hosts: dict[str, list[str]]) -> str | None:
    """The machine whose prefix the runner name starts with (longest prefix wins).

    A prefix matches when `-` follows it or it is the whole name.
    """
    if not isinstance(runner_name, str) or not runner_name:
        return None
    best: tuple[int, str] | None = None
    for host, prefixes in hosts.items():
        for prefix in prefixes:
            if runner_name == prefix or runner_name.startswith(prefix + "-"):
                if best is None or len(prefix) > best[0]:
                    best = (len(prefix), host)
    return best[1] if best else None


def light_for_jobs(signal: Signal, jobs: Iterable[Any]) -> dict[str, Any] | None:
    """The lit light one of these failed jobs ran under, or None."""
    lit: dict[str, dict[str, Any]] = {}
    for light in signal.get("lights", []):
        lit.setdefault(light["scope"], light)
    if "app" in lit:
        return lit["app"]
    for job in jobs:
        if not isinstance(job, dict) or job.get("conclusion") not in FAILED_CONCLUSIONS:
            continue
        labels = job.get("labels")
        for label in labels if isinstance(labels, list) else []:
            if isinstance(label, str) and NAME.fullmatch(label) and f"pool:{label}" in lit:
                return lit[f"pool:{label}"]
        host = host_of(job.get("runner_name"), signal.get("hosts", {}))
        if host is not None and f"host:{host}" in lit:
            return lit[f"host:{host}"]
    return None


JobsReader = Callable[[int, int], "list[dict[str, Any]] | None"]


def light_for_runs(
    runs: Iterable[tuple[int, int]],
    read_jobs: JobsReader,
    log: Callable[[str], None] = print,
) -> dict[str, Any] | None:
    """The lit light that holds a commit whose failed runs are `runs`, or None.

    `runs` are (run id, attempt); `read_jobs(run, attempt)` gives that attempt's
    jobs with `conclusion`, `labels` and `runner_name`, or None when they cannot
    be read. `app` holds every run without reading jobs; jobs are read only
    when a `pool:` or `host:` light is on. Every way of not knowing lets the
    rerun go ahead, with one line through `log`.
    """
    signal = read_signal()
    if signal is None:
        if configured():
            log(UNREADABLE_LINE)
        return None
    lights = signal["lights"]
    if not lights:
        return None
    if any(light["scope"] == "app" for light in lights):
        return light_for_jobs(signal, [])
    if not any(light["scope"].startswith(("pool:", "host:")) for light in lights):
        return None
    for run_id, attempt in runs:
        jobs = read_jobs(run_id, attempt)
        if jobs is None:
            log(f"读不到 run {run_id} 的任务列表，对不上事故灯，这个 run 按无事故处理")
            continue
        light = light_for_jobs(signal, jobs)
        if light is not None:
            return light
    return None


def describe(light: dict[str, Any]) -> str:
    """`<scope> <kind>`: the only words of a light that are ever printed."""
    return f"{light['scope']} {light['kind']}"


# --- the incident history ---------------------------------------------------


def _read_history_file(path: Path) -> list[dict[str, Any]]:
    try:
        parsed = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return []
    return [entry for entry in parsed if isinstance(entry, dict)] if isinstance(parsed, list) else []


def _entry_end(entry: dict[str, Any]) -> datetime | None:
    return parse_time(entry.get("to")) or parse_time(entry.get("last_seen"))


def record_history(signal: Signal, now: datetime | None = None) -> None:
    """Write what one fresh read saw into the history, under its lock.

    Each lit light is one entry per (scope, kind, since): `last_seen` is the
    last read's `signalAt` that showed it, `to` the first read's `signalAt`
    that no longer did. A light seen again with a new `since` is a new entry;
    the old one is closed by the same rule.
    """
    signal_at = parse_time(signal.get("signalAt"))
    if signal_at is None:
        return
    moment = now or datetime.now(timezone.utc)
    directory = state_dir()
    directory.mkdir(parents=True, exist_ok=True)
    path = directory / HISTORY_FILE
    fd = os.open(directory / HISTORY_LOCK, os.O_RDWR | os.O_CREAT, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        entries = _read_history_file(path)
        stamp = format_time(signal_at)
        lit: set[tuple[str, str, str]] = set()
        for light in signal.get("lights", []):
            if not light.get("since"):
                continue  # nothing to tell this incident from the next one by
            key = (light["scope"], light["kind"], light["since"])
            lit.add(key)
            entry = next((e for e in entries if (e.get("scope"), e.get("kind"), e.get("since")) == key), None)
            if entry is None:
                entries.append({"scope": key[0], "kind": key[1], "since": key[2], "last_seen": stamp})
                continue
            last_seen = parse_time(entry.get("last_seen"))
            if last_seen is None or signal_at > last_seen:
                entry["last_seen"] = stamp
            closed = parse_time(entry.get("to"))
            if closed is not None and signal_at > closed:
                entry.pop("to", None)  # lit again with the same since: the incident had not ended
        for entry in entries:
            key = (entry.get("scope"), entry.get("kind"), entry.get("since"))
            if key in lit or entry.get("to"):
                continue
            last_seen = parse_time(entry.get("last_seen"))
            if last_seen is None or signal_at > last_seen:
                entry["to"] = stamp
        kept = []
        for entry in entries:
            end = _entry_end(entry)
            if end is not None and moment - end <= KEEP_HISTORY:
                kept.append({k: entry[k] for k in ("scope", "kind", "since", "last_seen", "to") if entry.get(k)})
        temporary = directory / f"{HISTORY_FILE}.tmp"
        temporary.write_text(json.dumps(kept, indent=2) + "\n", encoding="utf-8")
        os.replace(temporary, path)
    finally:
        fcntl.flock(fd, fcntl.LOCK_UN)
        os.close(fd)


def incident_span(entry: dict[str, Any]) -> tuple[datetime, datetime] | None:
    """(start, end) of one history entry, or None when it cannot be read.

    Start is `since` less INCIDENT_LEAD_IN. End is `to` when it came within
    WATCHED_GAP of `last_seen`; otherwise (a long unwatched gap, or no `to`)
    only `last_seen`.
    """
    since = parse_time(entry.get("since"))
    last_seen = parse_time(entry.get("last_seen"))
    if since is None or last_seen is None:
        return None
    end = last_seen
    closed = parse_time(entry.get("to"))
    if closed is not None and closed - last_seen <= WATCHED_GAP:
        end = closed
    return since - INCIDENT_LEAD_IN, end


def in_incident(scope: str, start: Any, end: Any) -> bool:
    """True when [start, end] overlaps an incident of `scope` in the history.

    start and end are datetimes (or ISO strings), e.g. a failed job's
    `started_at` and `completed_at`. When the scope has an entry that is not
    closed yet, the endpoint is read once first to bring the history up to date.
    """
    begin, finish = parse_time(start), parse_time(end)
    if begin is None or finish is None:
        return False
    path = history_path()
    if any(e.get("scope") == scope and not e.get("to") for e in _read_history_file(path)):
        read_signal()
    for entry in _read_history_file(path):
        if entry.get("scope") != scope:
            continue
        span = incident_span(entry)
        if span is not None and begin <= span[1] and finish >= span[0]:
            return True
    return False


# --- command line -----------------------------------------------------------


def status_lines(signal: Signal | None) -> list[str]:
    """What `cisignal.py` prints: hosts, lit pools, the other pools, app."""
    if signal is None:
        return [UNREADABLE_LINE]
    by_scope: dict[str, list[str]] = {}
    for light in signal["lights"]:
        kinds = by_scope.setdefault(light["scope"], [])
        if light["kind"] not in kinds:
            kinds.append(light["kind"])

    def line(name: str, scope: str) -> str:
        kinds = by_scope.get(scope)
        return f"{name}：{'、'.join(kinds) if kinds else NO_INCIDENT}"

    hosts = list(signal["hosts"])
    hosts += [s.split(":", 1)[1] for s in by_scope if s.startswith("host:") and s.split(":", 1)[1] not in hosts]
    lines = [line(host, f"host:{host}") for host in hosts]
    lines += [line(scope, scope) for scope in by_scope if scope.startswith("pool:")]
    lines.append(OTHER_POOLS_LINE)
    lines.append(line("app", "app"))
    return lines


def main(argv: list[str] | None = None) -> int:
    args = sys.argv[1:] if argv is None else argv
    if args:
        sys.stderr.write("usage: cisignal.py  (no arguments)\n")
        return 2
    for text in status_lines(read_signal()):
        print(text)
    return 0


if __name__ == "__main__":
    sys.exit(main())
