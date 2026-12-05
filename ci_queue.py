"""GitHub Actions queue of the self-hosted runners behind this board's projects.

A background thread reads the org's runners and, for every repository of the board's projects, the recent runs with
their jobs. A job belongs to the pool of the runner that runs it, or else of the runners that carry all the labels it
asks for (the rule GitHub routes by). The result is served by /api/ci, each job linked back to its issue, PR and
worker windows (link_runs). It only reads: nothing here triggers, cancels or reruns a run, and no link asks GitHub.

Every request sends the ETag of its last answer. GitHub answers an unchanged resource with
304, and a 304 does not count against the rate limit. See docs/design/backend.md.
"""

import json
import logging
import os
import re
import subprocess
import sys
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path

import infer
from orc.base import github
import common.beats as beats
from common import lead_paths
from watcher import BRANCH_NUM

LOG = logging.getLogger(__name__)
FAST_SECONDS = 30        # the page is open (viewed within VIEW_SECONDS)
SLOW_SECONDS = 120       # the wait after a failed pass
IDLE_SECONDS = 600       # nobody looking (not viewed within VIEW_SECONDS)
VIEW_SECONDS = 90        # the page counts as open this long after its last /api/ci read
REPO_RETRY_SECONDS = 5   # the wait while the board does not know its repositories yet
RUN_LIMIT = 20           # runs read per repository, newest first
# read on their own when a repository has more runs than RUN_LIMIT; waiting (an approval) can last for hours (#582)
LIVE_RUN_STATUSES = ("in_progress", "queued", "waiting")
LIVE_RUN_PAGES = 5       # pages of 100 runs of one status read at most
FINISHED_RUNS = 10       # finished runs, across all repositories, whose jobs are read
RECENT_JOBS = 10         # finished jobs shown under "recent"
JOB_PAGES = 5            # pages of 100 jobs read for one run at most
JOBLESS_SKIP_SECONDS = 86400  # an unchanged run with no jobs this old is no longer asked for its jobs
STUCK_SECONDS = 600      # a queued run with no job this old is stuck: a normal run has its jobs in seconds (#582)
STUCK_RECHECK_SECONDS = 600  # an unchanged stuck run is asked for its jobs this often, not every pass
REPO_KEEP_SECONDS = 7 * 86400  # a repository whose workspace was closed is still read this long (#582)
REPO_GONE_PASSES = 3     # ... unless GitHub answers 404 for it this many passes in a row (#589, QA #587 2.6)
REPO_SAVE_SECONDS = 600  # the last-open times on disk are brought up to date this often
LIMIT_BASE_SECONDS = 60  # the wait after a rate limit that names no time; doubled while limits repeat
LIMIT_MAX_SECONDS = 960
WORKERS = 6              # reads in flight at once
GH_TIMEOUT = 30
VAULT_PROJECT = "orcboard"
VAULT_ENV = "production"
VAULT_KEY = "GITHUB_RUNNERS_READ_TOKEN"
_VAULT_STRIP_ENV = frozenset({"CF_ACCESS_CLIENT_ID", "CF_ACCESS_CLIENT_SECRET", "VAULT_TOKEN", "VAULT_ADDR"})
SLUG = re.compile(r"[\w.-]+/[\w.-]+")
ORG_NAME = re.compile(r"[A-Za-z0-9](?:-?[A-Za-z0-9]){0,38}")  # what GitHub accepts as an organization name
# Pools are the groups of runners that share a distinctive label. Which labels name a pool or a machine, what the page
# calls them and in which order is the settings file's (#2757): {"pools": [{"label", "name"}], "machines": [...]}. A
# runner with no label of "pools" makes a pool of its own, named by its other labels; one with no label of "machines"
# is counted under OTHER_MACHINE. "org" is the organization whose runners are read; without it they are not asked for.
POOLS_CONFIG_PATH = "~/.config/orcboard/ci-pools.json"
OTHER_MACHINE = "其他机器"
GENERIC_LABELS = frozenset({"self-hosted", "linux", "macos", "windows", "x64", "arm64", "arm"})
HOSTED = "hosted"  # GitHub-hosted runners: not in the queue, shown under "recent" only
OTHER = "other"    # self-hosted jobs that no listed runner can take
HOSTED_PREFIXES = ("ubuntu-", "macos-", "windows-")
EMPTY_COUNTS = {"total": 0, "busy": 0, "offline": 0}
VIEW_FIELDS = (
    "repo", "run_id", "job_id", "workflow", "job", "branch", "event", "title", "html_url",
    "status", "conclusion", "created_at", "started_at", "completed_at", "runner_name", "labels",
)


class CIError(Exception):
    """A read that failed. retry_at is set when GitHub's rate limit says when to try again."""

    def __init__(self, message, status=None, retry_at=None):
        super().__init__(message)
        self.status = status
        self.retry_at = retry_at


@dataclass
class Reply:
    status: int | None
    etag: str | None
    body: str
    retry_at: float | None
    detail: str  # the first line gh printed on stderr, redacted; "" when there is none


