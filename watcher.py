"""Facts the anomaly rules need beyond Herdr: failing commands, silent agents,
headless runs and pull requests. Collected every WATCH_SECONDS in its own
thread, because git and gh are too slow for the 2-second Herdr poll.
"""

import concurrent.futures
import hashlib
import json
import os
import re
import subprocess
import tempfile
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from pathlib import Path

from domain.workers import NO_TOOL_SECONDS
from orc.base import github, projects, terminal
from orc.base.terminal import TerminalError
import infer
import readonly
import common.beats as beats
from collect import transcript_locate, transcript_progress, transcript_reader
from domain import lead_wake as domain_lead_wake
from domain import question_text
import store.db as store_db
from collect import relays
from common.names import is_lead_name
from domain.screen import parse_model_arg, parse_stall_screen

PATH_TTL = 60
GIT_TTL = 60
DISPATCH_TTL = 60   # dispatch records in the main checkout are re-read at most this often (#385)
BRANCH_TTL = 300    # a worktree's branch changes rarely; not asked of git on every poll (#385)
COORD_DIRS = (Path(".claude") / "coord", Path(".scratch") / "coord")
WATCHDOG_TTL = 60   # the watchdog processes are listed at most this often (#395)
WATCH_SCRIPT = "lead/scripts/watch.py"
COORD_ARG = re.compile(r"--coord-dir[= ](\S+)")
RELAY_FILE = re.compile(r"relay-(\d+)\.json")
BRANCH_ISSUE = re.compile(r"issue-(\d+)")
GITHUB_TTL = 300
PROBE_TTL = 60
CI_PENDING_TTL = 60
REFRESH_RATE_LIMIT = 10
REFRESH_TIMEOUT = 15
BACKFILL_BATCH_SIZE = 100
CLOSES = re.compile(r"(?i)\b(?:close[sd]?|fix(?:e[sd])?|resolve[sd]?)\s+#(\d+)")
# Branch names when a PR body names no issue: issue-51, user/issue-1440, 630-upload-kinds, feat/split-tickets-259
BRANCH_NUM = [re.compile(r"issue-(\d+)"), re.compile(r"(?:^|/)(\d+)-"), re.compile(r"-(\d+)$")]
SLUG = re.compile(r"github\.com[:/]([^/]+/[^/]+?)(?:\.git)?/?$")
RUN_LOOKBACK = 24 * 3600
RUN_KINDS = {"codex-p": "Codex", "grok-p": "Grok"}
ACTIVE = {"working", "done", "blocked"}


def _run(args, cwd=None, timeout=15):
    try:
        readonly.check_exec(args)
        out = subprocess.run(args, cwd=cwd, capture_output=True, text=True, timeout=timeout)
    except (OSError, subprocess.TimeoutExpired):
        return None
    return out.stdout if out.returncode == 0 else None