def parse_gh_api(stdout, stderr, now):
    """Split the output of `gh api -i` into a Reply.

    gh exits 1 on a 304 and on every 4xx and 5xx, so the exit code is not used. The status is
    the HTTP line in stdout, or the "(HTTP 404)" that gh prints on stderr when there is no HTTP line.
    """
    text = (stdout or "").replace("\r\n", "\n")
    status, headers, body = None, {}, ""
    if text.startswith("HTTP/"):
        head, _, body = text.partition("\n\n")
        found = re.match(r"HTTP/\S+ (\d{3})", head)
        status = int(found.group(1)) if found else None
        for line in head.split("\n")[1:]:
            name, colon, value = line.partition(":")
            if colon:
                headers[name.strip().lower()] = value.strip()
    err = stderr or ""
    if status is None:
        found = re.search(r"HTTP (\d{3})", err)
        status = int(found.group(1)) if found else None
    first = next((line.strip() for line in err.splitlines() if line.strip()), "")
    retry_at = None
    if status in (403, 429) and _limited(status, headers, body + err):
        retry_at = _retry_at(headers, now)
    return Reply(status, headers.get("etag"), body, retry_at, infer.redact(first))


def _limited(status, headers, text):
    if status == 429:
        return True
    return status == 403 and (headers.get("x-ratelimit-remaining") == "0" or "rate limit" in text.lower())


def _retry_at(headers, now):
    """When a rate-limited read may be tried again. With no header, at least a minute (GitHub's advice)."""
    if headers.get("retry-after", "").isdigit():
        return now + int(headers["retry-after"])
    if headers.get("x-ratelimit-reset", "").isdigit():
        return max(float(headers["x-ratelimit-reset"]), now)
    return now + LIMIT_BASE_SECONDS