def _read_json(path):
    try:
        return json.loads(Path(path).read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return None


def _open_relays(root):
    """(issue, record) for each relay-<N>.json in the main checkout's coord directories whose step is not merged."""
    found = []
    for rel in COORD_DIRS:
        for path in sorted((Path(root) / rel).glob("relay-*.json")):
            match = RELAY_FILE.fullmatch(path.name)
            data = _read_json(path)
            if not match or not isinstance(data, dict) or data.get("step") == "merged":
                continue
            found.append((int(match[1]), data))
    return found


def _has_seat(root):
    """Whether one of the repository's coord directories holds seat.json."""
    return any((Path(root) / rel / "seat.json").is_file() for rel in COORD_DIRS)


def _workspace_repos(repos, lead_repos):
    """{workspace id: repository root} from repos ({root: workspace id}, in the order the panes were listed).

    A workspace with panes in several repositories (a probe tab, a temporary directory) takes the one whose coord
    directory holds seat.json; when none or more than one does, the one its lead pane (lead-*) is in; failing that, the
    first listed (#2151). Its coord directories, relays and watchdog all come from that one repository, never merged
    with another's: the board matches a workspace's relay numbers against one repository's issues.
    """
    candidates = {}
    for root, ws in repos.items():
        candidates.setdefault(ws, []).append(root)
    chosen = {}
    for ws, roots in candidates.items():
        if len(roots) > 1:
            seated = [root for root in roots if _has_seat(root)]
            if len(seated) == 1:
                chosen[ws] = seated[0]
                continue
            if lead_repos.get(ws) in roots:
                chosen[ws] = lead_repos[ws]
                continue
        chosen[ws] = roots[0]
    return chosen


def _epoch_of(value):
    """An ISO time from a relay record as epoch seconds, or None when it is missing or not a time (#526)."""
    try:
        return datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp()
    except (AttributeError, ValueError):
        return None


def _first_dispatch_of(data):
    """The epoch of a relay record's first implement dispatch, or None: stage_times.first_implement_dispatched_at; else
    the earliest stage_times.events time; else the earliest dispatched_at time (#605)."""
    stages = data.get("stage_times") if isinstance(data.get("stage_times"), dict) else {}
    created = _epoch_of(stages.get("first_implement_dispatched_at"))
    if created is None:
        events = stages.get("events") if isinstance(stages.get("events"), list) else []
        created = _earliest(_epoch_of(e.get("timestamp")) for e in events if isinstance(e, dict))
    if created is None and isinstance(data.get("dispatched_at"), dict):
        created = _earliest(_epoch_of(value) for value in data["dispatched_at"].values())
    return created


def _earliest(times):
    times = [t for t in times if t is not None]
    return min(times) if times else None


def _relay_record_times(path, data):
    """{"created", "merged"} of one relay record, in epoch seconds (#526). Created is the first implement dispatch
    (see _first_dispatch_of, #605); merged is stage_times.merged_at once the step is merged. A record with no usable
    time falls back to its file's modification time. None when the file cannot be read."""
    try:
        mtime = path.stat().st_mtime
    except OSError:
        return None
    stages = data.get("stage_times") if isinstance(data.get("stage_times"), dict) else {}
    created = _first_dispatch_of(data)
    merged = None
    if data.get("step") == "merged":
        merged = _epoch_of(stages.get("merged_at")) or mtime
    return {"created": created if created is not None else mtime, "merged": merged}


def _last_wake(data):
    """The relay's last wake (#626): {"reason", "woken_at", "resumed_at", "detail"} from the last item of
    stage_times.wakes, or None when there is none. detail comes from the last wake event in stage_times.events; it
    is only for the words of a message, never for a decision. A field that is not text reads as None."""
    stages = data.get("stage_times") if isinstance(data.get("stage_times"), dict) else {}
    wakes = stages.get("wakes")
    if not isinstance(wakes, list) or not wakes or not isinstance(wakes[-1], dict):
        return None
    last = wakes[-1]

    def text(value):
        return value if isinstance(value, str) and value else None

    events = stages.get("events") if isinstance(stages.get("events"), list) else []
    woken = [e for e in events if isinstance(e, dict) and e.get("event") == "wake"]
    return {"reason": text(last.get("reason")), "woken_at": text(last.get("woken_at")),
            "resumed_at": text(last.get("resumed_at")), "detail": text(woken[-1].get("detail")) if woken else None}


def _relay_fact(data):
    """What the board keeps of one open relay record: step and pid (#393); the last wake when there was one, and
    capacity_wait: true while the relay queues for a free worker slot (#626)."""
    fact = {"step": data.get("step"), "pid": data.get("pid")}
    wake = _last_wake(data)
    if wake is not None:
        fact["wake"] = wake
    if data.get("capacity_wait"):
        fact["capacity_wait"] = True
    return fact


def _process_table():
    """(pid, command) for each running process, from ps (#395). None when ps failed or timed out: an empty list would
    read as "no process runs" and make a running watchdog look stopped (#510)."""
    out = _run(["ps", "ax", "-o", "pid=,command="], timeout=5)
    if out is None:
        return None
    rows = []
    for line in (out or "").splitlines():
        pid, _, command = line.strip().partition(" ")
        if pid.isdigit():
            rows.append((int(pid), command))
    return rows


def _process_cwd(pid):
    """The directory process pid was started in, from lsof, or None (#395)."""
    out = _run(["lsof", "-a", "-p", str(pid), "-d", "cwd", "-Fn"], timeout=5)
    for line in (out or "").splitlines():
        if line.startswith("n"):
            return line[1:]
    return None


def _watch_coord_dirs(table, cwd_of, unresolved=None):
    """{coord directory: pid} for each running lead watchdog (lead/scripts/watch.py, #395). A relative --coord-dir
    is relative to the directory the process was started in; cwd_of gives that directory. A watchdog whose directory
    cwd_of cannot give is left out and its pid is appended to unresolved, if a list is given (#510)."""
    found = {}
    for pid, command in table or ():
        if WATCH_SCRIPT not in command:
            continue
        match = COORD_ARG.search(command)
        if not match:
            continue
        coord = Path(match[1])
        if not coord.is_absolute():
            cwd = cwd_of(pid)
            if not cwd:
                if unresolved is not None:
                    unresolved.append(pid)
                continue
            coord = Path(cwd) / coord
        found.setdefault(os.path.realpath(coord), pid)
    return found


def _dispatch_records(root):
    """(issue, panes, names) for each open relay record: the windows it names, for finding their issue."""
    records = []
    for number, data in _open_relays(root):
        workers = data.get("workers")
        panes, names = set(), set()
        for worker in workers.values() if isinstance(workers, dict) else ():
            if isinstance(worker, dict):
                # A pane or name that is not text is skipped, not a crash (#605, docs/contract/lead-board.md).
                panes.update(value for value in [worker.get("pane")] if isinstance(value, str) and value)
                names.update(value for value in [worker.get("name")] if isinstance(value, str) and value)
            elif isinstance(worker, str):
                names.add(worker)
        records.append((number, panes, names))
    return records


DISPATCH_FILE = re.compile(r"dispatch-(\d+)\.json")


def _dispatch_file_records(root):
    """(issue, pane, name, epoch) for each worker a non-relay dispatch recorded in dispatch-<N>.json (#1741): one
    entry per role. pane and name are None when they are not text; epoch is the role's dispatched_at as epoch
    seconds, or None when it is not a time. A dispatch file is never closed, so each one counts."""
    records = []
    for rel in COORD_DIRS:
        for path in sorted((Path(root) / rel).glob("dispatch-*.json")):
            match = DISPATCH_FILE.fullmatch(path.name)
            data = _read_json(path)
            if not match or not isinstance(data, dict):
                continue
            workers = data.get("workers") if isinstance(data.get("workers"), dict) else {}
            dispatched = data.get("dispatched_at") if isinstance(data.get("dispatched_at"), dict) else {}
            for role, worker in workers.items():
                if not isinstance(worker, dict):
                    continue
                pane = worker.get("pane") if isinstance(worker.get("pane"), str) and worker.get("pane") else None
                name = worker.get("name") if isinstance(worker.get("name"), str) and worker.get("name") else None
                if pane is None and name is None:
                    continue
                records.append((int(match[1]), pane, name, _epoch_of(dispatched.get(role))))
    return records


def read_agent_model(agent):
    """Read the model for an agy or codex agent from argv or `ps -o args= -p <pid>`.
    Returns display name, or None."""
    kind = agent.get("agent")
    if kind not in ("agy", "codex"):
        return None
    model_arg = None
    argv = agent.get("argv")
    if argv:
        model_arg = parse_model_arg(argv)
    else:
        pid = agent.get("pid")
        if not pid:
            pane = agent.get("pane_id")
            if pane:
                try:
                    info = terminal.processes(pane)
                except terminal.TerminalError:
                    info = None
                if info and info.foreground:
                    proc = info.foreground[0]
                    if proc.argv:
                        model_arg = parse_model_arg(proc.argv)
                    if not model_arg and proc.pid:
                        pid = proc.pid
        if not model_arg and pid:
            out = _run(["ps", "-o", "args=", "-p", str(pid)], timeout=5)
            if out:
                model_arg = parse_model_arg(out.strip())

    if not model_arg:
        return None

    if kind == "agy":
        try:
            import infer
            return infer._agy_display_name(model_arg)
        except Exception:
            return model_arg
    return model_arg


def _detection_screen(pane):
    try:
        return terminal.read(pane, source="detection")
    except TerminalError:
        return ""


def _first_line(path, limit=40):
    try:
        for line in Path(path).read_text(encoding="utf-8", errors="replace").splitlines():
            line = line.strip(" #*>-\t")
            if line:
                return line[:limit] + ("…" if len(line) > limit else "")
    except OSError:
        pass
    return ""


def ci_summary(checks):
    """Collapse gh's statusCheckRollup into "fail", "pending", "pass" or None."""
    if not checks:
        return None
    bad = {"FAILURE", "TIMED_OUT", "CANCELLED", "ACTION_REQUIRED", "STARTUP_FAILURE", "ERROR"}
    states = [(c.get("conclusion") or c.get("state") or "").upper() for c in checks]
    if any(s in bad for s in states):
        return "fail"
    if any(s in ("", "PENDING", "EXPECTED") or (c.get("status") or "COMPLETED").upper() != "COMPLETED"
           for s, c in zip(states, checks)):
        return "pending"
    return "pass"


def linked_issues(body, branch):
    """Issue numbers a PR closes: its "Closes #N" lines, else a number in its branch name."""
    found = [int(n) for n in CLOSES.findall(body)]
    if found:
        return sorted(set(found))
    for pattern in BRANCH_NUM:
        m = pattern.search(branch)
        if m:
            return [int(m[1])]
    return []


def _gh_json(args):
    try:
        res = github.call(args, timeout=40)
    except github.GitHubError:
        return None
    if res.returncode != 0 or not res.stdout:
        return None
    try:
        return json.loads(res.stdout)
    except ValueError:
        return None


def _normalize_graphql_issue(slug, number, node):
    """Convert a GraphQL Issue node into the issue dict shape kept in Watcher._github (#2383)."""
    raw_labels = node.get("labels")
    if isinstance(raw_labels, dict):
        label_nodes = raw_labels.get("nodes") or []
    elif isinstance(raw_labels, list):
        label_nodes = raw_labels
    else:
        label_nodes = []
    labels = [
        item["name"] if isinstance(item, dict) else str(item)
        for item in label_nodes
        if (isinstance(item, dict) and item.get("name")) or isinstance(item, str)
    ]
    return {
        "state": node["state"],
        "title": str(node["title"]),
        "url": node.get("url") or f"https://github.com/{slug}/issues/{number}",
        "closed_at": node.get("closedAt"),
        "updated_at": node.get("updatedAt"),
        "state_reason": node.get("stateReason"),
        "body": node.get("body") or "",
        "labels": labels,
    }


def _classify_graphql_errors(errors):
    """Split GraphQL errors into per-alias NOT_FOUND vs other errors and global errors (#2383)."""
    not_found_aliases = set()
    other_error_aliases = set()
    has_global_error = False
    if not isinstance(errors, list):
        return not_found_aliases, other_error_aliases, has_global_error
    for err in errors:
        if not isinstance(err, dict):
            has_global_error = True
            continue
        path = err.get("path")
        if isinstance(path, list) and len(path) >= 2 and path[0] == "repository" and isinstance(path[1], str):
            if err.get("type") == "NOT_FOUND":
                not_found_aliases.add(path[1])
            else:
                other_error_aliases.add(path[1])
        else:
            has_global_error = True
    return not_found_aliases, other_error_aliases, has_global_error


def _fetch_graphql_issues(slug, numbers):
    """Backfill issue metadata via GitHub GraphQL in batches of 100 (#2383).

    Returns (issues_by_number, not_found_numbers, pr_numbers, failed_numbers).
    """
    fetched = {}
    not_found = set()
    prs = set()
    failed = set()
    ordered = sorted({n for n in numbers if type(n) is int and n > 0})
    if not ordered:
        return fetched, not_found, prs, failed
    owner, sep, name = slug.partition("/")
    if not sep or not owner or not name:
        failed.update(ordered)
        return fetched, not_found, prs, failed

    for start in range(0, len(ordered), BACKFILL_BATCH_SIZE):
        chunk = ordered[start:start + BACKFILL_BATCH_SIZE]
        aliases = [(f"i{n}", n) for n in chunk]
        fields = " ".join(
            f"{alias}: issueOrPullRequest(number: {n}) "
            "{ __typename ... on Issue { number title state url closedAt updatedAt stateReason labels(first: 20) { nodes { name } } } }"
            for alias, n in aliases
        )
        query = (
            "query($owner: String!, $name: String!) { "
            f"repository(owner: $owner, name: $name) {{ {fields} }} "
            "}"
        )
        args = [
            "api", "graphql",
            "-f", f"query={query}",
            "-f", f"owner={owner}",
            "-f", f"name={name}",
        ]
        try:
            proc = github.call(args, timeout=40)
        except github.GitHubError:
            failed.update(chunk)
            continue
        try:
            payload = json.loads(proc.stdout) if proc.stdout else None
        except ValueError:
            payload = None
        if not isinstance(payload, dict):
            failed.update(chunk)
            continue
        data = payload.get("data")
        repo_data = data.get("repository") if isinstance(data, dict) else None
        if not isinstance(repo_data, dict):
            failed.update(chunk)
            continue

        not_found_aliases, other_error_aliases, has_global_error = _classify_graphql_errors(payload.get("errors"))
        for alias, n in aliases:
            if alias not in repo_data:
                failed.add(n)
                continue
            node = repo_data[alias]
            if node is None:
                if alias in not_found_aliases or (
                    not other_error_aliases and not has_global_error and proc.returncode == 0
                ):
                    not_found.add(n)
                else:
                    failed.add(n)
                continue
            if not isinstance(node, dict):
                failed.add(n)
                continue
            typename = node.get("__typename")
            if typename == "PullRequest":
                prs.add(n)
                continue
            state = node.get("state")
            title = node.get("title")
            if typename in ("Issue", None) and state in ("OPEN", "CLOSED") and title is not None:
                fetched[n] = _normalize_graphql_issue(slug, n, node)
            else:
                failed.add(n)
    return fetched, not_found, prs, failed


_probe_saved = {}  # slug -> (ETag, updated_at) of the last 200 answer to the probe (#1272)
_probe_lock = threading.Lock()


def _gh_api_include(args, timeout=40):
    """Run `gh api -i …` and return (HTTP status, ETag, body). gh exits 1 on a 304 and on every 4xx and 5xx, so
    the status comes from the HTTP line, or from the "HTTP 502" gh prints on stderr; it is None when gh did not run
    or GitHub could not be reached. The probe needs the status line and the ETag, which _gh_json does not give."""
    try:
        out = github.call(args, timeout=timeout)
    except github.GitHubError:
        return None, None, ""
    text = (out.stdout or "").replace("\r\n", "\n")
    status, etag, body = None, None, text
    if text.startswith("HTTP/"):
        head, _, body = text.partition("\n\n")
        found = re.match(r"HTTP/\S+ (\d{3})", head)
        status = int(found[1]) if found else None
        for line in head.split("\n")[1:]:
            name, colon, value = line.partition(":")
            if colon and name.strip().lower() == "etag":
                etag = value.strip()
    if status is None:
        found = re.search(r"HTTP (\d{3})", out.stderr or "")
        status = int(found[1]) if found else None
    return status, etag, body


def probe_repo_updated_at(slug):
    """Probe the latest updated_at across issues and PRs for a repo via GitHub REST API.

    The ETag of the last 200 answer goes along as If-None-Match; GitHub answers 304 when nothing changed, which costs
    no REST quota, and the saved updated_at is returned. Any other answer returns None and keeps the saved ETag."""
    with _probe_lock:
        etag, saved = _probe_saved.get(slug, (None, None))
    args = ["api", "-i"]
    if etag:
        args += ["-H", f"If-None-Match: {etag}"]
    args.append(f"repos/{slug}/issues?state=all&sort=updated&direction=desc&per_page=1")
    status, new_etag, body = _gh_api_include(args)
    if status == 304 and etag:
        return saved
    if status != 200:
        return None
    try:
        data = json.loads(body)
    except ValueError:
        return None
    if not isinstance(data, list):
        return None
    value = data[0].get("updated_at") if data else ""
    if new_etag:
        with _probe_lock:
            _probe_saved[slug] = (new_etag, value)
    return value


CONCLUSION = re.compile(r"(?i)\b(ruling|verdict|decision|decided|final)\b|决定|裁定|结论|拍板|定论")


CHECKBOX = re.compile(r"^\s*[-*]\s+\[([ xX])\]\s+(.+?)\s*$", re.M)


def issue_detail(slug, number):
    """Title, body, the body's own checkboxes, and the last few comments of one issue."""
    data = _gh_json(["issue", "view", str(number), "-R", slug, "--json", "title,body,comments,updatedAt,url"])
    if data is None:
        return None
    body = data.get("body") or ""
    return {
        "title": data.get("title") or "", "body": body, "url": data.get("url"), "updated_at": data.get("updatedAt"),
        "checks": [{"text": t, "done": m.lower() == "x"} for m, t in CHECKBOX.findall(body)],
        "comments": [{"author": (c.get("author") or {}).get("login"), "body": c.get("body") or ""}
                     for c in (data.get("comments") or [])],
    }


def issue_body(slug, number):
    """Body and updatedAt of one issue, for a Source line. No comments: they are what makes issue view expensive."""
    data = _gh_json(["issue", "view", str(number), "-R", slug, "--json", "body,updatedAt"])
    if data is None:
        return None
    return {"body": data.get("body") or "", "updated_at": data.get("updatedAt")}


def issue_conclusion(slug, number):
    """The latest comment that calls itself a ruling or decision, quoted as written (first paragraph).
    Rulings often sit far up the thread, so every comment is searched, newest first."""
    data = _gh_json(["issue", "view", str(number), "-R", slug, "--json", "url,comments"])
    if data is None:
        return None
    for c in reversed(data.get("comments") or []):
        body = (c.get("body") or "").strip()
        head = "\n".join(body.splitlines()[:3])
        if CONCLUSION.search(head):
            paragraph = re.split(r"\n\s*\n", body, maxsplit=1)[0]
            return {"text": paragraph[:1200], "author": (c.get("author") or {}).get("login"),
                    "at": c.get("createdAt"), "url": c.get("url") or data.get("url"), "found": True}
    return {"found": False, "url": data.get("url"), "comments": len(data.get("comments") or [])}


class _Laps:
    """Seconds each step of one collection took, in order, for the timing line in server.log (#630)."""

    def __init__(self):
        self.steps = {}
        self._at = time.monotonic()

    def lap(self, name):
        now = time.monotonic()
        self.steps[name] = self.steps.get(name, 0.0) + now - self._at
        self._at = now
        beats.step("watch", "after:" + name)


class Watcher:
    timing = {}  # the last finished collection: seconds per step, plus first_reads and first_read_bytes (#630)

    def __init__(self, locator=None, reader=None, run_roots=None, screen=None):
        self.locator = locator or transcript_locate.Locator()
        self.reader = reader or transcript_reader.Reader()
        self.screen = screen or _detection_screen
        roots = run_roots or [os.environ.get("TMPDIR") or tempfile.gettempdir(), "/tmp"]
        self.run_roots = list(dict.fromkeys(os.path.realpath(r) for r in roots))
        self._paths = {}   # pane -> (path, looked_up_at)
        self._git = {}     # cwd -> {"hash", "changed_at", "checked_at"}
        self._repo = {}    # cwd -> repository root shared by its worktrees
        self._dispatch = {}  # repository root -> (checked_at, dispatch records)
        self._relay_found = {}  # repository root -> (checked_at, {issue: step and pid of each open relay}) (#393)
        self._relay_time_found = {}  # repository root -> (checked_at, {issue: created and merged times}) (#526)
        self._watch_procs = None  # (checked_at, {coord directory: pid} of each running watchdog, known) (#395, #510)
        self._branches = {}  # cwd -> (checked_at, issue its branch is named for, or None)
        self._slug = {}    # cwd -> "owner/name" on GitHub
        self._github = {}  # "owner/name" -> {"issues", "prs", "closing", "checked_at"}
        self._request_issues = {}  # "owner/name" -> frozenset[int] (#2383)
        self._closed_issues = {}   # "owner/name" -> {number: issue_dict} (#2383)
        self._ignored_refs = {}    # "owner/name" -> {number: "not_found" | "pr"} (#2383)
        self._open_backfill = {}   # "owner/name" -> {number: (fetched_at, issue_dict)} (#2383)
        self._backfill_failed = {} # "owner/name" -> {number: failed_at} (#2383)
        self._fetch_lock = threading.Lock()
        self._fetch_cv = threading.Condition(self._fetch_lock)

    def collect(self, snap, projects, now):
        """projects: workspace id -> stored project state (unused today; kept for rules that need tasks)."""
        agents = snap.get("agents", [])
        facts = {"fails": {}, "quiet": {}, "progress": {}, "background": {}, "activity": {}, "stopped": {},
                 "replies": {}, "runs": {}, "wrote": {}, "lead_turns": {},
                 "github": {"repos": {}, "issues": {}, "prs": {}, "closing": {}}}
        laps = _Laps()
        first_reads, first_read_bytes = 0, 0
        known = getattr(self.reader, "known", None)
        for a in agents:
            if a["agent_status"] not in ACTIVE | {"idle"}:
                continue
            path = self._path(a, now)
            if path is None:
                continue
            try:
                facts["wrote"][a["pane_id"]] = path.stat().st_mtime
            except OSError:
                pass
            if callable(known) and known(path) is False:
                # A transcript read for the first time is parsed whole; on a restart that is every one of them.
                first_reads += 1
                try:
                    first_read_bytes += path.stat().st_size
                except OSError:
                    pass
            messages, _ = self.reader.read(path, a["agent"])
            if a["agent_status"] != "working":
                # When a stopped agent last wrote its transcript is when its turn ended.
                try:
                    facts["stopped"][a["pane_id"]] = path.stat().st_mtime
                except OSError:
                    pass
                # Herdr judges a stopped agent by its screen; the transcript knows whether anyone answered its last words.
                if messages and messages[-1].role == "agent":
                    facts["replies"][a["pane_id"]] = {"asks": question_text.asks_user(self.reader.last_reply(path))}
                if a["agent_status"] == "idle":
                    continue
            streak = transcript_progress.failure_streak(self.reader.commands(path))
            if streak:
                facts["fails"][a["pane_id"]] = {
                    "cmd": infer.redact(streak[0]),
                    "count": streak[1],
                    "error": infer.redact(streak[2]) if streak[2] else streak[2],
                }
            if a["agent_status"] == "working":
                try:
                    since_write = now - path.stat().st_mtime
                except OSError:
                    continue
                since_change = self._since_git_change(a.get("foreground_cwd") or a.get("cwd"), now)
                facts["quiet"][a["pane_id"]] = since_write if since_change is None else min(since_write, since_change)
        laps.lap("agents")

        for a in agents:
            if a["agent_status"] == "working":
                progress = self._progress(a, now)
                if progress:
                    facts["progress"][a["pane_id"]] = progress
        laps.lap("progress")

        # Every agent, whatever Herdr says: a finished turn can still be waiting on background tasks.
        for a in agents:
            facts["background"][a["pane_id"]] = self.reader.background(self._path(a, now), a["agent"])
            # What each agent is doing now, every slow round; the poller refreshes the working ones (#444).
            facts["activity"][a["pane_id"]] = self.activity_of(a, now)
        laps.lap("background")

        for a in agents:
            name = a.get("name") or ""
            if not is_lead_name(name):
                continue
            wid = a.get("workspace_id")
            if not wid or wid in facts["lead_turns"]:
                continue
            last_reply = None
            pending = None
            try:
                path = self._path(a, now)
                if path:
                    kind = a.get("agent", "claude")
                    self.reader.read(path, kind)
                    last_reply = self.reader.last_reply(path)
                    pending = self.reader.pending_tool(path, kind)
            except Exception:
                pass
            facts["lead_turns"][wid] = {"last_reply": last_reply, "pending_tool": pending}
        laps.lap("leads_pending")

        repos = {}  # repo root -> workspace id
        lead_repos = {}  # workspace id -> the repository its lead pane is in
        for a in agents + snap.get("panes", []):
            repo = self._repo_of(a.get("foreground_cwd") or a.get("cwd"))
            if repo:
                repos.setdefault(repo, a["workspace_id"])
                if is_lead_name(a.get("name") or ""):
                    lead_repos.setdefault(a["workspace_id"], repo)
        # The one repository each workspace's coord directories, relays and watchdog come from (#2151).
        chosen = _workspace_repos(repos, lead_repos)
        for run in self._runs(now):
            ws = repos.get(self._repo_of(run.pop("cwd")))
            if ws:
                facts["runs"].setdefault(ws, []).append(run)
        laps.lap("repos")

        gh = facts["github"]
        # Every pane counts, not only agents: a workspace whose agents have all exited still has a repository.
        for p in agents + snap.get("panes", []):
            slug = self._slug_of(p.get("foreground_cwd") or p.get("cwd"))
            if slug:
                gh["repos"].setdefault(p["workspace_id"], slug)
        laps.lap("slugs")
        slugs = sorted(set(gh["repos"].values()))
        with ThreadPoolExecutor(max_workers=6) as pool:
            fetched = list(pool.map(lambda slug: self._repo_github(slug, now), slugs))
        for slug, data in zip(slugs, fetched):
            if data:
                gh["issues"][slug], gh["prs"][slug], gh["closing"][slug] = data["issues"], data["prs"], data["closing"]
        gh["checked"] = {}
        for slug in slugs:
            cached = self._github.get(slug)
            if cached:
                gh["checked"][slug] = {
                    "checked_at": cached.get("checked_at"),
                    "stale": cached.get("stale", False),
                }
        laps.lap("github")
        facts["windows"] = self._window_issues(agents, now)
        laps.lap("windows")
        gh["relays"] = {}
        gh["relay_times"] = {}
        for ws, root in chosen.items():
            found = self._relays(root, now)
            if found:
                gh["relays"][ws] = found
            times = self._relay_times(root, now)
            if times:
                gh["relay_times"][ws] = times
        laps.lap("relays")
        facts["watchdog"] = self._watchdogs({root: ws for ws, root in chosen.items()}, now)
        laps.lap("watchdogs")
        # Where each workspace's coord directories are, for the lead's questions.json (#414).
        facts["coord_dirs"] = {ws: [os.path.realpath(Path(root) / rel) for rel in COORD_DIRS]
                               for ws, root in chosen.items()}
        self.timing = {**laps.steps, "first_reads": first_reads, "first_read_bytes": first_read_bytes}
        return facts

    def _path(self, agent, now):
        pane = agent["pane_id"]
        cached = self._paths.get(pane)
        if cached is None or now - cached[1] > PATH_TTL:
            found = self.locator.find(agent)
            # A rollout that has been silent for hours drops out of the newest few the locator scans; keep following it.
            if found is None and cached and cached[0] is not None and cached[0].is_file():
                found = cached[0]
            cached = (found, now)
            self._paths[pane] = cached
        return cached[0]

    def activity_of(self, agent, now):
        """What an agent last called and last wrote, from the transcript lines read so far (#444). None when unknown."""
        path = self._path(agent, now)
        return self.reader.activity(path, agent["agent"]) if path else None

    def activity_ready(self, agent, now):
        """False only for a transcript nobody has read yet: its first read is the slow collection's, not the poll's (#444)."""
        path = self._path(agent, now)
        return path is None or self.reader.known(path)

    def _progress(self, agent, now):
        """Whether a working agent is moving: its transcript's tool events, whether its process is alive,
        and, once the transcript shows no tool call for a while, what its screen says."""
        path = self._path(agent, now)
        progress = dict(self.reader.progress(path, agent["agent"], now) or {}) if path else {}
        if agent.get("pid") and not relays.alive(agent["pid"]):
            progress["dead"] = True
        idle = progress.get("idle")
        quiet = idle is not None and idle >= NO_TOOL_SECONDS and progress.get("pending") is None \
            and progress.get("waiting") is None
        if quiet or progress.get("ended") is not None or path is None:
            found = parse_stall_screen(agent["agent"], self.screen(agent["pane_id"]), now)
            if found:
                progress["screen"] = found
        return progress or None

    def _since_git_change(self, cwd, now):
        if not cwd:
            return None
        g = self._git.get(cwd)
        if g is None or now - g["checked_at"] > GIT_TTL:
            status = _run(["git", "-C", cwd, "status", "--porcelain"])
            if status is None:
                return None
            diff = _run(["git", "-C", cwd, "diff", "HEAD", "--shortstat"]) or ""
            head = _run(["git", "-C", cwd, "rev-parse", "HEAD"]) or ""
            digest = hashlib.sha1((status + diff + head).encode()).hexdigest()
            if g is None or g["hash"] != digest:
                g = {"hash": digest, "changed_at": now, "checked_at": now}
            else:
                g["checked_at"] = now
            self._git[cwd] = g
        return now - g["changed_at"]

    def _repo_of(self, cwd):
        if not cwd:
            return None
        if cwd not in self._repo:
            common = _run(["git", "-C", cwd, "rev-parse", "--path-format=absolute", "--git-common-dir"])
            root = common.strip() if common else None
            self._repo[cwd] = root[:-5] if root and root.endswith("/.git") else root
        return self._repo[cwd]

    def _window_issues(self, agents, now):
        """Which issue each named window is on, from what is recorded: a dispatch record, else its branch (#385).
        Name and role are the board's own rules; titles are never read."""
        found = {}
        for a in agents:
            if not a.get("name"):
                continue
            cwd = a.get("foreground_cwd") or a.get("cwd")
            root = self._repo_of(cwd)
            found[a["pane_id"]] = {
                "record": self._dispatch_issue(root, a["pane_id"], a["name"], now) if root else None,
                "branch": self._branch_issue(cwd, now),
            }
        return found

    def _dispatch_issue(self, root, pane, name, now):
        """The issue a window is on, from its records (#1741): the first open relay record that names its pane or
        name; else the dispatch-<N>.json entry with the latest dispatched_at that names it."""
        cached = self._dispatch.get(root)
        if cached is None or now - cached[0] > DISPATCH_TTL:
            cached = (now, _dispatch_records(root), _dispatch_file_records(root))
            self._dispatch[root] = cached
        for number, panes, names in cached[1]:
            if pane in panes or name in names:
                return number
        latest, latest_at = None, None
        for number, record_pane, record_name, at in cached[2]:
            if (record_pane is not None and record_pane == pane) or (record_name is not None and record_name == name):
                if latest is None or (at is not None and (latest_at is None or at > latest_at)):
                    latest, latest_at = number, at
        return latest

    def _relays(self, root, now):
        """{issue: _relay_fact} for each open relay record in root, re-read at most every DISPATCH_TTL (#393).
        Whether the relay still runs is left to the board, which checks its pid on every poll."""
        cached = self._relay_found.get(root)
        if cached is None or now - cached[0] > DISPATCH_TTL:
            found = {n: _relay_fact(d) for n, d in _open_relays(root)}
            cached = (now, found)
            self._relay_found[root] = cached
        return cached[1]

    def _relay_times(self, root, now):
        """{issue: {"created", "merged"}} for every relay record in root, merged ones included, re-read at most every
        DISPATCH_TTL (#526). The board compares them with HANDOFF.md's modification time."""
        cached = self._relay_time_found.get(root)
        if cached is None or now - cached[0] > DISPATCH_TTL:
            found = {}
            for rel in COORD_DIRS:
                for path in sorted((Path(root) / rel).glob("relay-*.json")):
                    match = RELAY_FILE.fullmatch(path.name)
                    data = _read_json(path)
                    times = _relay_record_times(path, data) if match and isinstance(data, dict) else None
                    if times is not None:
                        found[int(match[1])] = times
            cached = (now, found)
            self._relay_time_found[root] = cached
        return cached[1]

    def _watch_procs_now(self, now):
        """(running, known): running is {coord directory: pid} for the lead watchdogs that run, read at most every
        WATCHDOG_TTL (#395). known is False when that read failed (ps or lsof failed or timed out, #510): running is
        then the last complete read, or None when there is none yet. Only a complete read can say a watchdog is gone."""
        if self._watch_procs is None or now - self._watch_procs[0] > WATCHDOG_TTL:
            unresolved = []
            table = _process_table()
            found = None if table is None else _watch_coord_dirs(table, _process_cwd, unresolved)
            if found is not None and not unresolved:
                self._watch_procs = (now, found, True)
            else:
                last = self._watch_procs[1] if self._watch_procs is not None else None
                self._watch_procs = (now, last, False)
        _, running, known = self._watch_procs
        return running, known

    def _single_backend_takeover(self, root, ws, coords):
        """True when single-backend lead-wake takeover is active for this project and board is writable."""
        if getattr(readonly, "ENABLED", False):
            return False
        coord_flag = None
        for coord in coords:
            cpath = Path(coord)
            cfg = _read_json(cpath / "lead-wake.json")
            if isinstance(cfg, dict) and isinstance(cfg.get("enabled"), bool):
                coord_flag = bool(cfg["enabled"])
                break
            marker = cpath / "single-backend"
            if marker.is_file():
                try:
                    raw = marker.read_text(encoding="utf-8").strip().lower()
                except OSError:
                    continue
                if raw in ("", "1", "true", "on", "yes"):
                    coord_flag = True
                    break
                if raw in ("0", "false", "off", "no"):
                    coord_flag = False
                    break
        prefix = projects.charter_prefix(Path(root)) or Path(root).name
        db_flags = store_db.lead_wake_takeover_get() if store_db.is_open() else {}
        return domain_lead_wake.resolve_takeover_enabled(
            [ws, Path(root).name, prefix],
            db_flags=db_flags,
            coord_flag=coord_flag,
            env_value=os.environ.get("ORCBOARD_LEAD_WAKE"),
        )

    def _watchdogs(self, repos, now):
        """{workspace id: {"running": bool or None, "watch": watch.json or None}} for each repository (#395).
        A watchdog belongs to a repository when its coord directory is <main checkout>/<COORD_DIRS>; the process
        list is read at most every WATCHDOG_TTL. watch.json is the newest of the repository's coord directories.
        A failed process read gives "unknown": true and keeps the last complete reading (#510)."""
        running, known = self._watch_procs_now(now)
        found = {}
        for root, ws in repos.items():
            coords = [os.path.realpath(Path(root) / rel) for rel in COORD_DIRS]
            watch = None
            for coord in coords:
                data = _read_json(Path(coord) / "watch.json")
                if not isinstance(data, dict):
                    continue
                if watch is None or str(data.get("updated_at") or "") > str(watch.get("updated_at") or ""):
                    watch = data
            if self._single_backend_takeover(root, ws, coords):
                hb_info = store_db.lead_wake_heartbeat_info() if store_db.is_open() else None
                lw_beat = beats.snapshot().get("lead-wake") or {}
                beat_stalled = lw_beat.get("state") == "stalled"
                sb_active = not beat_stalled
                scan_ts = float(now)
                if hb_info is not None:
                    hb_at = float(hb_info["at"])
                    hb_fresh = (now - hb_at) <= 300 and (hb_at - now) <= 60
                    hb_projects = hb_info.get("projects")
                    proj_ok = (
                        True
                        if not isinstance(hb_projects, list)
                        else (os.path.realpath(root) in hb_projects or ws in hb_projects)
                    )
                    sb_active = sb_active and hb_fresh and proj_ok
                    scan_ts = hb_at
                if sb_active:
                    watch_entry = dict(watch) if isinstance(watch, dict) else {}
                    hb_iso = domain_lead_wake.format_utc_z(scan_ts)
                    if not isinstance(watch_entry.get("updated_at"), str) or hb_iso > watch_entry["updated_at"]:
                        watch_entry["updated_at"] = hb_iso
                    watch_entry.setdefault("reported", {})
                    found[ws] = {"running": True, "single_backend": True, "watch": watch_entry}
                    continue
            entry = {"running": None if running is None else any(coord in running for coord in coords), "watch": watch}
            if not known:
                entry["unknown"] = True
            found[ws] = entry
        return found

    def _branch_issue(self, cwd, now):
        if not cwd:
            return None
        cached = self._branches.get(cwd)
        if cached is None or now - cached[0] > BRANCH_TTL:
            branch = (_run(["git", "-C", cwd, "rev-parse", "--abbrev-ref", "HEAD"]) or "").strip()
            match = BRANCH_ISSUE.fullmatch(branch)
            cached = (now, int(match[1]) if match else None)
            self._branches[cwd] = cached
        return cached[1]

    def _runs(self, now):
        out = []
        for root in self.run_roots:
            for kind, harness in RUN_KINDS.items():
                base = Path(root) / kind
                if not base.is_dir():
                    continue
                for d in base.iterdir():
                    meta = _read_json(d / "meta.json")
                    started = (meta or {}).get("started_epoch")
                    if not isinstance(started, (int, float)) or now - started > RUN_LOOKBACK:
                        continue
                    result = _read_json(d / "result.json")
                    if result is not None:
                        failed = bool(result.get("failure_kind")) or result.get("valid") is False \
                            or str(result.get("exit_code", 0)) not in ("0", "None")
                        state = "failed" if failed else "ok"
                        try:
                            ended = (d / "result.json").stat().st_mtime
                        except OSError:
                            ended = now
                    else:
                        state = "running" if relays.alive(meta.get("pid")) else "died"
                        ended = None if state == "running" else now
                    out.append({
                        "id": d.name, "harness": harness, "mode": meta.get("mode") or "",
                        "model": (result or {}).get("model") or meta.get("model"),
                        # The job file holds what was asked; prompt.txt starts with the runner's own preamble.
                        "title": _first_line(meta.get("job_file") or d / "prompt.txt"), "state": state,
                        "failure": (result or {}).get("failure_kind"),
                        "started": started, "ended": ended, "cwd": meta.get("cwd"),
                    })
        return out

    def _slug_of(self, cwd):
        if not cwd:
            return None
        if cwd not in self._slug:
            url = _run(["git", "-C", cwd, "remote", "get-url", "origin"])
            m = SLUG.search(url.strip()) if url else None
            self._slug[cwd] = m[1] if m else None
        return self._slug[cwd]

    def set_request_issues(self, by_repo):
        """Store issue numbers referenced by lead requests per repository slug without making network calls."""
        normalized = {}
        for slug, nums in (by_repo or {}).items():
            if not slug:
                continue
            valid = frozenset(n for n in (nums or ()) if type(n) is int and n > 0)
            if valid:
                normalized[slug] = valid
        with self._fetch_lock:
            self._request_issues = normalized

    def _update_window_caches(self, slug, window_issues):
        """Record closed window issues and drop window items from backfill-only caches; caller holds _fetch_lock."""
        closed_cache = self._closed_issues.setdefault(slug, {})
        ignored = self._ignored_refs.setdefault(slug, {})
        open_cache = self._open_backfill.setdefault(slug, {})
        failed_at = self._backfill_failed.setdefault(slug, {})
        for n, item in window_issues.items():
            ignored.pop(n, None)
            open_cache.pop(n, None)
            failed_at.pop(n, None)
            if item.get("state") == "CLOSED":
                closed_cache[n] = item
            else:
                closed_cache.pop(n, None)

    def _backfill_candidates(self, slug, existing_issues, now, force=False, respect_fail_cooldown=False):
        """Return sorted issue numbers needing GraphQL backfill for slug; caller holds _fetch_lock."""
        wanted = self._request_issues.get(slug, frozenset())
        if not wanted:
            return []
        closed_cache = self._closed_issues.get(slug, {})
        ignored = self._ignored_refs.get(slug, {})
        open_cache = self._open_backfill.get(slug, {})
        failed_at_map = self._backfill_failed.get(slug, {})
        candidates = []
        for n in sorted(wanted):
            if n in existing_issues and n not in open_cache:
                continue
            if n in closed_cache or n in ignored:
                continue
            if n in open_cache:
                fetched_at, _ = open_cache[n]
                if not force and now - fetched_at < GITHUB_TTL:
                    continue
            if respect_fail_cooldown and n in failed_at_map and now - failed_at_map[n] < PROBE_TTL:
                continue
            candidates.append(n)
        return candidates

    def _apply_backfill_results(self, slug, now, fetched, not_found, pr_nums, failed):
        """Update in-memory backfill caches with GraphQL results; caller holds _fetch_lock."""
        closed_cache = self._closed_issues.setdefault(slug, {})
        ignored = self._ignored_refs.setdefault(slug, {})
        open_cache = self._open_backfill.setdefault(slug, {})
        failed_at = self._backfill_failed.setdefault(slug, {})
        for n in not_found:
            ignored[n] = "not_found"
            open_cache.pop(n, None)
            failed_at.pop(n, None)
        for n in pr_nums:
            ignored[n] = "pr"
            open_cache.pop(n, None)
            failed_at.pop(n, None)
        for n, item in fetched.items():
            failed_at.pop(n, None)
            if item.get("state") == "CLOSED":
                closed_cache[n] = item
                open_cache.pop(n, None)
            else:
                open_cache[n] = (now, item)
        for n in failed:
            failed_at[n] = now

    def _merge_backfilled_issues(self, slug, base_issues):
        """Return a new issues dict merging cached closed/open request issues via setdefault; caller holds _fetch_lock."""
        wanted = self._request_issues.get(slug, frozenset())
        closed_cache = self._closed_issues.get(slug, {})
        open_cache = self._open_backfill.get(slug, {})
        merged = dict(base_issues)
        for n in wanted:
            if n in closed_cache:
                merged.setdefault(n, closed_cache[n])
            elif n in open_cache:
                merged.setdefault(n, open_cache[n][1])
        return merged

    def _backfill_cached(self, slug, cached, now):
        """Backfill unattempted or TTL-due request issues onto a cached repo snapshot."""
        with self._fetch_lock:
            cur = self._github.get(slug)
            if cur is not cached or cur is None or cur.get("checked_at") is None or cur.get("in_flight"):
                return cached
            wanted = self._request_issues.get(slug, frozenset())
            if not wanted:
                return cur
            merged = self._merge_backfilled_issues(slug, cur["issues"])
            if merged != cur["issues"]:
                cur["issues"] = merged
            to_backfill = self._backfill_candidates(
                slug, cur["issues"], now, force=False, respect_fail_cooldown=True
            )
            if not to_backfill:
                return cur
            cur["in_flight"] = True
            cur["fetch_force"] = False

        try:
            fetched, not_found, pr_nums, failed = _fetch_graphql_issues(slug, to_backfill)
            with self._fetch_lock:
                self._apply_backfill_results(slug, now, fetched, not_found, pr_nums, failed)
                latest = self._github.get(slug)
                if latest is not None and latest.get("checked_at") is not None:
                    new_issues = self._merge_backfilled_issues(slug, latest["issues"])
                    if latest is cur:
                        for n in not_found | pr_nums:
                            new_issues.pop(n, None)
                        for n, item in fetched.items():
                            new_issues[n] = item
                    else:
                        for n, item in fetched.items():
                            new_issues.setdefault(n, item)
                    if new_issues != latest["issues"]:
                        latest["issues"] = new_issues
                return latest or cached
        finally:
            with self._fetch_lock:
                cur["in_flight"] = False
                self._fetch_cv.notify_all()

    def _fetch_repo_github(self, slug, now, probe_updated_at=None, force=False):
        fetch_started_at = now
        issues = _gh_json(["issue", "list", "-R", slug, "--state", "all", "--limit", "400",
                           "--json", "number,title,state,url,closedAt,updatedAt,labels,stateReason,body"])
        prs = _gh_json(["pr", "list", "-R", slug, "--state", "all", "--limit", "200",
                        "--json", "number,title,state,url,mergedAt,headRefName,body,statusCheckRollup"])

        if issues is None or prs is None:
            with self._fetch_lock:
                cached = self._github.get(slug)
                if cached and cached.get("checked_at") is not None and cached["checked_at"] > fetch_started_at:
                    return cached
                if cached is not None:
                    cached["stale"] = True
                    cached["last_fetch_at"] = now
                    cached["fetch_started_at"] = fetch_started_at
                    cached["fetch_force"] = force
                    return cached
                empty = {
                    "issues": {}, "prs": {}, "closing": {},
                    "checked_at": None, "stale": True,
                    "latest_updated_at": None, "last_probe_at": now, "last_fetch_at": now,
                    "fetch_started_at": fetch_started_at, "fetch_force": force,
                    "in_flight": True,
                }
                self._github[slug] = empty
                return empty

        window_issues = {
            i["number"]: {
                "state": i["state"], "title": i["title"], "url": i["url"],
                "closed_at": i.get("closedAt"), "updated_at": i.get("updatedAt"),
                "state_reason": i.get("stateReason"),
                "body": i.get("body") or "",
                "labels": [l["name"] for l in i.get("labels") or []],
            }
            for i in issues
        }
        with self._fetch_lock:
            cached = self._github.get(slug)
            if cached and cached.get("checked_at") is not None and cached["checked_at"] > fetch_started_at:
                return cached
            self._update_window_caches(slug, window_issues)
            to_backfill = self._backfill_candidates(slug, window_issues, now, force=force)

        if to_backfill:
            fetched, not_found, pr_nums, failed = _fetch_graphql_issues(slug, to_backfill)
        else:
            fetched, not_found, pr_nums, failed = {}, set(), set(), set()

        with self._fetch_lock:
            cached = self._github.get(slug)
            if cached and cached.get("checked_at") is not None and cached["checked_at"] > fetch_started_at:
                return cached
            if to_backfill:
                self._apply_backfill_results(slug, now, fetched, not_found, pr_nums, failed)
            merged_issues = self._merge_backfilled_issues(slug, window_issues)
            up_at = probe_updated_at if probe_updated_at is not None else (cached.get("latest_updated_at") if cached else None)
            data = {
                "issues": merged_issues,
                "prs": {},
                "closing": {},
                "checked_at": now,
                "stale": False,
                "latest_updated_at": up_at,
                "last_probe_at": now,
                "last_fetch_at": now,
                "fetch_started_at": fetch_started_at,
                "fetch_force": force,
                "in_flight": True,
            }
            for p in prs:
                closes = linked_issues(p.get("body") or "", p.get("headRefName") or "")
                data["prs"][p["number"]] = {"state": p["state"], "url": p["url"], "merged_at": p.get("mergedAt"),
                                            "ci": ci_summary(p.get("statusCheckRollup")), "closes": closes}
                for n in closes:
                    data["closing"].setdefault(n, []).append(p["number"])
            self._github[slug] = data
            return data

    def _repo_github(self, slug, now, force=False):
        """Every issue and PR of one repo (recent ones).

        - Probes every PROBE_TTL (60s) via lightweight REST; full refresh if updated_at changed.
        - If any PR has pending CI, fully refreshes every CI_PENDING_TTL (60s) until conclusion.
        - Otherwise fully refreshes at most every GITHUB_TTL (300s).
        - If probe fails, retains old data and leaves stale unchanged.
        - If full fetch fails, retains old data and marks stale=True.
        - force=True bypasses TTL, with 10s rate limiting per repo.
        """
        if force:
            request_time = now
            deadline = time.monotonic() + REFRESH_TIMEOUT
            waited_in_flight = False

            with self._fetch_lock:
                while True:
                    cached = self._github.get(slug)
                    if not cached or not cached.get("in_flight"):
                        break
                    waited_in_flight = True
                    remaining = deadline - time.monotonic()
                    if remaining <= 0:
                        return cached
                    self._fetch_cv.wait(timeout=remaining)

                if cached:
                    if waited_in_flight:
                        if cached.get("fetch_started_at", 0) >= request_time:
                            return cached
                        if cached.get("fetch_force"):
                            return cached
                    else:
                        if now - cached.get("last_fetch_at", 0) < REFRESH_RATE_LIMIT:
                            return cached

                    if deadline - time.monotonic() <= 0:
                        return cached

                    fetch_now = max(time.time(), request_time + 0.001, (cached.get("checked_at") or 0) + 0.001)
                    cached["in_flight"] = True
                    cached["last_fetch_at"] = fetch_now
                    cached["fetch_started_at"] = fetch_now
                    cached["fetch_force"] = True
                else:
                    fetch_now = now
                    cached = {
                        "issues": {}, "prs": {}, "closing": {},
                        "checked_at": None, "stale": False,
                        "latest_updated_at": None, "last_probe_at": fetch_now,
                        "last_fetch_at": fetch_now, "fetch_started_at": fetch_now,
                        "fetch_force": True, "in_flight": True,
                    }
                    self._github[slug] = cached

            try:
                return self._fetch_repo_github(slug, fetch_now, force=True)
            finally:
                with self._fetch_lock:
                    if slug in self._github:
                        self._github[slug]["in_flight"] = False
                    self._fetch_cv.notify_all()

        cached = self._github.get(slug)
        if cached is None:
            with self._fetch_lock:
                cached = self._github.get(slug)
                if cached is None:
                    cached = {
                        "issues": {}, "prs": {}, "closing": {},
                        "checked_at": None, "stale": False,
                        "latest_updated_at": None, "last_probe_at": now,
                        "last_fetch_at": now, "fetch_started_at": now,
                        "fetch_force": False, "in_flight": True,
                    }
                    self._github[slug] = cached
                    should_fetch = True
                else:
                    should_fetch = not cached.get("in_flight")
                    if should_fetch:
                        cached["in_flight"] = True
                        cached["fetch_started_at"] = now
                        cached["fetch_force"] = False
            if not should_fetch:
                return cached
            try:
                probe_up = probe_repo_updated_at(slug)
                return self._fetch_repo_github(slug, now, probe_updated_at=probe_up, force=False)
            finally:
                with self._fetch_lock:
                    if slug in self._github:
                        self._github[slug]["in_flight"] = False
                    self._fetch_cv.notify_all()

        last_probe = cached.get("last_probe_at", 0)
        if now - last_probe < PROBE_TTL:
            return self._backfill_cached(slug, cached, now)

        probe_up = probe_repo_updated_at(slug)
        if probe_up is None:
            cached["last_probe_at"] = now
            return cached

        cached["last_probe_at"] = now
        latest_saved = cached.get("latest_updated_at")
        need_fetch = False
        if probe_up != latest_saved:
            need_fetch = True
        else:
            has_pending = any(p.get("ci") == "pending" for p in cached.get("prs", {}).values())
            last_fetch = cached.get("last_fetch_at", 0)
            if has_pending and (now - last_fetch >= CI_PENDING_TTL):
                need_fetch = True
            elif now - last_fetch >= GITHUB_TTL:
                need_fetch = True

        if not need_fetch:
            return self._backfill_cached(slug, cached, now)

        with self._fetch_lock:
            if cached.get("in_flight"):
                return cached
            cached["in_flight"] = True
            cached["last_fetch_at"] = now
            cached["fetch_started_at"] = now
            cached["fetch_force"] = False

        try:
            return self._fetch_repo_github(slug, now, probe_updated_at=probe_up, force=False)
        finally:
            with self._fetch_lock:
                if slug in self._github:
                    self._github[slug]["in_flight"] = False
                self._fetch_cv.notify_all()

    def overlay_latest(self, facts):
        """Overlay current memory cache of GitHub data onto facts to prevent race regressions."""
        if not facts or "github" not in facts:
            return facts
        gh = facts["github"]
        with self._fetch_lock:
            items = list(self._github.items())
        for slug, cached in items:
            if cached and cached.get("checked_at") is not None:
                gh.setdefault("issues", {})[slug] = cached["issues"]
                gh.setdefault("prs", {})[slug] = cached["prs"]
                gh.setdefault("closing", {})[slug] = cached["closing"]
                gh.setdefault("checked", {})[slug] = {
                    "checked_at": cached.get("checked_at"),
                    "stale": cached.get("stale", False),
                }
        return facts

    def refresh_repos(self, slugs, now=None):
        """Force refresh a list of repos (bypassing TTL, respecting 10s rate limit).
        Waits at most REFRESH_TIMEOUT. Returns {slug: {"checked_at": ..., "stale": ...}}."""
        if now is None:
            now = time.time()
        slug_list = sorted(set(slugs))
        pool = ThreadPoolExecutor(max_workers=min(len(slug_list), 6) or 1)
        try:
            futures = [pool.submit(self._repo_github, slug, now, force=True) for slug in slug_list]
            concurrent.futures.wait(futures, timeout=REFRESH_TIMEOUT)
        finally:
            pool.shutdown(wait=False, cancel_futures=True)
        res = {}
        with self._fetch_lock:
            for slug in slug_list:
                cached = self._github.get(slug)
                if cached and cached.get("checked_at") is not None:
                    res[slug] = {
                        "checked_at": cached["checked_at"],
                        "stale": cached.get("stale", False),
                    }
                elif cached:
                    res[slug] = {
                        "checked_at": None,
                        "stale": cached.get("stale", True),
                    }
                else:
                    res[slug] = {
                        "checked_at": None,
                        "stale": True,
                    }
        return res