def _epoch(text):
    """A GitHub timestamp (2026-01-05T09:00:00Z) as epoch seconds, or None."""
    if not text:
        return None
    try:
        return datetime.strptime(text, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()
    except (TypeError, ValueError):
        return None


def _label_names(labels):
    """Label names. GitHub sends a job's labels as strings and a runner's as objects with a name."""
    names = []
    for label in labels or []:
        name = label.get("name") if isinstance(label, dict) else label
        if isinstance(name, str) and name:
            names.append(name)
    return names


def _named_labels(entries):
    """{lower-case label: name} in the file's order. An entry without a label is left out; one without a name is
    called by its label."""
    named = {}
    for entry in entries if isinstance(entries, list) else []:
        label = entry.get("label") if isinstance(entry, dict) else None
        if not isinstance(label, str) or not label.strip():
            continue
        name = entry.get("name")
        label = label.strip()
        named.setdefault(label.lower(), name.strip() if isinstance(name, str) and name.strip() else label)
    return named


@dataclass(frozen=True)
class PoolNames:
    """The labels the settings file names, in its order; both empty when there is no usable file."""
    pools: dict = field(default_factory=dict)     # label -> the pool's name on the page
    machines: dict = field(default_factory=dict)  # label -> the machine's name on the page

    def machine_order(self, name):
        """Where a machine stands in its pool: the file's order, then OTHER_MACHINE."""
        names = list(self.machines.values())
        return names.index(name) if name in names else len(names)


def _read_settings():
    """The settings file as it is now; {} when there is no usable one. Read at each use, like direct.json: a change
    shows after the next pass."""
    try:
        raw = json.loads(Path(POOLS_CONFIG_PATH).expanduser().read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    return raw if isinstance(raw, dict) else {}


def read_pool_names():
    raw = _read_settings()
    return PoolNames(_named_labels(raw.get("pools")), _named_labels(raw.get("machines")))


def read_org():
    """The organization whose runners are read, or None when the settings name none or not a valid one."""
    org = _read_settings().get("org")
    return org if isinstance(org, str) and ORG_NAME.fullmatch(org) else None


def runner_pool_key(labels, names):
    """The pool a runner belongs to: the first pool label of the settings it carries, else its own labels joined."""
    carried = {name.lower() for name in _label_names(labels)}
    for key in names.pools:
        if key in carried:
            return key
    own = sorted(carried - GENERIC_LABELS)
    return "+".join(own) if own else "self-hosted"


def runner_machine_name(labels, names):
    """The machine a runner sits on, from its labels; OTHER_MACHINE when the settings name none of them."""
    carried = {name.lower() for name in _label_names(labels)}
    for key, name in names.machines.items():
        if key in carried:
            return name
    return OTHER_MACHINE


def _add_runner_count(entry, busy, online):
    entry["total"] += 1
    entry["busy"] += 1 if busy else 0
    entry["offline"] += 0 if online else 1


@dataclass
class Pools:
    """The pools as the runner list shows them: counts per pool, counts per machine in each pool, each runner's pool,
    each runner's labels, and the names the settings gave when the list was read."""
    counts: dict = field(default_factory=dict)       # pool key -> {"total", "busy", "offline"}
    machines: dict = field(default_factory=dict)     # pool key -> {machine name -> {"total", "busy", "offline"}}
    by_runner: dict = field(default_factory=dict)    # runner name -> pool key
    label_sets: list = field(default_factory=list)   # (pool key, frozenset of lower-case labels), one per runner
    names: PoolNames = field(default_factory=read_pool_names)

    def keys(self):
        """Pool keys in page order: the named pools, then the others by name."""
        return list(self.names.pools) + sorted(set(self.counts) - set(self.names.pools))


def pools_from_runners(runners):
    pools = Pools()
    for runner in runners:
        if not isinstance(runner, dict):
            continue
        labels = runner.get("labels")
        key = runner_pool_key(labels, pools.names)
        busy = bool(runner.get("busy"))
        online = runner.get("status") == "online"
        _add_runner_count(pools.counts.setdefault(key, dict(EMPTY_COUNTS)), busy, online)
        machine = runner_machine_name(labels, pools.names)
        by_machine = pools.machines.setdefault(key, {})
        _add_runner_count(by_machine.setdefault(machine, dict(EMPTY_COUNTS)), busy, online)
        if isinstance(runner.get("name"), str):
            pools.by_runner[runner["name"]] = key
        pools.label_sets.append((key, frozenset(n.lower() for n in _label_names(labels))))
    order = {key: i for i, key in enumerate(pools.keys())}
    pools.label_sets.sort(key=lambda pair: order[pair[0]])
    return pools


def pool_of(labels, runner_name=None, pools=None):
    """The pool a job runs or waits in. The runner it runs on decides; else the first pool with a runner that carries
    every label the job asks for (GitHub's routing rule); else hosted for a GitHub-hosted label, else other."""
    pools = pools or Pools()
    if runner_name and runner_name in pools.by_runner:
        return pools.by_runner[runner_name]
    wanted = {name.lower() for name in _label_names(labels)}
    if wanted:
        for key, carried in pools.label_sets:
            if wanted <= carried:
                return key
    if not pools.label_sets:  # the runner list was never read: a job that names a pool's label waits there (#582)
        for key in pools.names.pools:
            if key in wanted:
                return key
    if any(name.startswith(HOSTED_PREFIXES) for name in wanted):
        return HOSTED
    return OTHER


def _busy_gap(pools, tasks):
    """Per pool, the busy runners that no listed running job accounts for."""
    running = {}
    for task in tasks:
        if _group(task["status"]) == "running":
            key = pool_of(task["labels"], task["runner_name"], pools)
            running[key] = running.get(key, 0) + 1
    return {key: c["busy"] - running.get(key, 0) for key, c in pools.counts.items() if c["busy"] > running.get(key, 0)}


LIVE_GROUPS = ("running", "queued", "pending", "waiting")


def _group(status):
    """A job's status as the page groups it: running, done, waiting (for an approval), pending (for the last run of
    the same concurrency group to end, often but not always of the same branch; #582, #589), or queued (queued,
    requested)."""
    if status == "in_progress":
        return "running"
    if status == "completed":
        return "done"
    if status in ("waiting", "pending"):
        return status
    return "queued"


def jobless_kind(task, now):
    """What a run with no job is waiting for: pending (the last run of its concurrency group), stuck (queued or
    requested past STUCK_SECONDS, which GitHub left behind and will not start; #589, QA #587 2.8: requested lasts
    seconds), else starting (its jobs are on the way)."""
    if task.get("status") == "pending":
        return "pending"
    created = _epoch(task.get("created_at"))
    if task.get("status") in ("queued", "requested") and created is not None and now - created >= STUCK_SECONDS:
        return "stuck"
    return "starting"


def _task(slug, run, job):
    return {
        "repo": slug,
        "run_id": run["id"],
        "job_id": job.get("id"),
        "workflow": run.get("name"),
        "job": job.get("name"),
        "branch": run.get("head_branch"),
        "event": run.get("event"),
        "title": run.get("display_title"),
        "html_url": job.get("html_url") or run.get("html_url"),
        "status": job.get("status"),
        "conclusion": job.get("conclusion"),
        "created_at": job.get("created_at"),
        "started_at": job.get("started_at"),
        "completed_at": job.get("completed_at"),
        "runner_name": job.get("runner_name") or None,
        "labels": _label_names(job.get("labels")),
    }


def _run_task(slug, run):
    """A run GitHub lists as not finished but that has no job yet: shown as a run waiting for its jobs."""
    return {
        "repo": slug, "run_id": run["id"], "job_id": None, "workflow": run.get("name"), "job": None,
        "branch": run.get("head_branch"), "event": run.get("event"), "title": run.get("display_title"),
        "html_url": run.get("html_url"), "status": run.get("status"), "conclusion": None,
        "created_at": run.get("created_at"), "started_at": None, "completed_at": None,
        "runner_name": None, "labels": [], "updated_at": run.get("updated_at"),
    }


def _seconds(value):
    return None if value is None else max(0, int(value))


def _no_calls():
    """How one pass's GitHub answers went: 200s count against the rate limit, 304s do not (#1274)."""
    return {"200": 0, "304": 0, "other": 0}


def _view(task, now, pool=None):
    """One job as the API returns it. Waiting and running time are counted from now for live jobs."""
    created, started, completed = _epoch(task["created_at"]), _epoch(task["started_at"]), _epoch(task["completed_at"])
    group = _group(task["status"])
    waiting = running = None
    if group in ("queued", "pending", "waiting"):
        waiting = now - created if created else None
    elif group == "running":
        waiting = started - created if created and started else None
        running = now - started if started else None
    else:
        waiting = started - created if created and started else None
        running = completed - started if completed and started else None
    view = {name: task.get(name) for name in VIEW_FIELDS}
    view["pool"] = pool
    view["waiting_seconds"] = _seconds(waiting)
    view["running_seconds"] = _seconds(running)
    return view


def _short(slug):
    return slug.split("/")[-1]


class CIQueue(threading.Thread):
    """Keeps the last good runner and job data, and reads GitHub again on the fast, slow or idle interval."""

    def __init__(self, repos, gh=None, store=None, workers=WORKERS, runner_token=None):
        super().__init__(daemon=True, name="ci-queue")
        # callable: the "owner/name" slugs of the board's repositories, or None while the board does not know them
        self._repos = repos
        # callable: args without leading "gh" -> (returncode, stdout, stderr)
        self._gh = gh or _run_gh
        self._runner_token_fn = runner_token or _read_runner_token
        self._runner_token = None
        self._store = Path(store) if store else None  # where the last known repository list is kept across restarts
        self._workers = max(1, workers)
        # Scanner-thread state. Only scan_once touches it (reads in flight touch _cache under _cache_lock).
        self._cache_lock = threading.Lock()
        self._cache = {}       # API path -> (ETag, parsed body)
        self._used = set()     # paths read in the current pass
        self._repo_open_at = self._load_repos()  # slug -> when its workspace was last open (None: not known yet)
        self._repo_saved = (None, 0.0)  # (the slugs, when) last written to the store
        self._open = None       # the board's own repositories at the last pass; None while it does not know them
        # (slug, run id) -> (status, updated_at, when its jobs were last asked) of live runs that had no job (#582)
        self._jobless_seen = {}
        self._finished_jobs = {}  # (slug, run id) -> (updated_at, jobs) of completed runs read in the last pass
        self._gap_prev = {}    # pool key -> busy runners no listed job explained, at the last pass
        self._gone = {}        # slug -> passes in a row a closed workspace's repository was a 404 (#589)
        self._blocked_until = 0.0
        self._limit_streak = 0
        self._next_at = 0.0
        self._last_start = 0.0
        self._viewed_at = None  # set by snapshot(viewed=True), from the request threads
        self._pass_calls = _no_calls()  # answers of the pass being read, counted under _cache_lock
        self._last_calls = _no_calls()  # answers of the last finished pass, shown on the page
        # Shared with snapshot(); guarded by _state_lock, never held during a GitHub read.
        self._state_lock = threading.Lock()
        self._pools = Pools()
        self._repo_tasks = {}    # slug -> [task]
        self._repo_jobless = {}  # slug -> [run task]
        self._repo_good_at = {}  # slug -> when its last good read started
        self._runners_good_at = None
        self._untracked = {}     # pool key -> busy runners unexplained two passes in a row (#582)
        self._repo_view = []     # [{"repo", "open", "until"}]: the repositories this pass reads
        self._failed = []        # [{"name", "repo", "error", "last_good_at"}] of the last pass
        self._checked_at = None
        self._stale = False
        self._error = ""
        self._all_failed = False
        self._limited_until = None
        self._waiting_repos = False
        self._scanning_since = None
        self._interval = SLOW_SECONDS

    # -- the thread ---------------------------------------------------------------------------------------------

    def run(self):
        while True:
            beats.begin("ci-queue")
            try:
                now = time.time()
                if self._due(now):
                    beats.step("ci-queue", "scan")
                    try:
                        self.scan_once(now)
                    except Exception as e:  # the thread must survive any bug in a pass
                        LOG.exception("CI 队列扫描出错")
                        with self._state_lock:
                            self._stale = True
                            self._error = infer.redact(f"CI 队列扫描出错：{e}")
                            self._scanning_since = None
                            self._interval = SLOW_SECONDS
                        self._next_at = time.time() + SLOW_SECONDS
            finally:
                beats.end("ci-queue")
            time.sleep(1)

    def _viewed(self, now):
        seen = self._viewed_at
        return seen is not None and now - seen <= VIEW_SECONDS

    def _due(self, now):
        """A pass is due on its interval, or sooner on the fast interval while the page is open (not while blocked)."""
        if now < self._blocked_until:
            return False
        if now >= self._next_at:
            return True
        return self._viewed(now) and now >= self._last_start + FAST_SECONDS

    # -- the page's view ----------------------------------------------------------------------------------------

    def snapshot(self, now=None, viewed=False):
        """The page's view: each pool with its runners, running, queued and waiting jobs, the runs that have no job
        yet, then the recent finished jobs; and how the last pass went. viewed marks the page as open."""
        now = time.time() if now is None else now
        if viewed:
            self._viewed_at = now
        with self._state_lock:
            pools = self._pools
            tasks = [dict(task) for found in self._repo_tasks.values() for task in found]
            jobless = [dict(task) for found in self._repo_jobless.values() for task in found]
            state = {
                "checked_at": self._checked_at,
                "stale": self._stale,
                "error": self._error,
                "all_failed": self._all_failed,
                "failed": [dict(item) for item in self._failed],
                "limited_until": self._limited_until,
                "waiting_repos": self._waiting_repos,
                "scanning_seconds": _seconds(now - self._scanning_since) if self._scanning_since else None,
                "interval_seconds": self._interval,
                "runners_known": self._runners_good_at is not None,
                "repos": [dict(item) for item in self._repo_view],
                "calls": dict(self._last_calls),
            }
            untracked = dict(self._untracked)
        placed = [(pool_of(t["labels"], t["runner_name"], pools), t) for t in tasks]
        keys = pools.keys() + sorted({key for key, _ in placed} - set(pools.keys()) - {HOSTED})
        result = []
        for key in keys:
            mine = [t for k, t in placed if k == key]
            live = {name: [t for t in mine if _group(t["status"]) == name] for name in LIVE_GROUPS}
            by_machine = pools.machines.get(key, {})
            machines = [
                {"name": name, **EMPTY_COUNTS, **by_machine[name]}
                for name in sorted(by_machine, key=pools.names.machine_order)
            ]
            counts = {**EMPTY_COUNTS, **pools.counts.get(key, {}), "machines": machines}
            entry = {"key": key, "label": pools.names.pools.get(key, key), "runners": counts}
            entry["running"] = [_view(t, now, key) for t in sorted(
                live["running"], key=lambda t: _epoch(t["started_at"]) or _epoch(t["created_at"]) or 0)]
            for name in ("queued", "pending", "waiting"):
                entry[name] = [_view(t, now, key) for t in sorted(
                    live[name], key=lambda t: (_epoch(t["created_at"]) or 0, t["job_id"] or 0))]
            # busy runners that no listed job accounts for, two passes in a row (#582: one pass can be a job that
            # ended between the runner read and the job read)
            entry["untracked_busy"] = untracked.get(key, 0)
            result.append(entry)
        finished = [(k, t) for k, t in placed if _group(t["status"]) == "done" and t["conclusion"] != "skipped"]
        finished.sort(key=lambda pair: -(_epoch(pair[1]["completed_at"]) or 0))
        recent = [_view(t, now, k) for k, t in finished[:RECENT_JOBS]]
        waiting_runs = [{**_view(t, now), "jobless_kind": jobless_kind(t, now)}
                        for t in sorted(jobless, key=lambda t: (_epoch(t["created_at"]) or 0, t["run_id"]))]
        return {**state, "pools": result, "jobless": waiting_runs, "recent": recent}

    # -- one pass -----------------------------------------------------------------------------------------------

    def scan_once(self, now):
        """One pass over GitHub. A failed read keeps what the last good pass saw for it; a pass runs only once the
        board's repositories are known, so a fresh start never reports an empty queue it has not read."""
        self._last_start = now
        if now < self._blocked_until:
            self._next_at = self._blocked_until
            return
        slugs = self._repo_list(now)
        if not slugs:
            with self._state_lock:
                self._waiting_repos = True
            self._next_at = now + REPO_RETRY_SECONDS
            return
        with self._state_lock:
            self._waiting_repos = False
            self._scanning_since = now
            self._repo_view = self._repo_scope(slugs)
        with self._cache_lock:
            self._pass_calls = _no_calls()
        self._used = set()
        try:
            pools, built, jobless, problems, missing = self._scan(now, slugs)
        except CIError as e:  # a rate limit: stop here and wait until GitHub says to try again
            self._limit_streak += 1
            backoff = min(LIMIT_MAX_SECONDS, LIMIT_BASE_SECONDS * 2 ** (self._limit_streak - 1))
            self._blocked_until = max(e.retry_at or now, now + backoff)
            with self._state_lock:  # the saved ETags stay: the paths not read this time are still good
                self._stale = True
                self._error = infer.redact(str(e))
                self._limited_until = self._blocked_until
                self._scanning_since = None
                self._interval = SLOW_SECONDS
                self._last_calls = self._finished_calls()
            self._next_at = self._blocked_until
            return
        self._limit_streak = 0
        with self._cache_lock:
            self._cache = {path: entry for path, entry in self._cache.items() if path in self._used}
        self._commit(now, slugs, pools, built, jobless, problems)
        self._drop_gone(now, slugs, missing)

    def _commit(self, now, slugs, pools, built, jobless, problems):
        """Write a finished pass: runners and jobs together, so the counts and the lists are from the same pass."""
        all_failed = len(problems) == len(slugs) + 1
        with self._state_lock:
            if pools is not None:
                self._pools = pools
                self._runners_good_at = now
            tasks = {slug: found for slug, found in self._repo_tasks.items() if slug in slugs}
            tasks.update(built)
            self._repo_tasks = tasks
            waiting = {slug: found for slug, found in self._repo_jobless.items() if slug in slugs}
            waiting.update(jobless)
            self._repo_jobless = waiting
            for slug in built:
                self._repo_good_at[slug] = now
            self._repo_good_at = {slug: at for slug, at in self._repo_good_at.items() if slug in slugs}
            self._failed = [
                {"name": "运行器列表" if name is None else _short(name), "repo": name, "error": message,
                 "last_good_at": self._runners_good_at if name is None else self._repo_good_at.get(name)}
                for name, message in problems.items()
            ]
            if not all_failed:
                self._checked_at = now
            self._stale = bool(problems)
            self._all_failed = all_failed
            self._error = infer.redact(_summary(problems))
            self._limited_until = None
            self._scanning_since = None
            gap = {} if problems else _busy_gap(self._pools, [t for found in tasks.values() for t in found])
            self._untracked = {key: min(n, self._gap_prev[key]) for key, n in gap.items() if key in self._gap_prev}
            self._gap_prev = gap
            self._last_calls = self._finished_calls()
            # Fast interval while the page is open. Nobody looking waits SLOW_SECONDS after a failed pass, else
            # IDLE_SECONDS (#2705).
            if self._viewed(now):
                interval = FAST_SECONDS
            elif problems:
                interval = SLOW_SECONDS
            else:
                interval = IDLE_SECONDS
            self._interval = interval
        LOG.info("CI 队列一轮：GitHub 200 %d 次、304 %d 次、其他 %d 次（只有 200 扣额度），下一轮 %d 秒后",
                 self._last_calls["200"], self._last_calls["304"], self._last_calls["other"], interval)
        self._next_at = now + interval

    def _finished_calls(self):
        with self._cache_lock:
            return dict(self._pass_calls)

    def _scan(self, now, slugs):
        """Read the runners and every repository's runs, then the jobs of the runs that matter.
        Returns (pools or None, {slug: [task]}, {slug: [run task]}, {slug or None: error}, {slug whose run list was a
        404}) for the repositories read."""
        problems = {}
        first = self._parallel([(None, self._runner_list, (now,))] + [(slug, self._runs_of, (slug, now)) for slug in slugs])
        pools = first.pop(None)
        if isinstance(pools, CIError):
            problems[None] = str(pools)
            pools = None
        runs, missing = {}, set()
        for slug in slugs:
            if isinstance(first[slug], CIError):
                problems[slug] = str(first[slug])
                if first[slug].status == 404:
                    missing.add(slug)
            else:
                runs[slug] = first[slug]
        wanted, jobless = [], {slug: [] for slug in runs}
        finished = []
        for slug, found in runs.items():
            for run in found:
                if run.get("status") == "completed":
                    finished.append((slug, run))
                elif self._skip_jobs(slug, run, now):
                    jobless[slug].append(_run_task(slug, run))  # unchanged and stuck: still listed, not asked this pass
                    # its ETag is kept for the recheck, which GitHub then answers with a 304 that costs nothing
                    # (#589, QA #587 2.4: dropped at the end of the pass, every recheck counted against the limit)
                    with self._cache_lock:
                        self._used.add(_jobs_path(slug, run["id"]))
                else:
                    wanted.append((slug, run))
        finished.sort(key=lambda pair: pair[1].get("updated_at") or "", reverse=True)
        built = {slug: [] for slug in runs}
        next_finished = {}
        for slug, run in finished[:FINISHED_RUNS]:
            key = (slug, run["id"])
            updated = run.get("updated_at")
            cached = self._finished_jobs.get(key)
            if updated and cached is not None and cached[0] == updated:
                next_finished[key] = cached
                built[slug].extend(_task(slug, run, job) for job in cached[1])
            else:
                wanted.append((slug, run))
        got = self._parallel([((slug, run["id"]), self._jobs_of, (slug, run["id"], now)) for slug, run in wanted])
        for slug, run in wanted:
            jobs = got[(slug, run["id"])]
            if isinstance(jobs, CIError):
                problems.setdefault(slug, str(jobs))
                continue
            if run.get("status") == "completed":
                updated = run.get("updated_at")
                if updated:
                    next_finished[(slug, run["id"])] = (updated, jobs)
            elif not jobs:
                jobless[slug].append(_run_task(slug, run))
            built[slug].extend(_task(slug, run, job) for job in jobs)
        for slug in problems:
            built.pop(slug, None)
            jobless.pop(slug, None)
        asked = {(slug, run["id"]) for slug, run in wanted}
        self._jobless_seen = {
            (slug, t["run_id"]): (t["status"], t["updated_at"],
                                  now if (slug, t["run_id"]) in asked else self._jobless_seen[(slug, t["run_id"])][2])
            for slug, found in jobless.items() for t in found
        }
        self._finished_jobs = next_finished
        return pools, built, jobless, problems, missing

    def _skip_jobs(self, slug, run, now):
        """Whether the jobs of a live run that had none last time need not be asked this pass: it has not changed
        (status, updated_at) and is past STUCK_SECONDS, and it was asked within STUCK_RECHECK_SECONDS or is more
        than a day old. A run that changes is asked at once (#582, QA 2.7: a stuck run that starts after all)."""
        seen = self._jobless_seen.get((slug, run["id"]))
        if seen is None or seen[:2] != (run.get("status"), run.get("updated_at")):
            return False
        age = now - (_epoch(run.get("created_at")) or now)
        if age < STUCK_SECONDS:
            return False
        return age > JOBLESS_SKIP_SECONDS or now - seen[2] < STUCK_RECHECK_SECONDS

    def _drop_gone(self, now, slugs, missing):
        """Stop reading a repository whose workspace is closed once GitHub has answered 404 for it REPO_GONE_PASSES
        passes in a row: deleted, renamed or out of reach, it would keep the failure banner up for the whole keep time
        (#589, QA #587 2.6). A repository of an open workspace stays, and so does every one while the board does not
        know its own."""
        opened = self._open
        closed = set() if opened is None else {slug for slug in slugs if slug not in opened}
        self._gone = {slug: self._gone.get(slug, 0) + 1 for slug in missing & closed}
        gone = [slug for slug, passes in self._gone.items() if passes >= REPO_GONE_PASSES]
        if not gone:
            return
        for slug in gone:
            self._repo_open_at.pop(slug, None)
            self._gone.pop(slug)
        self._repo_saved = (sorted(self._repo_open_at), now)
        self._save_repos()

    def _parallel(self, calls):
        """Run reads WORKERS at a time. Each key gets its answer or its CIError; a rate limit is raised once all are back."""
        results = {}
        if not calls:
            return results
        with ThreadPoolExecutor(max_workers=self._workers, thread_name_prefix="ci-read") as pool:
            futures = {key: pool.submit(read, *args) for key, read, args in calls}
            for key, future in futures.items():
                try:
                    results[key] = future.result()
                except CIError as e:
                    results[key] = e
        for value in results.values():
            if isinstance(value, CIError) and value.retry_at is not None:
                raise value
        return results

    # -- the repository list ------------------------------------------------------------------------------------

    def _repo_list(self, now):
        """The repositories to read: the board's, and those whose workspace was open in the last REPO_KEEP_SECONDS
        (#582: closing a workspace must not take its queued jobs off the page). Until the board knows its own, the
        list kept from the last run of the board. The list and when each was last open are kept on disk."""
        found = self._repos()
        current = sorted({slug for slug in found or [] if isinstance(slug, str) and SLUG.fullmatch(slug)})
        self._open = set(current) if current else None
        seen = {slug: now if at is None else at for slug, at in self._repo_open_at.items()}
        seen.update((slug, now) for slug in current)
        self._repo_open_at = {slug: at for slug, at in seen.items() if now - at <= REPO_KEEP_SECONDS}
        slugs = sorted(self._repo_open_at)
        saved, saved_at = self._repo_saved
        if slugs and (slugs != saved or (current and now - saved_at >= REPO_SAVE_SECONDS)):
            self._repo_saved = (slugs, now)
            self._save_repos()
        return slugs

    def _repo_scope(self, slugs):
        """The page's line on what it reads: each repository, whether its workspace is open (None while the board
        does not know), and until when a closed one is still read."""
        opened = self._open
        return [{"repo": slug, "open": None if opened is None else slug in opened,
                 "until": None if opened is None or slug in opened else self._repo_open_at[slug] + REPO_KEEP_SECONDS}
                for slug in slugs]

    def _load_repos(self):
        """slug -> when its workspace was last open. A list saved before #582 has no times: None, read as now."""
        if not self._store:
            return {}
        try:
            data = json.loads(self._store.read_text())
        except (OSError, ValueError):
            return {}
        if not isinstance(data, dict):
            return {}
        times = data.get("open_at") if isinstance(data.get("open_at"), dict) else {}
        return {s: (times[s] if isinstance(times.get(s), (int, float)) else None)
                for s in data.get("repos") or [] if isinstance(s, str) and SLUG.fullmatch(s)}

    def _save_repos(self):
        if not self._store:
            return
        slugs = sorted(self._repo_open_at)
        try:
            self._store.parent.mkdir(parents=True, exist_ok=True)
            tmp = self._store.with_suffix(".tmp")
            tmp.write_text(json.dumps({"repos": slugs, "open_at": self._repo_open_at}, ensure_ascii=False))
            os.replace(tmp, self._store)
        except OSError:
            LOG.exception("CI 队列的仓库名单保存失败")

    # -- reads --------------------------------------------------------------------------------------------------

    def _get_runner_token(self):
        with self._cache_lock:
            token = self._runner_token
        if token is not None:
            return token
        found = self._runner_token_fn()
        if not isinstance(found, str) or not found:
            return None
        with self._cache_lock:
            self._runner_token = found
        return found

    def _runner_list(self, now):
        org = read_org()
        if org is None:
            raise CIError("没有设置组织名")
        token = self._get_runner_token()
        env = {"GH_TOKEN": token} if token else None
        try:
            data = self._get(f"orgs/{org}/actions/runners?per_page=100", now, env=env)
        except CIError as e:
            if token is not None and e.status == 401:
                with self._cache_lock:
                    if self._runner_token == token:
                        self._runner_token = None
                raise CIError("读运行器的钥匙无效或已过期", status=401) from None
            if token is None and e.status == 403 and e.retry_at is None:
                raise CIError("看板没有读运行器的钥匙", status=403) from None
            raise
        runners = data.get("runners") if isinstance(data, dict) else None
        if not isinstance(runners, list) or data.get("total_count", 0) > len(runners):
            raise CIError("运行器超过一页，这次未统计")
        return pools_from_runners(runners)

    def _run_page(self, path, now):
        data = self._get(path, now)
        runs = data.get("workflow_runs") if isinstance(data, dict) else None
        if not isinstance(runs, list):
            raise CIError("运行列表的格式不对")
        total = data.get("total_count")
        found = [run for run in runs if isinstance(run, dict) and isinstance(run.get("id"), int)]
        return found, len(runs), (total if isinstance(total, int) else len(runs))

    def _runs_of(self, slug, now):
        """The newest runs, plus every run still in progress, queued or waiting for an approval when there are older
        runs than one page. A status list longer than 100 is read page by page (#582, QA 2.5)."""
        found, count, total = self._run_page(f"repos/{slug}/actions/runs?per_page={RUN_LIMIT}", now)
        runs = {run["id"]: run for run in found}
        if total <= count:
            return list(runs.values())
        for status in LIVE_RUN_STATUSES:
            page, read = 1, 0
            while True:
                path = f"repos/{slug}/actions/runs?status={status}&per_page=100" + (f"&page={page}" if page > 1 else "")
                live, count, total = self._run_page(path, now)
                for run in live:
                    known = runs.get(run["id"])
                    if known is None or (run.get("updated_at") or "") > (known.get("updated_at") or ""):
                        runs[run["id"]] = run
                read += count
                if read >= total or not count:
                    break
                if page >= LIVE_RUN_PAGES:
                    raise CIError(f"状态为 {status} 的运行超过 {LIVE_RUN_PAGES * 100} 个，这次未读完")
                page += 1
        return list(runs.values())

    def _jobs_of(self, slug, run_id, now):
        """All jobs of a run, a page of 100 at a time, up to JOB_PAGES pages."""
        jobs, page = [], 1
        while True:
            path = _jobs_path(slug, run_id, page)
            data = self._get(path, now)
            found = data.get("jobs") if isinstance(data, dict) else None
            if not isinstance(found, list):
                raise CIError("任务列表的格式不对")
            jobs += [job for job in found if isinstance(job, dict)]
            total = data.get("total_count")
            if not isinstance(total, int) or len(jobs) >= total or not found:
                return jobs
            if page >= JOB_PAGES:
                raise CIError(f"一个运行的任务超过 {JOB_PAGES * 100} 个，这次未读完")
            page += 1

    def _get(self, path, now, env=None):
        """GET one API path with the saved ETag. A 304 answer returns the saved body."""
        with self._cache_lock:
            self._used.add(path)
            etag, saved = self._cache.get(path, (None, None))
        args = ["api", "-i"]
        if etag:
            args += ["-H", f"If-None-Match: {etag}"]
        args.append(path)
        _, out, err = self._gh(args, env=env) if env else self._gh(args)
        reply = parse_gh_api(out, err, now)
        with self._cache_lock:
            self._pass_calls[{200: "200", 304: "304"}.get(reply.status, "other")] += 1
        if reply.status == 304 and saved is not None:
            return saved
        if reply.status == 200:
            try:
                data = json.loads(reply.body)
            except ValueError:
                raise CIError("GitHub 返回的不是 JSON") from None
            if reply.etag:
                with self._cache_lock:
                    self._cache[path] = (reply.etag, data)
            return data
        if reply.retry_at is not None:
            raise CIError("GitHub 额度暂时用完，到点再读取", status=reply.status, retry_at=reply.retry_at)
        message = f"GitHub 返回 HTTP {reply.status}" if reply.status else (reply.detail or "gh 未返回")
        raise CIError(message, status=reply.status)


def _jobs_path(slug, run_id, page=1):
    return f"repos/{slug}/actions/runs/{run_id}/jobs?per_page=100" + (f"&page={page}" if page > 1 else "")


def _summary(problems):
    """One short line for all the failed reads of a pass: the first one, and how many more."""
    if not problems:
        return ""
    name, message = next(iter(problems.items()))
    first = f"{'运行器列表' if name is None else _short(name)}：{message}"
    return first if len(problems) == 1 else f"{first}；另有 {len(problems) - 1} 项读取失败"




def branch_number(branch):
    """The issue number a branch is named for, by the board's own rules (watcher.BRANCH_NUM), else None."""
    if not isinstance(branch, str):
        return None
    for pattern in BRANCH_NUM:
        found = pattern.search(branch)
        if found:
            return int(found[1])
    return None


def _lower(text):
    return text.lower() if isinstance(text, str) and text else None


def _pr_of(numbers, prs):
    """The PR that closes an issue: an open one if there is one, else the newest. None when there is none."""
    known = [n for n in numbers or [] if n in prs]
    if not known:
        return None
    opened = [n for n in known if (prs[n] or {}).get("state") == "OPEN"]
    return max(opened or known)


def _no_issue(kind):
    return {"kind": kind, "issue": None, "title": None, "state": None, "pr": None, "workers": []}


def _workers_of(board_result, repos):
    """Worker windows by (repository, issue number), from the board's own rows: a worker row names its issue (#385)."""
    found = {}
    for project in (board_result or {}).get("projects") or []:
        slug = repos.get(project.get("id"))
        for row in project.get("all_agents") or []:
            if slug and row.get("worker") and row.get("worker_issue") is not None:
                found.setdefault((slug, row["worker_issue"]), []).append({
                    "name": row.get("name"), "status": row.get("status"), "label": row.get("label"),
                })
    return found


def _link(view, gh, workers, plain_title):
    """What one job links to. Event first: an issues run is the issue opened, a push to main is a merge, and only
    then does the branch name the issue. A job whose issue the board does not know keeps the number, with no title."""
    slug = view["repo"]
    if view["event"] == "issues":
        return _no_issue("issue_event")
    if view["event"] == "push" and view["branch"] == "main":
        return _no_issue("merge")
    number = branch_number(view["branch"])
    if number is None:
        return _no_issue("branch")
    issue = ((gh.get("issues") or {}).get(slug) or {}).get(number)
    title = None
    state = None
    if issue:
        title = plain_title(slug, number, issue.get("title") or "")
        state = _lower(issue.get("state"))
    closing = ((gh.get("closing") or {}).get(slug) or {}).get(number, [])
    prs = (gh.get("prs") or {}).get(slug) or {}
    return {
        "kind": "issue", "issue": number, "title": title, "state": state,
        "pr": _pr_of(closing, prs), "workers": list(workers.get((slug, number), [])),
    }


def link_runs(snapshot, facts, board_result=None, plain_title=None):
    """The snapshot with a "link" on every job: its issue, the PR that closes it, and the worker windows on it (#522).

    facts is the board's facts and board_result its last board; both are only read. Nothing here asks GitHub.
    plain_title(repo, number, title) gives the issue title the board shows; by default the GitHub title.
    """
    gh = (facts or {}).get("github") or {}
    title_of = plain_title or (lambda repo, number, title: title)
    workers = _workers_of(board_result, gh.get("repos") or {})

    def linked(view):
        return {**view, "link": _link(view, gh, workers, title_of)}

    pools = [
        {**pool, **{name: [linked(v) for v in pool.get(name, [])] for name in LIVE_GROUPS}}
        for pool in snapshot.get("pools", [])
    ]
    return {
        **snapshot, "pools": pools,
        "jobless": [linked(v) for v in snapshot.get("jobless", [])],
        "recent": [linked(v) for v in snapshot.get("recent", [])],
    }


def _vault_script_resolution():
    return lead_paths.vault_script_resolution()


def _read_runner_token():
    """Read the org runners read-only token from Vault, aligned with ~/.codex/bin/modelproxy-token."""
    res = _vault_script_resolution()
    if res.path is None:
        LOG.debug("Vault 脚本不可用：%s", res.format_missing())
        return None
    cmd = [
        sys.executable, "-E", "-s", str(res.path),
        "get-key", "--project", VAULT_PROJECT, "--env", VAULT_ENV, "--key", VAULT_KEY, "--reveal",
    ]
    env = {k: v for k, v in os.environ.items() if k not in _VAULT_STRIP_ENV}
    try:
        done = subprocess.run(
            cmd, env=env, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
            timeout=GH_TIMEOUT,
        )
        if done.returncode != 0:
            return None
        data = json.loads(done.stdout)
    except (subprocess.SubprocessError, OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    value = data.get("value")
    return value if isinstance(value, str) and value else None


def _run_gh(args, env=None):
    """Run gh (args without leading 'gh') and return (exit code, stdout, stderr). A missing gh or a timeout gives no status."""
    try:
        run_env = {**os.environ, **env} if env else None
        out = github.call(args, env=run_env, timeout=GH_TIMEOUT)
    except github.GitHubError as e:
        if e.kind == "timeout":
            return None, "", "gh 超时"
        return None, "", str(e)
    return out.returncode, out.stdout, out.stderr
